#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import time
import socket
import queue
import threading
from collections import deque
from itertools import islice
from threading import Lock, RLock
from . import cluster_state
from . import config
from . import logger
from . import connection

# epoll 模式下 fd 的所有权归 reactor：forwarder 只允许"写"，不允许 close。
# 这个钩子由 reactor 在启动时注册，收到客户端信息后投递到 reactor 线程执行
# unregister + close。thread 模式下钩子为 None，行为与原来完全一致。
_close_hook = None


def set_close_hook(hook):
    """注册"关闭客户端"的替代实现（epoll 模式专用）。

    hook 的签名：`hook(client_info) -> None`，必须是非阻塞的（通常只是往
    reactor 的命令队列里塞一个回调）。
    """
    global _close_hook
    _close_hook = hook


# epoll 模式下"有新数据了"的通知钩子：外部 relay 线程调 upload_data 之后，
# 用它把 mount 名字投给 reactor，让数据立刻扇出，不用干等 100ms 兜底扫描。
_fanout_notifier = None


def set_fanout_notifier(fn):
    global _fanout_notifier
    _fanout_notifier = fn


# 跨进程帧总线（S1）：源站帧要送到其余 shard 才能让那边的订阅者也收到。
# 挂在这里而不是 reactor 里，是因为**数据入口只有一个** `upload_data`：
# 源站读路径（reactor）与外部 relay 线程都汇到这里，挂两处必然漏一处。
# 为 None 时是单进程（行为与改造前逐字节一致）。
_bus = None


def set_bus(bus):
    """挂/摘跨进程总线。`set_bus(None)` 即回到单进程语义。"""
    global _bus
    _bus = bus


def get_bus():
    return _bus


class RingBuffer:
    """环形缓冲区

    同时受三个上限约束：
      - max_age 秒的时间窗口（配置里 ring_buffer_size 的本意，避免只留 1~2 秒历史）
      - max_chunks 硬上限（防止上游突发小包把内存打满）
      - soft_max 软上限（按订阅者数动态收紧，见 `set_soft_limit`）
    """
    # 无人订阅时保留的块数：源站重连的首包补偿 + Web 解析足够用
    IDLE_CHUNKS = 200

    def __init__(self, maxlen=None, max_age=None):
        self.maxlen = maxlen or getattr(config, 'RING_BUFFER_MAX_CHUNKS', 3000)
        self.max_age = max_age if max_age is not None else config.RING_BUFFER_SIZE
        self.buffer = deque(maxlen=self.maxlen)
        self.soft_max = self.maxlen
        self.lock = Lock()
        self.total_bytes = 0
        self.total_messages = 0
        self.last_timestamp = time.time()
        self._write_index = 0
        self._read_index = 0

    def set_soft_limit(self, chunks):
        """动态收紧/放宽块数上限（deque 的 maxlen 不可变，这里自己淘汰）。

        为什么要动态：60 个挂载点 × 3000 块是"所有挂载点都被高频订阅"时的
        上限，但绝大多数时间某个挂载点可能一个订阅者都没有。此时保留 3000 块
        纯属占内存，而首包补偿只需要最近几块。
        """
        limit = max(16, min(self.maxlen, int(chunks)))
        with self.lock:
            if limit == self.soft_max:
                return
            self.soft_max = limit
            while len(self.buffer) > self.soft_max:
                self.buffer.popleft()

    def append(self, data, timestamp=None):
        """添加数据到环形缓冲区"""
        if timestamp is None:
            timestamp = time.time()
            
        with self.lock:
            item = {
                'data': data,
                'timestamp': timestamp,
                'size': len(data),
                'index': self._write_index
            }
            self.buffer.append(item)
            # 按时间窗口淘汰过期数据
            if self.max_age and self.max_age > 0:
                while self.buffer and timestamp - self.buffer[0]['timestamp'] > self.max_age:
                    self.buffer.popleft()
            # 软上限：订阅者少的时候不用留那么长的历史
            while len(self.buffer) > self.soft_max:
                self.buffer.popleft()
            self.total_bytes += len(data)
            self.total_messages += 1
            self.last_timestamp = timestamp
            self._write_index += 1
                
    def current_index(self):
        """当前写位置（下一个待分配序号）"""
        with self.lock:
            return self._write_index
    
    def get_since_index(self, cursor):
        """按写入序号返回增量数据

        返回 ([(timestamp, data), ...], new_cursor)。
        复杂度只与新增块数相关：deque 不支持切片，原来的 `list(buffer)[offset:]`
        每轮都要把整个 3000 块的缓冲拷一遍（每 10ms 一次），是纯浪费。
        新增块一定在尾部，所以从尾部反向取 N 个再翻回来即可。
        """
        with self.lock:
            if not self.buffer:
                return [], self._write_index
            
            latest = self._write_index
            if cursor is None:
                cursor = latest
            if cursor >= latest:
                return [], latest
            
            oldest = self.buffer[0]['index']
            start = cursor if cursor > oldest else oldest
            # 需要返回的块数（可能因 max_age/maxlen 淘汰而少于逻辑增量）
            take = latest - start
            if take <= 0:
                return [], latest
            if take > len(self.buffer):
                take = len(self.buffer)

            items = list(islice(reversed(self.buffer), take))
            items.reverse()
            return [(it['timestamp'], it['data']) for it in items], latest
    def get_stats(self):
        """获取缓冲区统计信息"""
        with self.lock:
            return {
                'size': len(self.buffer),
                'max_size': self.maxlen,
                'total_bytes': self.total_bytes,
                'total_messages': self.total_messages,
                'last_update': self.last_timestamp,
                'usage_percent': (len(self.buffer) / self.maxlen) * 100 if self.maxlen > 0 else 0,
                'write_index': self._write_index,
                'read_index': self._read_index
            }
    
    def clear(self):
        """清空缓冲区"""
        with self.lock:
            self.buffer.clear()
            self.total_bytes = 0
            self.total_messages = 0
            self._write_index = 0
            self._read_index = 0
    
class SimpleDataForwarder:
    """简化的数据广播"""
    
    def __init__(self, buffer_maxlen=None, broadcast_interval=None):
        self.buffer_maxlen = buffer_maxlen or getattr(config, 'RING_BUFFER_MAX_CHUNKS', 3000)
        self.buffer_max_age = config.RING_BUFFER_SIZE
        self.broadcast_interval = broadcast_interval or config.BROADCAST_INTERVAL
        
        self.mount_buffers = {}  # {mount_name: RingBuffer}
        self.buffer_lock = RLock()
        self.mount_cursors = {}  # {mount_name: 已广播到的写序号}，每轮只切片一次供所有客户端共享
        
        self.clients = {}  # {mount_name: [client_info]}
        # 反查索引：id(client_info) -> 在 clients[mount] 里的下标。
        # 没有它就是 O(n) 的 list.remove：12,000 个订阅全部断开时，
        # 每次删除都要线性扫 + 逐元素 dict 比较 → O(n²)，实测 3,000 条
        # 断开烧掉 7.5 秒 100% CPU，期间 reactor 完全停摆（握手/源站全被饿死）。
        self._client_pos = {}
        self.client_lock = RLock()
        
        self.subscribers = {}  # {mount_name: [socket_write_end]}
        self.subscriber_lock = RLock()
        
        self.broadcast_thread = None
        self.reconcile_thread = None
        self.sender_threads = []
        self.send_queue = queue.Queue()  # 待发送客户端通知队列（无界，客户端条目会被去重）
        self.sender_count = max(1, int(getattr(config, 'SENDER_THREADS', 8) or 8))
        self.client_queue_size = max(1, int(getattr(config, 'CLIENT_SEND_QUEUE_SIZE', 200) or 200))
        # 单客户端应用积压上限：超过就断开慢客户端，防止它长期占内存。
        self.pending_max_bytes = max(8 * 1024, int(
            getattr(config, 'CLIENT_PENDING_MAX_BYTES', 32768) or 32768))
        # 积压停滞多久后放弃（秒）
        self.stall_timeout = max(5, int(getattr(config, 'DATA_SEND_TIMEOUT', 5) or 5) * 4)
        # 内核发送缓冲满后的重试退避（秒）
        self.retry_interval = 0.02
        self.running = False
        # epoll 模式：不启 broadcast/sender 线程，扇出由 reactor 事件驱动。
        # 两套游标同时推进会双倍 CPU + 数据重复/丢失（F1 强约束）。
        self.event_driven = False
        
        self.stats = {
            'total_clients': 0,
            'active_clients': 0,
            'total_bytes_sent': 0,
            'total_messages_sent': 0,
            'failed_sends': 0,
            'dropped_bytes': 0,
            'disconnected_clients': 0
        }
    
    def set_event_driven(self, enabled: bool = True):
        """声明"扇出由 reactor 负责"（幂等，start 前后都可调）。

        **必须能一键切换**：如果 forwarder 已经以 thread 模式跑起来
        （broadcast + 8 个 sender），再让 reactor 也扇出，就会出现两套写者
        往同一个 socket 写数据 —— 字节交错、序号错乱，比不优化更糟。
        这里把线程停掉，让 reactor 成为唯一写者。
        """
        enabled = bool(enabled)
        if enabled == self.event_driven:
            return
        self.event_driven = enabled

        if enabled:
            threads = [self.broadcast_thread] + list(self.sender_threads)
            for t in threads:
                if t is not None and t.is_alive():
                    t.join(timeout=2)
            self.broadcast_thread = None
            self.sender_threads = []
            logger.log_system_event('数据转发器切换为事件驱动扇出（广播/发送线程已退出）')
        elif self.running:
            # 交还所有权（例如 epoll→thread 回退）：把线程重新拉起来
            self._spawn_data_threads()
            logger.log_system_event('数据转发器切回线程广播模式')

    def _spawn_data_threads(self):
        """拉起广播线程 + sender 线程池（thread 模式）。"""
        self.broadcast_thread = threading.Thread(target=self._broadcast_loop, daemon=True,
                                                 name='forwarder-broadcast')
        self.broadcast_thread.start()

        self.sender_threads = []
        for i in range(self.sender_count):
            t = threading.Thread(target=self._sender_loop, daemon=True,
                                 name=f'forwarder-sender-{i}')
            t.start()
            self.sender_threads.append(t)

    def start(self):
        """启动广播线程与发送线程池

        epoll 模式下**一个都不启**：扇出改由 reactor 在源站读事件之后同步完成
        （见 `drain_mount`）。保留 reconcile 线程：它只跟连接记账对账，
        与数据面无关，两种模式都需要。
        """
        if self.running:
            return

        self.running = True
        self.event_driven = getattr(config, 'IO_MODE', 'thread') == 'epoll'

        if not self.event_driven:
            self._spawn_data_threads()

        # 记账巡检：清幽灵 + 与转发器对账。
        # 这是兜底，不能代替"断开时正确移除"；但没有它，任何一次漏删都会
        # 永久占名额，攒满就只剩重启服务一条路。
        self.reconcile_thread = threading.Thread(target=self._reconcile_loop, daemon=True,
                                                 name='forwarder-reconcile')
        self.reconcile_thread.start()

        if self.event_driven:
            logger.log_system_event('数据转发器已启动（事件驱动扇出，无广播/发送线程）')
        else:
            logger.log_system_event(f'数据转发器已启动（发送线程 {len(self.sender_threads)} 个）')

    def _reconcile_loop(self):
        """定期清理残留连接记录并记录对账结果"""
        interval = max(10, getattr(config, 'CONNECTION_RECONCILE_INTERVAL', 60))
        next_run = time.time() + interval
        while self.running:
            if time.time() >= next_run:
                try:
                    connection.reconcile()
                except Exception as e:
                    logger.log_error(f"连接巡检异常: {e}", exc_info=True)
                next_run = time.time() + interval
            # 用短睡眠轮询，停服务时最多等 1 秒
            time.sleep(1)
    
    def stop(self):
        """停止广播线程与发送线程，并关闭所有客户端连接"""
        self.running = False

        if self.broadcast_thread is not None and self.broadcast_thread.is_alive():
            self.broadcast_thread.join(timeout=5)
        self.broadcast_thread = None

        # 先关 socket：发送线程可能正阻塞在 sendall 上（慢客户端，最长 DATA_SEND_TIMEOUT），
        # 关掉句柄能让它立即抛错返回，不用干等超时
        with self.client_lock:
            for mount_clients in self.clients.values():
                for client_info in mount_clients[:]:
                    client_info['closed'] = True
                    self._close_client(client_info)

        # 再发停止哨兵并回收发送线程
        threads = list(self.sender_threads)
        for _ in range(len(threads)):
            self.send_queue.put(None)
        for t in threads:
            if t.is_alive():
                t.join(timeout=2)
        self.sender_threads = []

        logger.log_system_event('数据转发器已停止')
    
    def add_client(self, client_socket, user, mount, agent, addr, protocol_version, connection_id=None,
                   initial_data=None):
        """添加客户端连接（同步方式）

        `initial_data`：在**加入发送队列之前**就放进 pending 的首包（epoll 模式
        用来发送 `ICY/HTTP 200`）。这样 200 一定先于任何 RTCM 数据写出，
        不会出现"reactor 和发送线程抢写同一 socket 导致响应与数据串包"。
        """
        try:
            # 启用TCP Keep-Alive
            self._enable_keepalive(client_socket)
            
            client_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            # 非阻塞发送：send() 只写"内核还能吃多少"，写不完的留在 pending 里下一轮继续，
            # 发送线程永远不会卡在某个慢客户端上（原来 settimeout 最长会阻塞 5 秒）。
            # 注意：add_client 之后 NTRIP 处理线程不再对这个 socket 做 send/recv。
            try:
                client_socket.setblocking(False)
            except OSError:
                pass

            current_time = time.time()
            # 记录加入时刻的缓冲写位置：首轮只补这一刻之后的数据
            try:
                with self.buffer_lock:
                    _buf = self.mount_buffers.get(mount)
                    join_index = _buf.current_index() if _buf is not None else 0
            except Exception:
                join_index = 0

            client_info = {
                'socket': client_socket,
                'user': user,
                'mount': mount,
                'agent': agent,
                'addr': addr,
                'protocol_version': protocol_version,
                'connection_id': connection_id,
                'connected_at': current_time,
                'last_seen': current_time,
                'last_sent_timestamp': current_time,  
                'cursor': None,
                'initialized': False,
                'join_index': join_index,
                # 发送队列：广播线程只入队，发送线程池负责写 socket，
                # 慢客户端不会传导到广播线程和其他客户端
                'outbox': deque(),
                'outbox_lock': Lock(),
                'queued': False,
                'pending': bytearray(initial_data or b''),      # 已取出但尚未写进内核的数据
                'pending_messages': 0,
                'pending_last_ts': None,
                'pending_since': None,
                'retry_at': 0.0,
                'dropped_bytes': 0,
                'closed': False,
                'bytes_sent': 0,
                'messages_sent': 0,
                'send_errors': 0
            }
            
            with self.client_lock:
                # 限制同用户同挂载点的连接数
                if mount not in self.clients:
                    self.clients[mount] = []

                per_user_limit = self._per_user_mount_limit(user)
                if per_user_limit > 0:
                    user_connections = [c for c in self.clients[mount]
                                        if c['user'] == user]
                    if len(user_connections) >= per_user_limit:
                        oldest = min(user_connections, key=lambda x: x['connected_at'])
                        self.remove_client(oldest)

                self.clients[mount].append(client_info)
                self._client_pos[id(client_info)] = len(self.clients[mount]) - 1
                
                self.stats['total_clients'] += 1
                self.stats['active_clients'] = sum(len(clients) for clients in self.clients.values())

            # 订阅者增减通知：S0 是空实现（真值就是上面的 self.clients），
            # S1 多进程由它维护共享表里的 subs_mask 位 —— owner 只向
            # "有订阅者的 shard" 广播，没有这条通知就退化成全量广播。
            cluster_state.get_cluster_state().on_subscriber_change(mount, 1)

            # 首包（200 响应）不需要等广播：立刻通知发送线程写出去。
            # epoll 模式没有发送线程，首包留在 `pending` 里由 reactor 取走
            # （见 reactor `_start_client`），这里绝不能往无消费者的队列里塞，
            # 否则每个订阅连接都在 send_queue 里留一条死记录，长期运行会涨。
            if initial_data and not self.event_driven:
                with client_info['outbox_lock']:
                    client_info['queued'] = True
                self.send_queue.put(client_info)

            self._refresh_buffer_limit(mount)
            logger.log_client_connect(user, mount, addr[0], protocol_version)
            return client_info
            
        except Exception as e:
            logger.log_error(f"添加客户端失败: {e}", exc_info=True)
            try:
                client_socket.close()
            except:
                pass
            raise
    
    @staticmethod
    def _per_user_mount_limit(user):
        """单用户单挂载点连接上限；返回 0 表示不限。

        `upload_only` 下所有下载客户端共用一个占位用户名（默认 anonymous），
        那不是"同一用户多开"，而是一群互不相关的接收机。套用
        MAX_USERS_PER_MOUNT（默认 3000）会让第 3001 个客户端把第 1 个踢掉——
        实测 5,000 连接只能稳住 3,000 条，且日志里全是"正常断开"，极难定位。
        """
        if getattr(config, 'AUTH_MODE', 'full') == 'upload_only':
            anon = getattr(config, 'ANONYMOUS_DOWNLOAD_USERNAME', 'anonymous')
            if user == anon:
                return 0
        return int(getattr(config, 'MAX_USERS_PER_MOUNT', 3000) or 0)

    def _enable_keepalive(self, client_socket):
        """TCP Keep-Alive"""
        try:
            if not config.TCP_KEEPALIVE['enabled']:
                return
                
            client_socket.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            
            
            try:
                if hasattr(socket, 'TCP_KEEPIDLE'):
                    client_socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, config.TCP_KEEPALIVE['idle'])
                if hasattr(socket, 'TCP_KEEPINTVL'):
                    client_socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, config.TCP_KEEPALIVE['interval'])
                if hasattr(socket, 'TCP_KEEPCNT'):
                    client_socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, config.TCP_KEEPALIVE['count'])
                # 移除频繁的debug日志
                # logger.log_debug(f"TCP Keep-Alive已启用: idle={config.TCP_KEEPALIVE['idle']}s", 'ntrip')
            except OSError:
                # 移除频繁的debug日志
                # logger.log_debug("TCP Keep-Alive已启用（使用系统默认参数）", 'ntrip')
                pass
            # 不要用旧的 BUFFER_SIZE 覆盖 reactor/ntrip 的统一 IO 配置。
            for opt, value in (
                    (socket.SO_SNDBUF, getattr(config, 'IO_SOCKET_SNDBUF', 0)),
                    (socket.SO_RCVBUF, getattr(config, 'IO_SOCKET_RCVBUF', 0))):
                value = int(value or 0)
                if value > 0:
                    client_socket.setsockopt(socket.SOL_SOCKET, opt, value)
            
        except Exception as e:
            logger.log_warning(f"设置TCP Keep-Alive失败: {e}", 'ntrip')
    
    def remove_client(self, client_info):
        """移除客户端连接

        幂等：多处清理路径（保活线程 finally、发送失败、后台踢人）可能重复调用。
        返回 True 表示本次真正移除了记账记录（调用方据此决定是否写 disconnect 日志）。
        """
        try:
            if client_info.get('closed'):
                return False
            client_info['closed'] = True

            # 丢弃待发数据，让发送线程立即放弃这个客户端
            outbox_lock = client_info.get('outbox_lock')
            if outbox_lock is not None:
                with outbox_lock:
                    client_info['outbox'].clear()
            pending = client_info.get('pending')
            if pending:
                pending.clear()
            
            self._close_client(client_info)

            removed_from_list = False
            with self.client_lock:
                mount = client_info['mount']
                lst = self.clients.get(mount)
                if lst is not None:
                    # O(1) 删除：把尾元素换到被删位置，再 pop 尾部。
                    # 顺序对广播/扇出无影响（每轮都要遍历全部客户端），
                    # 换来的是 12k 批量断开从"秒级停摆"变成线性时间。
                    idx = self._client_pos.pop(id(client_info), None)
                    if idx is not None and 0 <= idx < len(lst) and lst[idx] is client_info:
                        last = lst.pop()
                        if last is not client_info:
                            lst[idx] = last
                            self._client_pos[id(last)] = idx
                        removed_from_list = True
                    elif client_info in lst:
                        # 索引缺失（历史遗留对象 / 极端路径）：退回线性删除，
                        # 正确性优先，不让索引缺失变成"删不掉"
                        lst.remove(client_info)
                        self._client_pos.pop(id(client_info), None)
                        removed_from_list = True
                    if not lst:
                        del self.clients[mount]

                self.stats['active_clients'] = sum(len(clients) for clients in self.clients.values())
                self.stats['disconnected_clients'] += 1

            if removed_from_list:
                # 只在本进程真的摘掉一条订阅时通知（remove_client 是幂等的，
                # `closed` 早退已经挡掉重复调用；这里再按"是否真从列表删掉"
                # 兜一层，避免 S1 的共享计数被多减）。
                cluster_state.get_cluster_state().on_subscriber_change(mount, -1)
            
            # 用 connection_id 精确移除单条连接。
            # 注意：这里**不再**在 conn_id 为空时退化成按挂载点兜底
            # （connection.remove_user_connection 的兜底现在只删最老的一条，
            #  不会再把同用户的其他健康会话一起打死）。
            conn_id = client_info.get('connection_id')
            removed = cluster_state.get_cluster_state().release(
                client_info['user'],
                conn_id,
                None if conn_id else client_info['mount']
            )
            
            # 只让"真正移除了记账记录"的那一处写 disconnect 日志。
            # 原来 remove_client 内一次、_keep_connection_alive 的 finally 再一次，
            # 一次断开会产生两条日志，"已连接/已断开"计数对不上。
            self._refresh_buffer_limit(client_info['mount'])
            if removed:
                logger.log_client_disconnect(
                    client_info['user'], 
                    client_info['mount'], 
                    client_info['addr'][0]
                )
            return removed
            
        except Exception as e:
            logger.log_error(f"移除客户端失败: {e}", exc_info=True)
            return False
    
    def _close_client(self, client_info):
        """关闭客户端连接

        epoll 模式下**不在这里 close**：fd 由 reactor 唯一持有，跨线程 close
        会让 selector 里留下悬空的 fd 编号（被新连接复用时误注销）。
        改为把 client_info 交给 reactor，由它在自己的线程里注销 + 关闭。
        """
        hook = _close_hook
        if hook is not None:
            try:
                hook(client_info)
                return
            except Exception as e:
                logger.log_debug(f"转发式关闭失败，回退直接关闭: {e}", 'ntrip')
        try:
            socket_obj = client_info['socket']
            socket_obj.close()
        except Exception as e:
            logger.log_debug(f"关闭客户端连接失败: {e}", 'ntrip')
    
    def upload_data(self, mount, data_chunk, origin='local'):
        """上传数据到指定挂载点。

        `origin` 是 S1 分片的关键区分，**只有两个值**：

        * `'local'`（默认）——本进程自己产生的数据（源站 recv、外部 relay、
          Web 测试推送）。写本地 buffer + 本地扇出之后，**发布到总线**给其余
          shard，并计入挂载点统计。
        * `'bus'`——从总线收到的、别的 shard 已经产生的数据。只写本地 buffer
          + 本地扇出；**不发布**（否则 N 个 shard 互相转发成 N² 回声），
          **不计统计**（否则 Web 上的流量虚高 N 倍）。
        """
        timestamp = time.time()

        # 不能"先判断再取"：判断与 append 之间缓冲可能被 remove_mount_buffer 删掉，
        # 那样 self.mount_buffers[mount] 会抛 KeyError，直接把源站接收循环打断。
        created = False
        with self.buffer_lock:
            buf = self.mount_buffers.get(mount)
            if buf is None:
                buf = RingBuffer(maxlen=self.buffer_maxlen, max_age=self.buffer_max_age)
                self.mount_buffers[mount] = buf
                created = True
                logger.log_mount_operation('buffer_created', mount)
            buf.append(data_chunk, timestamp)
        if created:
            # 锁外再按订阅者数收紧：buffer_lock 内不能取 client_lock（锁序）
            self._refresh_buffer_limit(mount)

        if origin != 'bus' and _bus is not None:
            # 发布在扇出之前：远端 shard 与自己几乎同时开始写各自的 out_queue，
            # 谁先谁后不影响正确性（各写各的 socket），但早发早到。
            _bus.publish_data(mount, data_chunk)

        self._send_to_subscribers(mount, data_chunk)

        # 事件驱动模式：写入方可能不是 reactor 线程（外部 relay），
        # 通知它"这个 mount 有新数据了"，把扇出延迟从 100ms 压到接近 0。
        if self.event_driven and _fanout_notifier is not None:
            try:
                _fanout_notifier(mount)
            except Exception as e:
                logger.log_debug(f"扇出通知失败 {mount}: {e}", 'ntrip')

        if origin == 'bus':
            return
        try:
            connection.update_mount_data_stats(mount, len(data_chunk))
        except Exception as e:
            logger.log_error(f"更新挂载点 {mount} 数据统计时发生错误: {e}")
    
    def create_mount_buffer(self, mount):
        with self.buffer_lock:
            if mount not in self.mount_buffers:
                self.mount_buffers[mount] = RingBuffer(maxlen=self.buffer_maxlen,
                                                       max_age=self.buffer_max_age)
                logger.log_mount_operation('buffer_created', mount)
                created = True
            else:
                created = False
        if created:
            self._refresh_buffer_limit(mount)
        return created
    
    def remove_mount_buffer(self, mount):
        with self.buffer_lock:
            self.mount_cursors.pop(mount, None)
            if mount in self.mount_buffers:
                del self.mount_buffers[mount]
                logger.log_mount_operation('buffer_removed', mount)
                return True
            return False
    
    def _refresh_buffer_limit(self, mount):
        """按订阅者数调整该挂载点的环形缓冲软上限。

        调用点必须在 client_lock **之外**：这里要取 buffer_lock，
        而 upload_data 的路径是 buffer_lock -> （出锁）-> client_lock，
        反过来就会 ABBA 死锁。
        """
        try:
            with self.client_lock:
                subs = len(self.clients.get(mount) or ())
            with self.buffer_lock:
                buf = self.mount_buffers.get(mount)
            if buf is None:
                return
            if subs <= 0:
                buf.set_soft_limit(RingBuffer.IDLE_CHUNKS)
            else:
                # 每个订阅者 30 块 ≈ 30 个推送周期，足够首包补偿；
                # 上限仍是 maxlen，避免高频挂载点被削得太短
                buf.set_soft_limit(max(RingBuffer.IDLE_CHUNKS, subs * 30))
        except Exception as e:
            logger.log_debug(f"调整缓冲上限失败 {mount}: {e}", 'ntrip')

    def _broadcast_loop(self):
        """广播循环（thread 模式；event_driven 切换后立即退出）"""
        logger.log_system_event('数据广播循环开始运行')

        while self.running and not self.event_driven:
            try:
                self._broadcast_data()
                time.sleep(self.broadcast_interval)
            except Exception as e:
                logger.log_error(f"广播循环异常: {e}", exc_info=True)
                time.sleep(1)
    
    def _broadcast_data(self):
        """把新增数据分发给各客户端

        这里是"生产者"：只做内存搬运（挂载点切片一次 + 逐客户端入队），不做任何 socket 写。
        原实现在广播线程里直接 sendall，任何一个慢客户端（TCP 窗口打满、阻塞到超时）
        都会把整个广播轮次卡住，进而拖死所有挂载点的所有用户。
        """
        with self.buffer_lock:
            mount_items = list(self.mount_buffers.items())
        
        for mount_name, buffer in mount_items:
            with self.client_lock:
                clients = list(self.clients.get(mount_name, ()))
            if not clients:
                continue

            # 每个挂载点只切片一次，所有客户端共享同一批数据；
            # 原来每个客户端各切一次（2000 客户端 = 2000 次切片）
            cursor = self.mount_cursors.get(mount_name)
            if cursor is None:
                # 首次有客户端时从当前写位置开始，不回放历史数据
                cursor = buffer.current_index()

            new_data, new_cursor = buffer.get_since_index(cursor)
            self.mount_cursors[mount_name] = new_cursor
            if not new_data:
                continue

            for client_info in clients:
                if not client_info['initialized']:
                    # 首个广播轮次：从客户端"加入那一刻"的写位置补一次，
                    # 避免客户端恰好赶上首包时丢掉前 10ms 的数据
                    start = client_info['join_index']
                    if start is None:
                        start = self.mount_cursors.get(mount_name, 0)
                    first_data, _ = buffer.get_since_index(start)
                    if first_data:
                        self._enqueue(client_info, first_data)
                    client_info['initialized'] = True
                    continue
                self._enqueue(client_info, new_data)

        # 处理"内核缓冲写满后残留"的客户端
        self._retry_stalled_sends()

    def drain_mount(self, mount):
        """取出该挂载点自上次扇出以来新增的数据（epoll 模式专用）。

        返回 `[(client_info, refs), ...]`，`refs` 是 `[(timestamp, bytes), ...]`。
        **同一批 refs 对象被该挂载点的所有客户端共享**——不复制 payload，
        只传引用（S2 零拷贝）。reactor 侧把它们 append 进各自会话的写队列。

        与 `_broadcast_data` 的分工：这里只推游标、算增量、判首包补偿，
        不做任何 socket 写、不入队、不唤醒线程，因此可以在 reactor 线程里
        直接调用；`_broadcast_data` 仍是 thread 模式的广播实现。

        设计要点：
        * `mount_cursors` 是"该挂载点已被扇出到哪个写序号"的唯一真相。
          无论多慢的客户端都不能拖住它——慢客户端的滞后由它自己的 wbuf 体现。
        * 首次扇出（`initialized=False`）从 `join_index` 补一次，
          保证客户端拿到的是"加入那一刻之后"的数据，而不是从游标处开始漏一截。
        """
        with self.buffer_lock:
            buf = self.mount_buffers.get(mount)
            if buf is None:
                return []

            cursor = self.mount_cursors.get(mount)
            if cursor is None:
                # 首次有客户端订阅：从当前写位置开始，不回放历史数据
                cursor = buf.current_index()

            new_refs, new_cursor = buf.get_since_index(cursor)
            self.mount_cursors[mount] = new_cursor

            with self.client_lock:
                clients = list(self.clients.get(mount, ()))

            if not clients:
                return []

            plan = []
            for client_info in clients:
                if client_info.get('closed'):
                    continue

                if client_info.get('initialized'):
                    if new_refs:
                        plan.append((client_info, new_refs))
                    continue

                # 首包补偿：只补"加入之后"的数据
                start = client_info.get('join_index')
                if start is None:
                    start = new_cursor
                first_refs, _ = buf.get_since_index(start)
                client_info['initialized'] = True
                if first_refs:
                    plan.append((client_info, first_refs))

            return plan

    def has_clients(self):
        """是否有任何订阅客户端（决定 reactor 要不要开 100ms 兜底扇出）。"""
        return bool(self.clients)

    def mounts_with_clients(self):
        """当前有客户端的挂载点列表（兜底扇出用，拷贝一份避免迭代中被改）。"""
        with self.client_lock:
            return list(self.clients.keys())

    def _enqueue(self, client_info, chunks):
        """把一批数据放进客户端待发队列（非阻塞）"""
        if client_info.get('closed'):
            return

        outbox = client_info.get('outbox')
        outbox_lock = client_info.get('outbox_lock')
        if outbox is None or outbox_lock is None:
            return

        overflowed = False
        with outbox_lock:
            # 队列积压说明这个客户端追不上。不能静默丢 RTCM：释放队列后
            # 在锁外明确断开，接收机重连会重新订阅最新流。
            if len(outbox) + 1 > self.client_queue_size:
                outbox.clear()
                overflowed = True
            else:
                outbox.append(chunks)

            if not client_info['queued']:
                client_info['queued'] = True
                need_notify = True
            else:
                need_notify = False

        if overflowed:
            self._disconnect_slow_client(
                client_info,
                f"待发队列超过 {self.client_queue_size} 块，主动断开")
            return

        if need_notify:
            self.send_queue.put(client_info)

    def _sender_loop(self):
        """发送线程主循环：从工作队列取客户端，把待发数据写出去"""
        while self.running and not self.event_driven:
            try:
                client_info = self.send_queue.get(timeout=0.5)
            except queue.Empty:
                continue

            if client_info is None:  # 停止哨兵
                return

            try:
                self._flush_client(client_info)
            except Exception as e:
                client_info['send_errors'] = client_info.get('send_errors', 0) + 1
                self.stats['failed_sends'] += 1
                # 网络类错误是常态（客户端掉线/重启），只记 debug，避免刷日志
                if isinstance(e, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError,
                                  TimeoutError, BlockingIOError, ConnectionError, OSError)):
                    logger.log_client_event(
                        ('client_disconnect_debug', client_info['mount']),
                        f"客户端 {client_info['addr']} 已断开: {e}",
                        'ntrip', 'debug')
                else:
                    logger.log_warning(f"发送数据到客户端失败 ({client_info['addr']}): {e}", 'ntrip')
                try:
                    self.remove_client(client_info)
                except Exception as ex:
                    logger.log_error(f"移除发送失败的客户端异常: {ex}", exc_info=True)
            finally:
                requeue = False
                with client_info['outbox_lock']:
                    client_info['queued'] = False
                    if client_info['outbox'] and not client_info.get('closed'):
                        client_info['queued'] = True
                        requeue = True
                if requeue:
                    self.send_queue.put(client_info)

    def _flush_client(self, client_info):
        """把客户端的待发数据尽可能写出去（在发送线程中执行）

        socket 是非阻塞的：写入只花"内核还能吃多少"的时间，剩下的留在 pending 里，
        由广播轮次按 retry_at 退避重试。这样任何一个慢客户端都不会占住发送线程。
        """
        if client_info.get('closed'):
            return

        outbox = client_info['outbox']
        with client_info['outbox_lock']:
            batches = list(outbox)
            outbox.clear()

        pending = client_info['pending']
        for batch in batches:
            for ts, data in batch:
                pending += data
                client_info['pending_last_ts'] = ts
            client_info['pending_messages'] += len(batch)

        if not pending:
            return

        now = time.time()
        if not client_info.get('pending_since'):
            client_info['pending_since'] = now

        # 积压超过上限说明客户端长期追不上：明确断开，不能静默丢弃
        # RTCM。接收机重连后会从最新历元继续，客户端不会误以为流还完整。
        if len(pending) > self.pending_max_bytes:
            self._disconnect_slow_client(
                client_info,
                f"应用积压 {len(pending)}B 超过 {self.pending_max_bytes}B")
            return

        # 停滞过久同样放弃积压，避免一个半死连接长期占着内存
        if now - client_info['pending_since'] > self.stall_timeout:
            self._disconnect_slow_client(client_info, '发送停滞超时')
            return

        sock = client_info['socket']
        # 用 memoryview + 偏移量写出：原来每写一次就 `del pending[:sent]`，
        # 大积压时会退化成 O(n²) 的内存搬移（1MB 积压、每个 send 只吃 64KB 时尤其明显）。
        sent_total = 0
        blocked = False
        try:
            view = memoryview(pending)
            try:
                while sent_total < len(pending):
                    sent = sock.send(view[sent_total:])
                    if sent <= 0:
                        raise ConnectionResetError('socket closed by peer')
                    sent_total += sent
            finally:
                # 必须先释放 view，否则后面改 bytearray 会抛 BufferError
                view.release()
        except (BlockingIOError, InterruptedError):
            # 内核发送缓冲已满：留到下一轮，退避后重试
            blocked = True

        if sent_total:
            del pending[:sent_total]
            client_info['bytes_sent'] += sent_total
            self.stats['total_bytes_sent'] += sent_total

        if blocked:
            client_info['retry_at'] = time.time() + self.retry_interval
            return

        if not pending:
            client_info['pending_since'] = None
            client_info['retry_at'] = 0.0
            client_info['last_seen'] = time.time()
            messages = client_info.get('pending_messages', 0)
            if messages:
                client_info['messages_sent'] += messages
                self.stats['total_messages_sent'] += messages
                client_info['pending_messages'] = 0
            last_ts = client_info.get('pending_last_ts')
            if last_ts:
                client_info['last_sent_timestamp'] = last_ts

            if client_info.get('connection_id'):
                # 静默更新用户活动，不产生日志。
                # 这里必须传"增量"：client_info['bytes_sent'] 是累计值，
                # 直接传会让 update_user_activity 里再累加一次，
                # 前端看到的"已发送"于是按轮次平方级膨胀。
                reported = client_info.get('bytes_reported', 0)
                delta = client_info['bytes_sent'] - reported
                if delta > 0:
                    client_info['bytes_reported'] = client_info['bytes_sent']
                    connection.update_user_activity(
                        client_info['user'],
                        client_info['connection_id'],
                        delta
                    )

    def _disconnect_slow_client(self, client_info, reason):
        """明确断开慢客户端，而不是让它在队列里静默丢帧。"""
        self.stats['slow_clients_kicked'] = \
            self.stats.get('slow_clients_kicked', 0) + 1
        logger.log_warning(
            f"客户端 {client_info['addr']} {reason}，主动断开",
            'ntrip')
        self.remove_client(client_info)

    def _retry_stalled_sends(self):
        """把"还有残留数据没发完"的客户端重新交给发送线程（退避重试）"""
        now = time.time()
        with self.client_lock:
            all_clients = [c for clients in self.clients.values() for c in clients]

        for client_info in all_clients:
            if client_info.get('closed') or not client_info['pending']:
                continue
            if now < client_info.get('retry_at', 0.0):
                continue
            if client_info['queued']:
                continue

            with client_info['outbox_lock']:
                if client_info['queued'] or client_info.get('closed'):
                    continue
                client_info['queued'] = True
            self.send_queue.put(client_info)

    def get_stats(self):
        """获取转发器统计信息"""
        with self.buffer_lock, self.client_lock:
            buffer_stats = {}
            for mount, buffer in self.mount_buffers.items():
                buffer_stats[mount] = buffer.get_stats()
            
            return {
                'forwarder': self.stats.copy(),
                'buffers': buffer_stats,
                'clients_by_mount': {mount: len(clients) for mount, clients in self.clients.items()},
                'send_queue': {
                    'pending_clients': self.send_queue.qsize(),
                    'sender_threads': len(self.sender_threads),
                }
            }
    
    def get_client_info(self, mount=None):
        """获取客户端信息"""
        with self.client_lock:
            if mount:
                return self.clients.get(mount, [])
            else:
                return dict(self.clients)
    

    
    def force_disconnect_user(self, username):
        """强制断开指定用户的所有连接

        先清理该用户的幽灵记录（记账里有、forwarder 里没有 live client 的那种），
        再断开真实客户端。原来只遍历 self.clients，幽灵记录永远踢不掉，
        后台"踢人"看起来成功、账号却依旧 401。
        """
        disconnected_count = 0
        clients_to_remove = []
        
        with self.client_lock:
            for mount_name, clients in self.clients.items():
                for client_info in clients[:]:
                    if client_info['user'] == username:
                        clients_to_remove.append(client_info)
        
        for client_info in clients_to_remove:
            try:
                if self.remove_client(client_info):
                    disconnected_count += 1
                    logger.log_info(f"强制断开用户 {username} 的连接: {client_info['mount']}")
            except Exception as e:
                logger.log_error(f"强制断开用户 {username} 连接失败: {e}")

        # 兜底：清掉没有 live client 对应的幽灵记录
        ghost_cleared = 0
        try:
            cm = connection.get_connection_manager()
            with cm.user_lock:
                ghost_ids = [c['connection_id']
                             for c in (cm.online_users.get(username) or [])]
            for cid in ghost_ids:
                if cluster_state.get_cluster_state().release(username, cid):
                    ghost_cleared += 1
            if ghost_cleared:
                logger.log_warning(f"强制断开用户 {username}: 额外清理 {ghost_cleared} 条幽灵记录")
        except Exception as e:
            logger.log_error(f"清理用户 {username} 幽灵记录失败: {e}")
        
        logger.log_info(f"强制断开用户 {username} 完成，共断开 {disconnected_count} 个连接，"
                        f"清理幽灵 {ghost_cleared} 条")
        return disconnected_count > 0 or ghost_cleared > 0
    
    def force_disconnect_mount(self, mount_name):
        """强制断开指定挂载点的所有连接"""
        disconnected_count = 0
        
        with self.client_lock:
            if mount_name in self.clients:
                clients_to_remove = self.clients[mount_name][:]
                
                for client_info in clients_to_remove:
                    try:
                        self.remove_client(client_info)
                        disconnected_count += 1
                        logger.log_info(f"强制断开挂载点 {mount_name} 的用户连接: {client_info['user']}")
                    except Exception as e:
                        logger.log_error(f"强制断开挂载点 {mount_name} 用户连接失败: {e}")
        
        try:
            self.remove_mount_buffer(mount_name)
            logger.log_info(f"移除挂载点 {mount_name} 的数据缓冲区")
        except Exception as e:
            logger.log_error(f"移除挂载点 {mount_name} 缓冲区失败: {e}")
        logger.log_info(f"强制断开挂载点 {mount_name} 完成，共断开 {disconnected_count} 个用户连接")
        return True
    
    def register_subscriber(self, mount_name, socket_write_end):
        """注册数据订阅者（用于RTCM解析等）

        订阅端（解析线程）只做旁路分析，绝不能反压源站：
        管道写端设为非阻塞，写满时由 _send_to_subscribers 丢弃当前块。
        否则解析线程一慢，源站上传线程就会阻塞在 send 上，整个挂载点的取流一起卡住。
        """
        with self.subscriber_lock:
            try:
                if hasattr(socket_write_end, 'setblocking'):
                    socket_write_end.setblocking(False)
            except OSError:
                pass
            if mount_name not in self.subscribers:
                self.subscribers[mount_name] = []
            self.subscribers[mount_name].append(socket_write_end)
            logger.log_debug(f"添加解析线程订阅挂载点 {mount_name}", 'ntrip')
            logger.log_info(f"[DEBUG] 注册解析线程订阅 [挂载点: {mount_name}, 订阅者数: {len(self.subscribers[mount_name])}]")
    
    def unregister_subscriber(self, mount_name, socket_write_end):
        """注销数据订阅者"""
        with self.subscriber_lock:
            if mount_name in self.subscribers:
                try:
                    self.subscribers[mount_name].remove(socket_write_end)
                    if not self.subscribers[mount_name]:
                        del self.subscribers[mount_name]
                    logger.log_debug(f"关闭解析线程订阅从挂载点 {mount_name}", 'ntrip')
                except ValueError:
                    pass 
    
    def _send_to_subscribers(self, mount_name: str, data_chunk: bytes):
        """向订阅者发送数据"""
        # logger.log_debug(f"[FORWARDER] 正在向 {mount_name} 发送数据，订阅者数量: {len(self.subscribers.get(mount_name, []))}")
        with self.subscriber_lock:
            if mount_name in self.subscribers:
                subscribers_to_remove = []
                subscriber_count = len(self.subscribers[mount_name])
                # logger.log_debug(f"[DEBUG] 向挂载点 {mount_name} 的 {subscriber_count} 个订阅者发送数据 ({len(data_chunk)} 字节)", 'ntrip')
                
                if subscriber_count > 0:
                     # logger.log_info(f"[DEBUG] 发送RTCM数据 [挂载点: {mount_name}, 订阅者: {subscriber_count}, 数据长度: {len(data_chunk)}]", 'ntrip')
                     pass
                
                for i, subscriber in enumerate(self.subscribers[mount_name]):
                    try:
                        # 检查订阅者类型，socket对象使用send方法，文件对象使用write方法
                        if hasattr(subscriber, 'send'):
                            # socket对象（已在 register_subscriber 设为非阻塞）：
                            # 写满说明解析线程跟不上，丢这一块即可，
                            # 既不能阻塞源站上传线程，也不能把订阅者判死。
                            try:
                                subscriber.send(data_chunk)
                            except (BlockingIOError, InterruptedError):
                                self.stats['subscriber_dropped_bytes'] = \
                                    self.stats.get('subscriber_dropped_bytes', 0) + len(data_chunk)
                                continue
                        elif hasattr(subscriber, 'write'):
                            # 文件对象
                            subscriber.write(data_chunk)
                            subscriber.flush()
                        else:
                            raise AttributeError(f"订阅者对象不支持数据发送: {type(subscriber)}")
                        
                        # if i == 0:  # 只记录第一个订阅者的成功发送
                        #     logger.log_debug(f"[DEBUG] 成功发送到订阅者 #{i+1} [挂载点: {mount_name}]", 'ntrip')
                    except Exception as e:
                        logger.log_error(f"向解析线程订阅者 #{i+1} 发送数据失败 [挂载点: {mount_name}]: {e}", 'ntrip')
                        subscribers_to_remove.append(subscriber)
                
                # 移除失效的订阅者
                for subscriber in subscribers_to_remove:
                    try:
                        self.subscribers[mount_name].remove(subscriber)
                        logger.log_warning(f"[DEBUG] 移除解析线程失效订阅者 [挂载点: {mount_name}]", 'ntrip')
                    except ValueError:
                        pass
            
                if not self.subscribers[mount_name]:
                    del self.subscribers[mount_name]


forwarder = SimpleDataForwarder()

# 全局管理函数 扩容管理端
def initialize():
    """初始化数据转发器"""
    logger.log_system_event('数据转发器已初始化')
    return forwarder

def get_forwarder():
    """获取全局数据转发器实例"""
    return forwarder

def start_forwarder():
    """启动数据转发器"""
    forwarder.start()

def stop_forwarder():
    """停止数据转发器"""
    forwarder.stop()


def add_client(client_socket, user, mount, agent, addr, protocol_version,
               connection_id=None, initial_data=None):
    """同步添加客户端（兼容原接口）"""
    try:
        return forwarder.add_client(client_socket, user, mount, agent, addr,
                                    protocol_version, connection_id,
                                    initial_data=initial_data)
    except Exception as e:
        logger.log_error(f"添加客户端超时: {e}", 'ntrip')
        raise

def remove_client(client_info):
    """移除客户端"""
    return forwarder.remove_client(client_info)

def upload_data(mount, data_chunk, origin='local'):
    """上传数据（`origin='bus'` 表示这段数据来自总线，见 upload_data 方法）"""
    return forwarder.upload_data(mount, data_chunk, origin=origin)

def create_mount_buffer(mount):
    """创建挂载点缓冲区"""
    return forwarder.create_mount_buffer(mount)

def remove_mount_buffer(mount):
    """移除挂载点缓冲区"""
    return forwarder.remove_mount_buffer(mount)

def get_stats():
    """获取统计信息"""
    return forwarder.get_stats()

def get_client_info(mount=None):
    """获取客户端信息"""
    return forwarder.get_client_info(mount)

def force_disconnect_user(username):
    """强制断开指定用户的所有连接"""
    return forwarder.force_disconnect_user(username)

def force_disconnect_mount(mount_name):
    """强制断开挂载点"""
    return forwarder.force_disconnect_mount(mount_name)

def register_subscriber(mount_name, socket_write_end):
    """注册数据订阅者"""
    return forwarder.register_subscriber(mount_name, socket_write_end)

def unregister_subscriber(mount_name, socket_write_end):
    """注销数据订阅者"""
    return forwarder.unregister_subscriber(mount_name, socket_write_end)
