"""单 reactor 事件驱动数据面（epoll 改造）。

## 当前状态：W3 写侧完成（读 + 写 + 扇出全在本线程）

已完成：

* **W2.1** accept 抽干、连接登记、keepalive、会话表；
* **W2.2** 请求头增量状态机（`ntrip_protocol.parse_handshake` 唯一入口，
  头之后的首帧字节不丢）；
* **W2.3** 源站上传注册（`SourceRegistrar`）+ `SOURCE_STREAMING` 读侧；
* **W2.4** 下载客户端注册（`ClientRegistrar`）+ `CLIENT_STREAMING` 读侧
  （本地挂载点只读 FIN，外部挂载点按行喂 GGA）；
* **W2.5** sourcetable / OPTIONS / RTSP；
* **W2.6** 1s 定时器：握手超时 / 源站 idle / 客户端 idle / 延迟清理；
* **W2.7** `ReactorControl`：Web 踢人走命令通道，close 权收归 reactor；
* **W3.1** 每连接写队列（`bytes` 引用）+ EPOLLOUT，写空立刻取消写监听；
* **W3.3** 事件驱动扇出：源站读完一批数据**当场**推给下游，另有 100ms 兜底；
* **W3.4/W3.5** 背压按引用出队、保留最新窗口；零拷贝（同一批块被 N 个客户端共享）；
* **W3.6** 慢客户端 1MB/30s 主动断连（判定在定时器里，不在 flush 路径）；
* **W3.7** 丢弃点对齐 `0xD3` 帧首（只在丢弃路径）。

`forwarder` 在 epoll 模式下**不启 broadcast / sender 线程**，改由 reactor 在
`drain_mount()` 之后扇出。`EpollNTRIPCaster.__init__` 会主动把 forwarder 切到
事件驱动模式——如果 forwarder 已经以 thread 模式跑起来，会先把那 9 个线程
join 掉，避免两套写者写同一 socket。

## 线程契约

1. 只有 reactor 线程可以碰 selector、注册/注销 fd、读写 socket。
2. reactor 线程里禁止阻塞调用（SQLite / PBKDF2 / 文件日志）。
   W2/W3 阶段认证仍在 reactor 内同步执行（握手只发生一次），W4 再搬到
   `AuthWorkerPool`——**这是已知的、有计划的临时状态**。
3. `stop()` 可从任意线程调用：只置位 + 唤醒 self-pipe，清理在循环退出路径做。
"""

import errno
import json
import os
import queue
import selectors
import signal
import socket
import threading
import time
from collections import deque
from typing import Callable, Dict, Optional

from . import cluster_state
from . import config
from . import connection
from . import forwarder
from . import ntrip_auth
from . import ntrip_auth_pool
from . import ntrip_protocol
from . import ntrip_registrar
from . import ntrip_response
from .logger import (log_client_event, log_debug, log_error, log_info,
                     log_reject_sampled, log_system_event, log_warning)

# 单次 accept 循环上限：防止大量连接涌入时把读写事件饿死
_MAX_ACCEPT_PER_TICK = 512
# 握手阶段请求头上限（与 thread 模式 `handle_request` 的 16KB 一致）
_HANDSHAKE_MAX_BYTES = 16384
# 单次 EPOLLIN 里最多消费的字节数：源站是高吞吐的，一次抽干会让
# 其它 1w 个连接的读事件排到后面（尾部延迟）
_MAX_READ_PER_EVENT = 256 * 1024
# 单次 recv 大小
_RECV_SIZE = 16384

# 客户端 idle 判定：只在挂载点没有在线源时才计时（有源时数据本身就是心跳）
_IDLE_SCAN_BATCH = 2048


class Session:
    """一条连接的会话状态。

    用 `__slots__` 而非 dict：12k 连接时 dict 的哈希表开销约多 1/3，
    而 W5 的内存预算要求每连接 ≤33KB。字段固定也让拼错名字立刻报错。

    `role` 与 `state` 分开：role 表示"它是什么"（源站/下载），state 表示
    "它现在在哪一步"，两者组合出 4 个合法状态，避免了单一 state 枚举
    里既要有 role 又要有阶段的混乱。
    """

    __slots__ = (
        'sock', 'addr', 'fd', 'role', 'state',
        'inbuf', 'out_queue', 'out_off', 'wbuf_bytes',
        'mount', 'username', 'user_agent', 'ntrip_version', 'protocol_type',
        'connection_id', 'client_info', 'ext_holder', 'ext_acquired',
        'is_external', 'gga_enabled', 'gga_buf',
        'mount_connection_established', 'last_activity', 'connected_at',
        'bytes_in', 'bytes_out', 'bytes_reported',
        'closing', 'close_after_flush', 'registered_events',
        'slow_since', 'auth_queued_at',
        # 写路径诊断计数器（§9.5 的假设验证）。__slots__ 下不能临时加属性，
        # 所以即使不需要统计也要占位——每个 int 常驻 8 字节，12k 连接 = 384KB，
        # 可以接受；只在 `[io] stats_write_path = true` 时才递增。
        'flush_calls', 'write_events', 'first_send_blocked', 'empty_flushes',
        'flush_from_fanout', 'flush_from_write_event', 'flush_from_retry',
        # 写退避（§9.5 修复）：空转后到哪一刻之前不许再试。
        # `write_retry_at` 是单调时钟时刻，`write_backoff` 是当前退避档位，
        # `write_backoff_blocked` 是"被退避挡下、连 send 都没发"的次数——
        # 这个数越大说明省下的系统调用越多。
        'write_retry_at', 'write_backoff', 'write_backoff_blocked',
    )

    def __init__(self, sock: socket.socket, addr: tuple, fd: int):
        self.sock = sock
        self.addr = addr
        self.fd = fd

        self.role = 'pending'          # pending | source | client
        self.state = 'handshake'       # handshake | source_stream | client_stream

        self.inbuf = bytearray()
        # 写队列是 **bytes 引用队列**（不是拼接的大 buffer）：
        # 扇出时同一批 RTCM 块被 N 个客户端共享，append 只加引用不加拷贝。
        self.out_queue = deque()
        self.out_off = 0               # 队首已写出的偏移
        self.wbuf_bytes = 0            # 队列里尚未写出的字节数（增量维护，不每次求和）

        self.mount = ''
        self.username = ''
        self.user_agent = ''
        self.ntrip_version = '1.0'
        self.protocol_type = 'ntrip1_0'

        self.connection_id = None
        self.client_info = None
        self.ext_holder = ''
        self.ext_acquired = False
        self.is_external = False
        self.gga_enabled = False
        self.gga_buf = bytearray()

        self.mount_connection_established = False
        self.connected_at = time.monotonic()
        self.last_activity = self.connected_at
        self.auth_queued_at = 0.0      # 投进认证池的时刻（握手排队耗时打点）

        self.bytes_in = 0
        self.bytes_out = 0
        self.bytes_reported = 0        # 已上报到 connection 记账的累计字节

        self.closing = False
        self.close_after_flush = False
        self.registered_events = selectors.EVENT_READ
        self.slow_since = None         # 积压超阈值的起始时刻（S1 秒表）

        # 写路径诊断（§9.5）：
        #   flush_calls         —— `_flush_out` 被调用的次数
        #   write_events        —— 其中由 EPOLLOUT 触发的次数
        #   first_send_blocked  —— 进入时队列非空但**首字节就 EAGAIN** 的次数
        #                          （= 纯浪费的 epoll_ctl + send 系统调用）
        #   empty_flushes       —— 进入时队列为空、什么都没做的次数
        self.flush_calls = 0
        self.write_events = 0
        self.first_send_blocked = 0
        self.empty_flushes = 0
        # 调用来源拆分：扇出直接写 vs EPOLLOUT 事件驱动写。
        # 这两个数决定修复方式完全不同——
        #   扇出占多数 → 应该"写入后别立刻重试"，等 EPOLLOUT；
        #   事件占多数 → 应该做退避，别 1Hz 帧一到就抢着写。
        self.flush_from_fanout = 0
        self.flush_from_write_event = 0
        self.flush_from_retry = 0
        # 写退避（§9.5）：首字节就 EAGAIN 之后，在 `write_retry_at` 之前
        # 不再尝试写。初值 0 表示"随时可写"，不改变正常路径的行为。
        self.write_retry_at = 0.0
        self.write_backoff = 0.0
        self.write_backoff_blocked = 0

    # 与旧 NTRIPHandler 同名，日志/注册器可以直接复用
    @property
    def client_address(self):
        return self.addr

    def __repr__(self):
        return (f"Session(fd={self.fd}, role={self.role}, state={self.state}, "
                f"mount={self.mount!r})")


class EpollNTRIPCaster:
    """与 `NTRIPCaster` 同构的事件驱动实现。

    对外接口保持一致（`start/stop/get_performance_stats/running`），
    `main.py` 的线程编排、Web 健康检查、优雅停机都不用改。
    """

    # 自证字段：启动日志与 /api 健康检查都读它。
    # 不能靠 `config.IO_MODE` 判断——配置写 epoll 但平台不支持时会回落，
    # 那时配置说 epoll、实现却是 thread，只有类属性说真话。
    io_mode = 'epoll'

    def __init__(self, db_manager):
        self.db_manager = db_manager

        self.server_socket: Optional[socket.socket] = None
        self.selector: Optional[selectors.BaseSelector] = None

        self.running = False
        self._thread: Optional[threading.Thread] = None

        # 会话表：fd -> Session
        self._sessions: Dict[int, Session] = {}
        # connection_id -> Session（Web 踢人 / forwarder 回投关闭用）
        self._by_conn_id: Dict[str, Session] = {}
        # mount -> Session（在线的源站会话）。同 IP 重连要"真正回收旧会话"，
        # 必须能 O(1) 找到它；遍历 12k 会话找一条源站在重连风暴里是 O(N²)。
        self._source_by_mount: Dict[str, Session] = {}

        self.source_registrar = ntrip_registrar.SourceRegistrar(db_manager)
        self.client_registrar = ntrip_registrar.ClientRegistrar(db_manager)
        # 跨进程状态门面。S0 = 单进程 read-through（与直连 connection 等价）；
        # S1 之后这里是共享内存后端，reactor 只允许调它的纯内存方法。
        self._cluster = cluster_state.get_cluster_state()
        # 同 IP 重连时由本 reactor 真正关掉旧源站 socket（fd 所有权不旁落）
        self.source_registrar.set_replace_hook(self._take_over_source)

        # 认证工作池（W4.1）：reactor 绝不碰 SQLite / PBKDF2
        self.auth_pool: Optional[ntrip_auth_pool.AuthWorkerPool] = None

        # 跨线程命令通道：self-pipe 负责唤醒 select，queue 携带命令
        self._cmd_queue: 'queue.SimpleQueue[Callable[[], None]]' = queue.SimpleQueue()
        self._wake_r: Optional[socket.socket] = None
        self._wake_w: Optional[socket.socket] = None

        # 延迟清理：[(deadline, mount, buffer_obj)]
        self._dead_buffers = []

        # 统计（字段名与 NTRIPCaster 对齐）
        self.active_connections = 0
        self.total_connections = 0
        self.rejected_connections = 0
        self.accept_errors = 0
        self.handshake_timeouts = 0
        self.idle_timeouts = 0
        self.kicked = 0
        self.slow_clients_kicked = 0
        # 握手排队耗时（W7.1）：源站被客户端风暴饿死的唯一直接证据。
        # 只留 max + 分档计数，不采样明细——热路径上不能分配对象。
        self.auth_wait_max = 0.0
        self.auth_wait_over_100ms = 0
        self.auth_wait_over_1s = 0
        self.auth_wait_over_5s = 0
        self.source_auth_wait_max = 0.0

        self._next_housekeeping = 0.0
        self._next_fanout_sweep = 0.0
        self._next_stats_flush = 0.0
        self._prev_close_hook = None
        self._stopping = False
        self._shutdown_grace = None     # None = 取 [io] shutdown_grace

        # ---- 写路径诊断（§9.5） ----
        # 假设：1 Hz × 6,000 客户端下，扇出写完立刻取消 EPOLLOUT，但下一秒
        # 内核缓冲往往还是满的 → 立刻 EPOLLOUT → 首字节 EAGAIN → 再挂回去。
        # 每次来回 = 2 次 epoll_ctl(MOD) + 1 次空 send。
        # 默认开：只增几个 int，压测/线上都无害；关掉可省掉 4 条自增指令。
        self._stats_write_path = bool(
            getattr(config, 'IO_STATS_WRITE_PATH', True))
        # 全局聚合（避免压测后遍历 1w 个 Session）
        self.flush_calls_total = 0
        self.write_events_total = 0
        self.first_send_blocked_total = 0
        self.empty_flushes_total = 0
        self.flush_fanout_total = 0
        self.flush_wrev_total = 0
        self.flush_retry_total = 0
        # `_set_events` 实际发起的 modify 次数（判断 epoll_ctl 有没有被省掉）
        self.selector_modifies_total = 0
        self.write_backoff_blocked_total = 0

        # ---- 调试旁听（默认关闭）----
        # `NTRIP_DUMP_SOURCE=/path.bin` 把源站读到的字节原样追加落盘，
        # 供"源站内容 vs 客户端内容"逐帧比对。只在排障时开，不参与业务。
        self._dump_fp = None
        _dump_path = getattr(config, 'IO_DUMP_SOURCE', '') or ''
        if _dump_path:
            try:
                self._dump_fp = open(_dump_path, 'wb', buffering=0)
                log_warning(f"源站入站字节正在 dump 到 {_dump_path}（排障用，记得关）")
            except OSError as exc:
                log_warning(f"无法打开 dump 文件 {_dump_path}: {exc}")

        # ---- 写退避（§9.5 修复）----
        # 退避档位与上限从配置读，默认 20ms 起、500ms 封顶。上限必须
        # 明显小于一个 RTCM 帧周期（1 Hz），否则慢客户端会积累积压。
        self._write_backoff_base = max(
            0.0, float(getattr(config, 'IO_WRITE_BACKOFF_BASE', 0.02) or 0.0))
        self._write_backoff_cap = max(
            self._write_backoff_base,
            float(getattr(config, 'IO_WRITE_BACKOFF_MAX', 0.5) or 0.5))
        if self._write_backoff_base <= 0:
            # 0 表示关闭退避（回退到 W8 之前的行为）
            self._write_backoff_enabled = False
            self._backoff_sessions = set()
        else:
            self._write_backoff_enabled = True
            # 只放"正在退避"的会话；正常路径永远不往里加，所以
            # `_pump_write_retries` 的 `if not self._backoff_sessions` 是
            # 一个纯指针比较级别的早退。
            self._backoff_sessions = set()

        # 扇出归 reactor：立刻把 forwarder 切到事件驱动模式。
        # 必须在这里（而不是 start 里）做——forwarder 可能已被 main 以
        # thread 模式启动过，两种写者并存会串包。
        try:
            forwarder.get_forwarder().set_event_driven(True)
        except Exception as exc:
            log_warning(f"切换 forwarder 事件驱动模式失败: {exc}")

    # ==================== 生命周期 ====================

    def start(self):
        """启动 reactor（阻塞，占住调用线程）。"""
        try:
            self._setup_listener()
            self._setup_wakeup()
            self._setup_auth_pool()
            self._install_close_hook()
            self.running = True
            self._thread = threading.current_thread()
            self._install_dump_signal()
            self._loop()
        except Exception as exc:
            self.running = False
            log_error(f"reactor 主循环异常: {exc}", exc_info=True)
        finally:
            try:
                if self._stopping:
                    self._drain_before_exit()
            except Exception as exc:
                log_warning(f"停机排空异常: {exc}")
            self._teardown()

    def stop(self, grace=None):
        """请求停止（可从任意线程调用）。

        `grace` 给"把在途数据写完"留一个窗口（默认 `[io] shutdown_grace`）。
        不设宽限期的话，停机瞬间还在 wbuf 里的那几帧会被直接丢掉——
        对 RTK 流来说就是末帧截断，接收机要重新收敛。
        """
        if not self.running:
            return
        self._shutdown_grace = (float(getattr(config, 'IO_SHUTDOWN_GRACE', 10) or 10)
                                if grace is None else float(grace))
        self._stopping = True
        self.running = False
        self._wake()

    def _grace_seconds(self) -> float:
        """停机宽限期：显式入参优先，否则取配置。"""
        if self._shutdown_grace is not None:
            return float(self._shutdown_grace)
        return float(getattr(config, 'IO_SHUTDOWN_GRACE', 10) or 10)

    def _drain_before_exit(self):
        """停止接入后，尽最后一次努力把写队列推完。

        只做"一次尽力而为"：每轮 flush 后把 selector 等 50ms，
        直到队列全空或宽限期用完。**不再读新数据**——此时源站已经不再
        接收，继续读只会让停机动不了。
        """
        deadline = time.monotonic() + max(0.0, self._grace_seconds())
        pending = 0
        while time.monotonic() < deadline:
            pending = 0
            for sess in list(self._sessions.values()):
                if sess.closing or not sess.out_queue:
                    continue
                # force=True：停机必须无视写退避，否则退避窗口内的会话
                # 会被跳过，末帧就丢在队列里了（E01 要求末帧不滞留）。
                self._flush_out(sess, force=True)
                if not sess.closing and sess.out_queue:
                    pending += sess.wbuf_bytes
            if pending == 0:
                break
            if self.selector is not None:
                try:
                    self.selector.select(0.05)
                except (OSError, ValueError):
                    break
            self._dispatch_commands()

        if pending:
            log_warning(f"停机宽限期用尽，仍有 {pending} 字节未写出")

    def _install_close_hook(self):
        """接管"关闭客户端 socket"的权力（fd 单一所有权，G3 硬门禁）。"""
        self._prev_close_hook = forwarder._close_hook
        forwarder.set_close_hook(self._on_forwarder_close)
        forwarder.set_fanout_notifier(self._on_fanout_notify)

    def _uninstall_close_hook(self):
        if forwarder._close_hook is self._on_forwarder_close:
            forwarder.set_close_hook(self._prev_close_hook)
        forwarder.set_fanout_notifier(None)

    def _on_fanout_notify(self, mount: str):
        """`forwarder.upload_data` 有新数据时被调用（W4.3）。

        外部 relay 线程往 mount 里写数据时，如果不通知 reactor，
        扇出最多要等 100ms 兜底扫描。这里把它变成一次唤醒。

        reactor 自己的源站读路径**不需要**这个通知——`_read_source` 的
        finally 里已经扇出了一次，再投命令就是白跑一趟。
        """
        if threading.current_thread() is self._thread:
            return
        self.submit(lambda: self._fanout(mount))

    # ==================== 初始化 ====================

    def _setup_listener(self):
        host = getattr(config, 'NTRIP_HOST', '0.0.0.0') or '0.0.0.0'
        port = config.NTRIP_PORT
        backlog = int(getattr(config, 'IO_LISTEN_BACKLOG', 4096) or 4096)

        # listen(2) 的 backlog 会被内核 clamp 到 net.core.somaxconn，而超额部分
        # 静默生效为 0 —— 用户以为设了 65535，实际 accept 队列只有 4096。
        # 12,000 个客户端在重连风暴里 15 秒内涌入时，超出部分会被丢 SYN，
        # 客户端重传到 30s 超时（现场表现：只连上 5,200 条，其余"连接失败"）。
        try:
            with open('/proc/sys/net/core/somaxconn') as f:
                somaxconn = int(f.read().strip())
            if backlog > somaxconn:
                log_warning(
                    f"listen backlog={backlog} 超过 net.core.somaxconn={somaxconn}，"
                    f"实际生效 {somaxconn}。请执行 "
                    f"sysctl -w net.core.somaxconn={backlog}"
                )
                backlog = somaxconn
        except (OSError, ValueError):
            pass

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.setblocking(False)
        sock.bind((host, port))
        sock.listen(backlog)

        self.server_socket = sock
        self.selector = selectors.DefaultSelector()
        self.selector.register(sock, selectors.EVENT_READ, ('listen', None))

        log_system_event(
            f"NTRIP reactor 已启动，监听 {host}:{port}，"
            f"IO 模型={config.IO_MODE}，backlog={backlog}"
        )

    def _setup_wakeup(self):
        """self-pipe：把"另一个线程想投命令/想停机"变成一次可 select 的读事件。"""
        self._wake_r, self._wake_w = socket.socketpair()
        self._wake_r.setblocking(False)
        self._wake_w.setblocking(False)
        self.selector.register(self._wake_r, selectors.EVENT_READ, ('wakeup', None))

    def _wake(self):
        w = self._wake_w
        if w is None:
            return
        try:
            w.send(b'\x00')
        except (BlockingIOError, OSError):
            pass

    def _setup_auth_pool(self):
        """启动认证工作池。

        `auth_in_threadpool=false` 时保留同步语义（排查"是不是池的问题"时用），
        但生产上必须开——PBKDF2 一万轮会把整个 reactor 卡住。
        """
        if not getattr(config, 'IO_AUTH_IN_THREADPOOL', True):
            log_warning("认证在 reactor 线程内同步执行（auth_in_threadpool=false），"
                        "高并发下会造成握手抖动")
            return
        workers = int(getattr(config, 'IO_AUTH_WORKERS', 8) or 8)
        max_pending = int(getattr(config, 'IO_AUTH_QUEUE_MAX', 1024) or 1024)
        self.auth_pool = ntrip_auth_pool.AuthWorkerPool(
            workers=workers, max_pending=max_pending)
        self.auth_pool.start()
        log_system_event(f"认证工作池已启动（{workers} 线程，队列上限 {max_pending}）")

    def _teardown(self):
        """统一回收：先关会话，再关 listen，最后关 selector。"""
        for sess in list(self._sessions.values()):
            try:
                self._release_session(sess, reason='shutdown')
            except Exception:
                pass
        self._sessions.clear()
        self._by_conn_id.clear()
        self._source_by_mount.clear()

        if self.auth_pool is not None:
            self.auth_pool.stop()
            self.auth_pool = None

        if self.server_socket is not None:
            try:
                self.selector.unregister(self.server_socket)
            except (KeyError, ValueError, AttributeError):
                pass
            self._close_socket(self.server_socket)
            self.server_socket = None

        if self._wake_r is not None:
            self._close_socket(self._wake_r)
            self._wake_r = None
        if self._wake_w is not None:
            self._close_socket(self._wake_w)
            self._wake_w = None

        if self.selector is not None:
            try:
                self.selector.close()
            except Exception:
                pass
            self.selector = None

        self._uninstall_close_hook()
        # 交还扇出所有权：thread 模式重启时 forwarder 要能把线程再拉起来
        try:
            forwarder.get_forwarder().set_event_driven(False)
        except Exception:
            pass
        self.active_connections = 0
        self._thread = None
        log_system_event("NTRIP reactor 已停止")

    # ==================== 主循环 ====================

    def _loop(self):
        timeout = float(getattr(config, 'IO_SELECT_TIMEOUT', 1.0) or 1.0)
        # 有订阅者时把 select 上限压到 100ms：兜底扇出必须有可预期的最大延迟，
        # 不能因为系统安静就让"等 select 超时"决定数据的滞留时间。
        fanout_timeout = float(getattr(config, 'IO_FANOUT_SWEEP_INTERVAL', 0.1) or 0.1)

        while self.running:
            wait = (min(timeout, fanout_timeout)
                    if self._has_clients() else timeout)
            # 有会话正在退避时，把睡眠压到"最近一个到期时刻"。退避期间写
            # 监听已摘掉（见 `_arm_write_backoff`），所以这里可以放心地
            # sleep 到到期，不会像第一版那样被就绪的 EPOLLOUT 反复打断。
            if self._backoff_sessions:
                now = time.monotonic()
                nearest = min(s.write_retry_at for s in self._backoff_sessions)
                wait = min(wait, max(nearest - now, 0.0))
            try:
                events = self.selector.select(wait)
            except (OSError, ValueError) as exc:
                if not self.running:
                    break
                log_error(f"selector.select 异常: {exc}", exc_info=True)
                time.sleep(0.05)
                continue

            for key, mask in events:
                kind, sess = key.data
                if kind == 'listen':
                    self._on_listen_readable()
                elif kind == 'wakeup':
                    self._drain_wakeup()
                else:
                    self._on_session_event(sess, mask)

            self._dispatch_commands()
            self._pump_write_retries()
            self._scan_timers()

            now = time.monotonic()
            if now >= self._next_fanout_sweep:
                self._next_fanout_sweep = now + fanout_timeout
                self._sweep_fanout()

    def _drain_wakeup(self):
        r = self._wake_r
        if r is None:
            return
        try:
            while True:
                if not r.recv(4096):
                    break
        except (BlockingIOError, InterruptedError):
            pass
        except OSError:
            pass

    # ==================== 监听与接入（W2.1） ====================

    def _on_listen_readable(self):
        """一次把 accept 队列抽干（直到 EAGAIN）。"""
        assert self.server_socket is not None
        for _ in range(_MAX_ACCEPT_PER_TICK):
            try:
                conn, addr = self.server_socket.accept()
            except (BlockingIOError, InterruptedError):
                return
            except OSError as exc:
                err = getattr(exc, 'errno', None)
                if err in (errno.EMFILE, errno.ENFILE, errno.ENOBUFS, errno.ENOMEM):
                    self.accept_errors += 1
                    log_warning(f"accept 资源耗尽(errno={err})，退避 0.2s")
                    time.sleep(0.2)
                    return
                if err in (errno.ECONNABORTED, errno.EPROTO):
                    continue
                log_error(f"accept 失败: {exc}")
                return

            if not self._cluster.admit(self.active_connections):
                self.rejected_connections += 1
                self._close_socket(conn)
                continue

            self._accept_session(conn, addr)

    def _accept_session(self, conn: socket.socket, addr: tuple):
        conn.setblocking(False)
        try:
            fd = conn.fileno()
        except OSError:
            self._close_socket(conn)
            return
        if fd < 0:
            self._close_socket(conn)
            return

        self._configure_socket(conn)
        self._configure_keepalive(conn)

        sess = Session(sock=conn, addr=addr, fd=fd)
        self._sessions[fd] = sess
        self.total_connections += 1
        self.active_connections += 1

        try:
            self.selector.register(conn, selectors.EVENT_READ, ('session', sess))
        except (KeyError, ValueError) as exc:
            log_error(f"注册连接 {addr} 失败: {exc}")
            self._release_session(sess, reason='register_failed')
            return

        log_debug(f"新连接 {addr} fd={fd} 等待握手")

    @staticmethod
    def _configure_socket(sock: socket.socket):
        """接入后的 socket 选项：延迟与内存两个方向都要管。

        **TCP_NODELAY**：RTK 是低频小包（~800B / 200ms），Nagle 会把它们攒到
        MSS 或 ACK 返回才发，白白增加 40ms 级延迟。接收机对延迟敏感，必须关。

        **SO_RCVBUF / SO_SNDBUF**：这是 794MB 机器能不能撑住 12,000 连接的
        决定性一项。Linux 默认 tcp_rmem 中间值是 128KB、tcp_wmem 是 16KB，
        而 socket 缓冲属于**内核态不可回收内存**：
            12,000 × (128KB + 16KB) ≈ 1.7GB
        进程 RSS 里一个字节都看不到，OOM 时才发现。显式设成 16KB/16KB 后
        这部分降到 ~380MB（内核会按 2 倍记账，实际各 32KB）。
        订阅者只发一个 GET 头、之后纯下行，16KB 收缓冲绰绰有余。
        """
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass

        for opt, value in ((socket.SO_RCVBUF,
                            int(getattr(config, 'IO_SOCKET_RCVBUF', 0) or 0)),
                           (socket.SO_SNDBUF,
                            int(getattr(config, 'IO_SOCKET_SNDBUF', 0) or 0))):
            if value <= 0:
                continue          # 0 = 保留系统默认（大内存机器可以不管）
            try:
                sock.setsockopt(socket.SOL_SOCKET, opt, value)
            except OSError as exc:
                log_debug(f"设置 socket 缓冲失败({opt}={value}): {exc}", 'ntrip')

    @staticmethod
    def _configure_keepalive(sock: socket.socket):
        """与 `NTRIPHandler._configure_keepalive` 参数一致。"""
        try:
            if not config.TCP_KEEPALIVE['enabled']:
                return
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            if hasattr(socket, 'TCP_KEEPIDLE'):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE,
                                config.TCP_KEEPALIVE['idle'])
            if hasattr(socket, 'TCP_KEEPINTVL'):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL,
                                config.TCP_KEEPALIVE['interval'])
            if hasattr(socket, 'TCP_KEEPCNT'):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT,
                                config.TCP_KEEPALIVE['count'])
        except OSError:
            pass

    # ==================== 会话事件 ====================

    def _on_session_event(self, sess: Session, mask: int):
        if sess.closing:
            return
        if mask & selectors.EVENT_WRITE:
            if self._stats_write_path:
                sess.write_events += 1
            self._flush_out(sess, 'write')
            if sess.closing:
                return
        if mask & selectors.EVENT_READ:
            self._on_readable(sess)

    def _on_readable(self, sess: Session):
        if sess.state == 'auth_pending':
            # 认证在 worker 里跑：此刻绝不能读——数据留在内核缓冲里，
            # 等 Decision 回来切成流式状态再读，避免"读了一半状态还没定"。
            return
        if sess.state == 'source_stream':
            self._read_source(sess)
        elif sess.state == 'client_stream':
            self._read_client(sess)
        else:
            self._read_handshake(sess)

    def _recv(self, sess: Session, size: int = _RECV_SIZE):
        """返回 bytes；EAGAIN 返回 None；对端关闭返回 b''。"""
        try:
            return sess.sock.recv(size)
        except (BlockingIOError, InterruptedError):
            return None
        except (ConnectionResetError, ConnectionAbortedError):
            return b''
        except OSError as exc:
            log_debug(f"读取 {sess.addr} 失败: {exc}")
            return b''

    # ==================== 握手状态机（W2.2） ====================

    def _read_handshake(self, sess: Session):
        data = self._recv(sess, 8192)
        if data is None:
            return
        if not data:
            self._release_session(sess, reason='peer_closed')
            return

        sess.inbuf += data
        sess.bytes_in += len(data)
        sess.last_activity = time.monotonic()

        result = ntrip_protocol.parse_handshake(bytes(sess.inbuf), _HANDSHAKE_MAX_BYTES)

        if not result.complete:
            if len(sess.inbuf) > _HANDSHAKE_MAX_BYTES:
                self._reject_handshake(sess, '1.0', 400,
                                       "Bad Request: request header too large",
                                       protocol_type='ntrip1_0')
            return

        if not result.ok:
            version = result.ntrip_version or '1.0'
            self._reject_handshake(sess, version,
                                   result.error_code or 400,
                                   result.error_message or "Bad Request",
                                   protocol_type=result.protocol_type or 'ntrip1_0')
            return

        # 头已完整：释放 inbuf，尾随字节单独交给数据通道
        trailing = result.trailing
        sess.inbuf = bytearray()

        sess.mount = result.mount
        sess.user_agent = result.user_agent
        sess.ntrip_version = result.ntrip_version
        sess.protocol_type = result.protocol_type

        log_debug(f"握手完成 {sess.addr}: {result.method} {result.path} "
                  f"({result.protocol_type})")

        self._dispatch(sess, result, trailing)

    def _dispatch(self, sess: Session, result, trailing: bytes):
        method = (result.method or '').upper()
        path = result.path or ''
        protocol_type = result.protocol_type or 'ntrip1_0'

        if method in ('SOURCE', 'POST'):
            self._start_source(sess, result, trailing)
            return

        if method == 'GET':
            if protocol_type in ('ntrip1_0_http', 'ntrip2_0', 'ntrip1_0', 'ntrip0_8'):
                if path.strip().lower() in ntrip_registrar.SOURCETABLE_PATHS:
                    self._send_sourcetable(sess)
                else:
                    self._start_client(sess, result, trailing)
            else:
                # 普通 HTTP GET：只有 / 有内容，其余 404（与旧 handle_http_get 一致）
                if path in ('/', ''):
                    body = ("<!DOCTYPE html><html><head><title>NTRIP Caster</title>"
                            "</head><body><h1>NTRIP Caster Server</h1>"
                            "<p>This is an NTRIP Caster server.</p></body></html>")
                    resp = ntrip_response.http_response(
                        "HTTP/1.1 200 OK", content_type="text/html", content=body,
                        protocol_type=protocol_type,
                        ntrip_version=sess.ntrip_version)
                else:
                    resp = ntrip_response.error_response(
                        sess.ntrip_version, 404, "Not Found",
                        protocol_type=protocol_type)
                self._queue_out(sess, resp, close_after=True)
            return

        if method == 'OPTIONS':
            resp = ntrip_response.http_response(
                "HTTP/1.1 200 OK", content_type="text/plain", content="",
                protocol_type=protocol_type, ntrip_version=sess.ntrip_version)
            self._queue_out(sess, resp, close_after=True)
            return

        if method in ('DESCRIBE', 'SETUP', 'PLAY', 'PAUSE', 'TEARDOWN', 'RECORD'):
            self._handle_rtsp(sess, result, trailing)
            return

        resp = ntrip_response.error_response(
            sess.ntrip_version, 405, f"Method Not Allowed: {method}",
            protocol_type=protocol_type)
        self._queue_out(sess, resp, close_after=True)

    def _reject_handshake(self, sess: Session, ntrip_version, code, message,
                          protocol_type='ntrip1_0'):
        resp = ntrip_response.error_response(ntrip_version, code, message,
                                             protocol_type=protocol_type)
        self._queue_out(sess, resp, close_after=True)

    # ==================== 源站上传（W2.3 / W4.1） ====================

    def _auth_async(self) -> bool:
        return self.auth_pool is not None and self.auth_pool._running

    def _start_source(self, sess: Session, result, trailing: bytes):
        """源站注册入口：优先丢给工作池，池不可用则同步执行。

        **走 hi 车道**（`priority=True`）：源站握手与客户端订阅同队时，
        12,000 条订阅的重连风暴会把源站握手压到 10s 以外，而接收机侧的
        `NTRIP_HANDSHAKE_TIMEOUT = 10` 是硬超时 —— 源站会自己断开。
        """
        params = (result.path, sess.addr[0], result.user_agent,
                  result.ntrip_version, result.protocol_type,
                  result.headers.get('authorization', ''),
                  result.password or '', sess.sock)

        if not self._auth_async():
            self._finish_source(sess, trailing,
                                self.source_registrar.register(*params))
            return

        sess.role = 'source_pending'
        sess.state = 'auth_pending'
        sess.inbuf = bytearray(trailing or b'')     # 尾随首帧先存着，成功后再推
        sess.last_activity = time.monotonic()
        sess.auth_queued_at = sess.last_activity
        submitted = self.auth_pool.try_submit(
            lambda: self._auth_task(sess, self.source_registrar.register, params,
                                    self._finish_source),
            priority=True)

        if not submitted:
            sess.role = 'pending'
            sess.inbuf = bytearray()
            self.rejected_connections += 1
            self._reject_handshake(sess, sess.ntrip_version, 503,
                                   "Server busy, retry later",
                                   sess.protocol_type)

    def _auth_task(self, sess: Session, fn, params, finisher):
        """在 worker 线程里执行注册，然后把结果投回 reactor（不碰 socket）。"""
        try:
            decision = fn(*params)
        except Exception as exc:
            log_error(f"注册任务异常: {exc}", exc_info=True)
            decision = None
        self.submit(lambda: finisher(sess, bytes(sess.inbuf), decision))

    def _record_auth_wait(self, sess: Session, role: str):
        """记录握手在认证池里的排队耗时（W7.1 观测点）。

        这是"源站是否被客户端风暴饿死"的唯一直接证据。只累计 max 与分档
        计数：热路径不能分配对象，也不能每次握手写一行日志。
        """
        queued = sess.auth_queued_at
        if not queued:
            return
        sess.auth_queued_at = 0.0
        waited = time.monotonic() - queued
        if waited > self.auth_wait_max:
            self.auth_wait_max = waited
        if role == 'source' and waited > self.source_auth_wait_max:
            self.source_auth_wait_max = waited
        if waited >= 5:
            self.auth_wait_over_5s += 1
        elif waited >= 1:
            self.auth_wait_over_1s += 1
        elif waited >= 0.1:
            self.auth_wait_over_100ms += 1

    def _finish_source(self, sess: Session, trailing: bytes, decision):
        """回到 reactor 线程：先把会话已关闭的副作用回滚，再改状态。"""
        self._record_auth_wait(sess, role='source')

        if decision is None:
            self._rollback_decision(None, role='source', mount=sess.mount,
                                    sock=sess.sock)
            self._queue_out(sess, ntrip_response.error_response(
                sess.ntrip_version, 500, "Internal Server Error",
                protocol_type=sess.protocol_type), close_after=True)
            return

        if sess.closing:
            self._rollback_decision(decision, role='source', sock=sess.sock)
            return

        sess.inbuf = bytearray()
        sess.mount = decision.mount
        sess.username = decision.username

        if not decision.ok:
            log_info(f"源站注册被拒 {sess.addr}: {decision.reason}")
            self._queue_out(sess, decision.response, close_after=True)
            return

        # 迟到的 Decision：本会话还在排队时，更晚的连接已经接管了同一个
        # 挂载点（同 IP 重连）。这份判定若落地，会把新源站的在线记录顶掉，
        # 而两个会话同时 `_feed_source` 写同一个缓冲区 → RTCM 帧交错。
        current = self._source_by_mount.get(decision.mount)
        if current is not None and current is not sess and not current.closing:
            log_warning(f"源站注册结果已过期，放弃 {sess.addr}: "
                        f"mount={decision.mount}（已被更晚的连接接管）")
            self._rollback_decision(decision, role='source', sock=sess.sock)
            self._queue_out(sess, ntrip_response.error_response(
                sess.ntrip_version, 409,
                f"Mount point {decision.mount} superseded by a newer connection",
                protocol_type=sess.protocol_type), close_after=True)
            return

        sess.role = 'source'
        sess.state = 'source_stream'
        sess.mount_connection_established = True
        sess.last_activity = time.monotonic()
        self._source_by_mount[sess.mount] = sess

        # 头之后紧跟的字节是源站首帧，必须先于任何后续读取送入转发器
        if trailing:
            self._feed_source(sess, trailing)

        self._queue_out(sess, decision.response)
        self._fanout(sess.mount)
        log_info(f"源站已连接: mount={sess.mount} 来自 {sess.addr[0]}")

    def _read_source(self, sess: Session):
        budget = _MAX_READ_PER_EVENT
        try:
            while budget > 0:
                data = self._recv(sess, min(budget, _RECV_SIZE))
                if data is None:
                    return
                if not data:
                    self._release_session(sess, reason='source_closed')
                    return
                budget -= len(data)
                sess.bytes_in += len(data)
                sess.last_activity = time.monotonic()
                self._feed_source(sess, data)
        finally:
            # 一次 EPOLLIN 里的所有块处理完再扇出一次：
            # 既避免同一批数据被拆成多次扇出，也保证"读完就推"（F6 尾部滞留）。
            if not sess.closing:
                self._fanout(sess.mount)

    def _feed_source(self, sess: Session, data: bytes):
        # 调试旁听：`NTRIP_DUMP_SOURCE=/path.bin` 时把源站入站字节原样落盘。
        # 用于"客户端收到的内容与源站给的内容是否一致"的逐帧比对，
        # 默认关闭，热路径只多一次 `if None`。
        if self._dump_fp is not None:
            try:
                self._dump_fp.write(data)
            except OSError:
                self._dump_fp = None
        try:
            forwarder.upload_data(sess.mount, data)
        except Exception as exc:
            log_error(f"挂载点 {sess.mount} 写入转发器失败: {exc}", exc_info=True)

    # ==================== 下载客户端（W2.4 / W4.1） ====================

    def _start_client(self, sess: Session, result, trailing: bytes = b''):
        """订阅注册入口：优先丢给工作池，池不可用则同步执行。

        `trailing` 对下载侧的含义与源站不同：外部挂载点 + 开 GGA 转发时，
        它是握手同包到达的 GGA 行，认证成功后才喂给 relay。
        """
        params = (result.path, sess.addr[0], result.user_agent,
                  result.ntrip_version, result.protocol_type,
                  result.headers.get('authorization', ''),
                  sess.sock)

        # 快路径：免认证匿名订阅 + 挂载点在线 → 判定里一定不碰库，直接在
        # reactor 内做完。省掉 提交→worker→回投 的两次线程切换（每条 1~2ms），
        # 300/s 的建连风暴才不会把 30 秒超时撞满。
        # full 模式 / 离线挂载点 / 外部 relay 一律走池子（那边要撞 SQLite）。
        if not self._auth_async() or (
                getattr(config, 'IO_AUTH_INLINE_ANON', True)
                and self.client_registrar.can_decide_inline(
                    result.path, sess.addr[0])):
            self._finish_client(sess, trailing,
                                self.client_registrar.register(*params))
            return

        sess.state = 'auth_pending'
        sess.inbuf = bytearray(trailing or b'')
        sess.last_activity = time.monotonic()
        submitted = self.auth_pool.try_submit(
            lambda: self._auth_task(sess, self.client_registrar.register, params,
                                    self._finish_client))

        if not submitted:
            sess.inbuf = bytearray()
            self.rejected_connections += 1
            self._reject_handshake(sess, sess.ntrip_version, 503,
                                   "Server busy, retry later",
                                   sess.protocol_type)

    def _finish_client(self, sess: Session, trailing: bytes, decision):
        self._record_auth_wait(sess, role='client')

        if decision is None:
            self._rollback_decision(None, role='client', mount=sess.mount)
            self._queue_out(sess, ntrip_response.error_response(
                sess.ntrip_version, 500, "Internal Server Error",
                protocol_type=sess.protocol_type), close_after=True)
            return

        if sess.closing:
            # 会话在等认证期间断了：客户端已被 add_client 登记，
            # 必须摘掉，否则占着名额且没有 socket 可写
            self._rollback_decision(decision, role='client')
            return

        sess.inbuf = bytearray()
        sess.mount = decision.mount
        sess.username = decision.username

        if not decision.ok:
            # 离线 404 / 挂载点不存在这两种拒绝，是"源站闪断 → 全量订阅重连"
            # 时唯一的高频日志源（实测 250 行/s）。它们按挂载点限频，
            # 与 ClientRegistrar 共用同一 key —— 注册器那条（带客户端 IP）先
            # 放行，这条就被抑制，整个挂载点每 60s 只留一行。
            reason = decision.reason or ''
            if reason in ('mount_offline', 'mount_not_found'):
                log_reject_sampled(
                    (reason, decision.mount),
                    f"订阅被拒 {sess.addr}: mount={decision.mount} "
                    f"reason={reason}")
            else:
                log_info(f"订阅被拒 {sess.addr}: mount={decision.mount} "
                         f"reason={reason}")
            self._queue_out(sess, decision.response, close_after=True)
            return

        sess.role = 'client'
        sess.state = 'client_stream'
        sess.connection_id = decision.connection_id
        sess.client_info = decision.client_info
        sess.ext_acquired = decision.ext_acquired
        sess.ext_holder = decision.ext_holder
        sess.is_external = decision.is_external
        sess.last_activity = time.monotonic()

        # 外部挂载点 + 开了 GGA 转发：读侧按行喂给 relay（F4：半行不得丢）
        if decision.is_external and config.EXTERNAL_GGA_FORWARD:
            sess.gga_enabled = True
            if trailing:
                # 握手同包到达的 GGA 不能丢
                self._feed_gga(sess, trailing)

        if decision.connection_id:
            self._by_conn_id[decision.connection_id] = sess

        client_info = decision.client_info
        if client_info is not None:
            # 反向指针：扇出时用 `client_info['_sess']` O(1) 找到会话，
            # 不必每次按 connection_id 查表、更不必遍历 12k 个会话。
            client_info['_sess'] = sess

            # 200 响应由注册器塞在 `pending`（add_client 的 initial_data），
            # 它是本连接写队列的**第一个**元素，保证一定先于 RTCM 写出。
            head = client_info.get('pending')
            if head:
                self._append_ref(sess, bytes(head))
                client_info['pending'] = bytearray()

        # 先把 200 推出去：订阅端首字节必须是 ICY/HTTP 200（G1 字符串契约）
        self._flush_out(sess)

        log_client_event(
            ('client_connect', sess.mount),
            f"客户端已连接: 用户 {sess.username} 挂载点 {sess.mount} "
            f"来自 {sess.addr[0]}")

    def _read_client(self, sess: Session):
        """下载侧读事件：本地挂载点只用来发现 FIN；外部挂载点喂 GGA。"""
        budget = _MAX_READ_PER_EVENT
        while budget > 0:
            data = self._recv(sess, min(budget, 4096))
            if data is None:
                return
            if not data:
                self._release_session(sess, reason='client_closed')
                return
            budget -= len(data)
            sess.bytes_in += len(data)
            sess.last_activity = time.monotonic()
            if sess.gga_enabled:
                self._feed_gga(sess, data)

    def _feed_gga(self, sess: Session, data: bytes):
        """按 `\\r\\n` 行边界喂 GGA。

        F4 强约束：半行必须留在 `gga_buf` 里等下一次读，不能直接丢——
        否则客户端把 GGA 分两包发时，relay 会收到半行并解析失败。
        超长（`EXTERNAL_GGA_MAX_LINE`）或长时间不成行则整行丢弃。
        """
        max_line = int(getattr(config, 'EXTERNAL_GGA_MAX_LINE', 1024) or 1024)
        buf = sess.gga_buf
        buf += data

        while True:
            idx = buf.find(b'\r\n')
            if idx < 0:
                break
            line = bytes(buf[:idx])
            del buf[:idx + 2]
            if line:
                try:
                    from . import external_caster
                    external_caster.get_manager().feed_gga(
                        sess.mount, sess.ext_holder, line + b'\r\n')
                except Exception as exc:
                    log_debug(f"GGA 上行失败 {sess.mount}: {exc}")

        # 无换行且超长：整段丢弃，防止恶意客户端把缓冲撑大
        if len(buf) > max_line:
            log_debug(f"GGA 行超长({len(buf)}B)，丢弃 {sess.mount}")
            buf.clear()

    # ==================== sourcetable / RTSP（W2.5） ====================

    def _send_sourcetable(self, sess: Session):
        try:
            content = ntrip_registrar.build_sourcetable_content()
            resp = ntrip_response.sourcetable(sess.ntrip_version, content)
        except Exception as exc:
            log_error(f"生成挂载点列表失败: {exc}", exc_info=True)
            resp = ntrip_response.error_response(
                sess.ntrip_version, 500, "Internal Server Error",
                protocol_type=sess.protocol_type)
        self._queue_out(sess, resp, close_after=True)

    def _handle_rtsp(self, sess: Session, result, trailing: bytes):
        from urllib.parse import urlparse

        method = (result.method or '').upper()
        path = result.path or ''
        headers = result.headers
        session_id = id(sess)

        if path.startswith('rtsp://'):
            mount = urlparse(path).path.lstrip('/')
        else:
            mount = path.lstrip('/')

        if not mount:
            self._queue_out(
                sess,
                ntrip_response.error_response(sess.ntrip_version, 400,
                                              "Missing mount point",
                                              protocol_type='rtsp',
                                              session_id=session_id),
                close_after=True)
            return

        sess.mount = mount

        auth = ntrip_auth.verify_user(
            self.db_manager, 'rtsp', mount,
            headers.get('authorization', ''),
            request_type='upload',
            ntrip1_password=result.password or '',
            client_address=sess.addr)
        if not auth.ok:
            # RTSP 认证失败只回 401，不进入流式状态
            resp = ntrip_response.http_response(
                "RTSP/1.0 401 Unauthorized",
                content_type="text/plain", content=auth.message,
                additional_headers=[
                    'WWW-Authenticate: Basic realm="NTRIP"',
                    f"CSeq: {headers.get('cseq', '1')}"],
                protocol_type='rtsp', ntrip_version='2.0',
                session_id=session_id)
            self._queue_out(sess, resp, close_after=True)
            return

        if method == 'DESCRIBE':
            body = ntrip_response.sdp_description(mount)
            resp = ntrip_response.http_response(
                'RTSP/1.0 200 OK', content_type='application/sdp', content=body,
                additional_headers=[f"CSeq: {headers.get('cseq', '1')}"],
                protocol_type='rtsp', ntrip_version='2.0', session_id=session_id)
            self._queue_out(sess, resp, close_after=True)
            return

        if method == 'SETUP':
            cseq = headers.get('cseq', '1')
            transport = headers.get('transport', 'RTP/AVP;unicast')
            client_port = '8000-8001'
            if 'client_port=' in transport:
                try:
                    client_port = transport.split('client_port=')[1].split(';')[0]
                except Exception:
                    pass
            resp = ntrip_response.http_response(
                'RTSP/1.0 200 OK',
                additional_headers=[
                    f"CSeq: {cseq}",
                    f'Transport: RTP/AVP;unicast;client_port={client_port};'
                    f'server_port=8002-8003',
                    f'Session: {mount}-{int(time.time())}',
                    'Cache-Control: no-cache'],
                protocol_type='rtsp', ntrip_version='2.0', session_id=session_id)
            self._queue_out(sess, resp, close_after=True)
            return

        if method in ('PAUSE', 'TEARDOWN'):
            resp = ntrip_response.http_response(
                'RTSP/1.0 200 OK',
                additional_headers=[f"CSeq: {headers.get('cseq', '1')}",
                                    f"Session: {headers.get('session', '')}"],
                protocol_type='rtsp', ntrip_version='2.0', session_id=session_id)
            self._queue_out(sess, resp, close_after=True)
            return

        if method == 'PLAY':
            resp = ntrip_response.http_response(
                'RTSP/1.0 200 OK',
                additional_headers=[
                    f"CSeq: {headers.get('cseq', '1')}",
                    f"Session: {headers.get('session', '')}",
                    'Range: npt=0.000-',
                    f'RTP-Info: url=rtsp://'
                    f'{config.HOST if config.HOST != "0.0.0.0" else "localhost"}:'
                    f'{config.NTRIP_PORT}/{mount};seq=1;rtptime=0'],
                protocol_type='rtsp', ntrip_version='2.0', session_id=session_id)
            # PLAY = 先回 200，再按普通订阅处理（与旧实现一致）
            self._queue_out(sess, resp)
            self._flush_out(sess)
            if not sess.closing:
                # 旧实现是 handle_download('/'+mount, headers)：路径必须换成挂载点
                result.path = '/' + mount
                self._start_client(sess, result, trailing)
            return

        if method == 'RECORD':
            resp = ntrip_response.http_response(
                'RTSP/1.0 200 OK',
                additional_headers=[f"CSeq: {headers.get('cseq', '1')}",
                                    f"Session: {headers.get('session', '')}"],
                protocol_type='rtsp', ntrip_version='2.0', session_id=session_id)
            self._queue_out(sess, resp)
            self._flush_out(sess)
            if not sess.closing:
                result.path = '/' + mount
                self._start_source(sess, result, trailing)
            return

        self._queue_out(
            sess,
            ntrip_response.error_response(
                sess.ntrip_version, 501, f"RTSP method not implemented: {method}",
                protocol_type='rtsp', session_id=session_id),
            close_after=True)

    # ==================== 写侧（W3.1 / W3.5） ====================

    def _queue_out(self, sess: Session, data: bytes, close_after: bool = False):
        """把 reactor 自己产生的响应排进写队列并尽力立刻写出。

        与扇出共用同一个 `out_queue`：**全进程只有这一个写者（reactor）**，
        所以 200/401/404 与 RTCM 数据永远不会在两个线程里交错串包。
        """
        if sess.closing:
            return
        if data:
            self._append_ref(sess, data)
        if close_after:
            sess.close_after_flush = True
        self._flush_out(sess)

    def _append_ref(self, sess: Session, data: bytes):
        """追加一个 bytes 引用（零拷贝，S2）。"""
        if not data:
            return
        sess.out_queue.append(data)
        sess.wbuf_bytes += len(data)

    def _append_refs(self, sess: Session, refs):
        """把一批 `(timestamp, bytes)` 引用追加进写队列。

        不做 `pending += data` 拼接：12k 客户端 × 1.4KB/帧 × 1Hz 下，
        旧实现每秒复制 16.8MB；这里复制 0 字节，只增加引用计数。
        """
        q = sess.out_queue
        total = 0
        for _ts, data in refs:
            if data:
                q.append(data)
                total += len(data)
        if not total:
            return
        sess.wbuf_bytes += total
        self._enforce_backpressure(sess)

    def _flush_out(self, sess: Session, origin: str = '', force: bool = False):
        """尽可能把写队列写进内核；写不完就挂 EPOLLOUT 等下次机会。

        LT（水平触发）语义下的两条铁律，漏任何一条都会出事：
          1. 队列写空 → **必须**取消写监听，否则 EPOLLOUT 永久就绪 → CPU 100%；
          2. 队列非空 → **必须**保持写监听，否则尾部滞留（F6，P0）。

        `origin` 只用于诊断计数（'fanout' / 'write' / 'retry'），不影响行为。
        `force=True` 无视退避窗口强制尝试一次——停机排空与"确实有新数据、
        值得立刻再试"的场景需要它；其余调用点一律走退避。

        **写退避（W8，§9.5 实测驱动）**：
        `.20` 上 4,000 连接实测，稳态 61s 内 `_flush_out` 被调 105 万次
        （4.33/连接/秒），其中 **92.6% 首字节就 EAGAIN**——一个字节都没
        写出去。来源拆分显示 **76.8% 由 EPOLLOUT 触发**、23.2% 由扇出触发。

        机理：LT 语义下 EPOLLOUT 只要可写就**一直**就绪，但内核 send buffer
        在两次之间的回填速度远慢于 1 Hz 帧率，于是"就绪→写→EAGAIN→保持
        就绪"形成一个每秒数千次的高频自旋。注意 `_set_events` 的
        `events == registered_events` 早退把 `epoll_ctl` 省掉了（实测只
        66/s），所以浪费的实体是**空 send 系统调用**本身，不是 modify。

        修法：首字节 EAGAIN 后按指数退避到 `write_retry_at` 之前不再重试，
        由 `_pump_write_retries` 在到期后统一唤醒。退避上限 500ms 远小于
        一个 RTCM 帧周期（1 Hz），慢客户端不会因此被判定为"不写"。
        """
        if sess.closing:
            return

        q = sess.out_queue
        if not q:
            # 队列空着被调进来（`_queue_out` 传空 data、扇出没抽到新帧、
            # EPOLLOUT 迟到一拍）——纯浪费，但必须计数才知道占多少
            if self._stats_write_path:
                sess.empty_flushes += 1
            return

        # 退避窗口内不再尝试。写监听此时已被摘掉（`_arm_write_backoff`），
        # 所以 EPOLLOUT 不会再来；这里拦住的是扇出与新数据到达时的主动
        # 推进——新帧已经在队列里，等 `_pump_write_retries` 到期统一发。
        if self._write_backoff_enabled and not force and sess.write_retry_at:
            now = time.monotonic()
            if now < sess.write_retry_at:
                if self._stats_write_path:
                    sess.write_backoff_blocked += 1
                return
            sess.write_retry_at = 0.0

        if self._stats_write_path:
            sess.flush_calls += 1
            if origin == 'fanout':
                sess.flush_from_fanout += 1
            elif origin == 'write':
                sess.flush_from_write_event += 1
            elif origin == 'retry':
                sess.flush_from_retry += 1

        sock = sess.sock
        first = True
        while q:
            chunk = q[0]
            try:
                if sess.out_off:
                    sent = sock.send(memoryview(chunk)[sess.out_off:])
                else:
                    # 常见路径（一帧一次 flush 就写空）：别建 memoryview。
                    # 12,000 × 1.4KB 时这里每秒执行 12,000 次，
                    # 每次省一个对象分配 + 切片，实测能省下几个百分点 CPU。
                    sent = sock.send(chunk)
            except (BlockingIOError, InterruptedError):
                # 首字节就 EAGAIN = 这一轮什么都没干，只是一个空 send 系统调用
                if first:
                    if self._stats_write_path:
                        sess.first_send_blocked += 1
                    self._arm_write_backoff(sess)
                break
            except OSError as exc:
                log_debug(f"写出 {sess.addr} 失败: {exc}")
                self._release_session(sess, reason='write_error')
                return
            first = False
            if sent <= 0:
                break
            sess.out_off += sent
            sess.bytes_out += sent
            sess.wbuf_bytes -= sent
            if sess.out_off >= len(chunk):
                q.popleft()
                sess.out_off = 0

        if q:
            # 尾部可能还有一大截：更新慢客户端秒表（S1，真正的踢人判定在定时器里）
            self._check_slow_client(sess)
            if sess.closing:
                return
            # 正在退避 → 写监听已由 `_arm_write_backoff` 摘掉，这里绝不能再
            # 挂回去：挂回去 LT 就会持续报就绪，select 被无限打断（见
            # `.20` 对照实测，事件数翻倍）。到期由 `_pump_write_retries` 唤醒。
            if not sess.write_retry_at:
                self._set_events(sess, want_write=True)
            return

        # ---- 队列已写空 ----
        sess.wbuf_bytes = 0
        sess.out_off = 0
        sess.slow_since = None
        # 写通了就清零退避：下次卡住应该从最小档重新开始，
        # 不能让一次抖动留下 500ms 的持久惩罚。同时移出退避集合——
        # 这一处和 `_pump_write_retries` 里的 discard 都必须有：前者管
        # "被别的路径写通了"，后者管"到期重试后写通了"。
        sess.write_backoff = 0.0
        sess.write_retry_at = 0.0
        self._backoff_sessions.discard(sess)

        if sess.close_after_flush:
            self._release_session(sess, reason='response_done')
            return

        # 必须取消写监听：否则 selector 每次都报"可写"，空转 100% CPU
        self._set_events(sess, want_write=False)

    def _arm_write_backoff(self, sess: Session):
        """首字节 EAGAIN 后设定下次允许重试的时刻（指数退避）。

        为什么最小档是 20ms 而不是 0：EPOLLOUT 已经就绪过一次了，立刻
        重试就是上面实测到的自旋。为什么上限 500ms 而不是更长：RTCM 帧
        1 Hz，慢客户端在 500ms 内至少还有两次机会，不足以累积到
        `CLIENT_PENDING_MAX_BYTES` 而被误判为慢客户端。

        **退避期间必须摘掉写监听**（`.20` 对照实测的教训）：
        第一版只在 `_flush_out` 入口用 `write_retry_at` 挡时间戳、但没摘
        EPOLLOUT。结果 `_loop` 为了"退避到期要准时醒来"把 select 超时压到
        0，select(0) 变成非阻塞轮询——每轮把 4,000 个写缓冲满的会话的
        EPOLLOUT 全扫一遍，事件数从 72.5 万/61s 涨到 **165 万/61s**，
        退避反而比不退避更糟。

        正确做法是让 LT 语义失效：摘掉监听后内核不再报这个 fd 的可写，
        会话安静地躺在 `_backoff_sessions` 里，主循环的 select 可以正常
        睡到最近到期时刻。
        """
        if not self._write_backoff_enabled:
            return
        base = self._write_backoff_base
        cap = self._write_backoff_cap
        cur = sess.write_backoff
        cur = base if cur < base else min(cur * 2.0, cap)
        sess.write_backoff = cur
        sess.write_retry_at = time.monotonic() + cur
        self._backoff_sessions.add(sess)
        # 摘掉写监听：这是省掉空 send 的关键，不能只靠时间戳挡
        self._set_events(sess, want_write=False)

    def _pump_write_retries(self):
        """把退避到期的会话重新拉起来写（主循环每轮调一次）。

        退避期间写监听已被摘掉（见 `_arm_write_backoff`），所以内核不会再
        报 EPOLLOUT，**必须**由主循环在到期时主动唤醒，否则队列会一直躺着
        等到下一帧扇出——那就把退避变成了纯粹的延迟。这里只在有会话处于
        退避时才有开销，正常路径是 O(1)。

        到期后先 `force=True` 打一次：此刻内核空间大概已经回填，一次成功
        的写就能清掉退避；如果还是 EAGAIN，`_arm_write_backoff` 会把它
        重新排进集合并再次摘掉监听。
        """
        if not self._backoff_sessions:
            return
        now = time.monotonic()
        due = [s for s in self._backoff_sessions if s.write_retry_at <= now]
        for sess in due:
            self._backoff_sessions.discard(sess)
            sess.write_retry_at = 0.0
            if sess.closing or not sess.out_queue:
                continue
            # 先 force 打一次：内核空间大概已回填，成功就直接写空（写空路径
            # 会摘掉监听，天然正确）；若还是 EAGAIN，`_arm_write_backoff`
            # 会重新排进集合并再次摘掉监听，无需在此处理监听状态。
            self._flush_out(sess, 'retry', force=True)

    def _enforce_backpressure(self, sess: Session):
        """积压超上限时按引用出队，保留最新窗口（对齐 `_flush_client` 语义）。

        旧实现是 `del pending[:dropped]` 并按字节切；这里按 **chunk 引用**
        出队，保留字节数 ≥ `keep`。这是 G1 允许的唯一偏差来源：切点可能
        落在 chunk 边界而非字节边界，偏差上限一个 chunk（记录在案）。
        """
        limit = int(getattr(config, 'CLIENT_PENDING_MAX_BYTES', 262144) or 262144)
        if sess.wbuf_bytes <= limit:
            return

        keep = max(64 * 1024, limit // 2)
        q = sess.out_queue
        dropped = 0
        while q and sess.wbuf_bytes > keep:
            chunk = q[0]
            first_len = len(chunk) - sess.out_off
            if sess.wbuf_bytes - first_len < keep:
                break          # 再丢就低于保留窗口了
            q.popleft()
            sess.out_off = 0
            sess.wbuf_bytes -= first_len
            dropped += first_len

        if not dropped:
            return

        forwarder.get_forwarder().stats['dropped_bytes'] = \
            forwarder.get_forwarder().stats.get('dropped_bytes', 0) + dropped
        if sess.client_info is not None:
            sess.client_info['dropped_bytes'] = \
                sess.client_info.get('dropped_bytes', 0) + dropped
        log_debug(f"客户端 {sess.addr} 积压超限，丢弃最老 {dropped} 字节", 'ntrip')

        self._align_to_frame(sess)

    def _align_to_frame(self, sess: Session):
        """丢弃点对齐 RTCM 帧首（S3）。

        只在**丢弃路径**调用一次 `find`：正常转发路径绝不能做帧解析，
        那会给 hot path 加 O(N) 成本（与 §2.1.2 的核心瓶颈判断冲突）。
        """
        q = sess.out_queue
        if not q:
            return
        head = q[0]
        start = sess.out_off
        if head[start:start + 1] == b'\xd3':
            return
        idx = head.find(b'\xd3', start)
        if idx <= start:
            return                      # 找不到 0xD3：退回字节级丢弃
        skipped = idx - start
        sess.out_off = idx
        sess.wbuf_bytes -= skipped
        fwd = forwarder.get_forwarder()
        fwd.stats['dropped_bytes'] = fwd.stats.get('dropped_bytes', 0) + skipped
        if sess.client_info is not None:
            sess.client_info['dropped_bytes'] = \
                sess.client_info.get('dropped_bytes', 0) + skipped

    def _check_slow_client(self, sess: Session):
        """维护积压秒表（S1）：超水位记起点，回落到水位以下清零。

        **这里不做踢人判定**——一个被内核发送缓冲顶死的客户端根本不会有
        EPOLLOUT 事件，也就永远等不到下一次 `flush`。判定必须交给
        `_scan_timers`（见 `_enforce_slow_clients`），否则"只连不读"的
        客户端会一直挂着，把 1MB 写缓冲永久占住。
        """
        high = int(getattr(config, 'IO_WRITE_HIGH_WATER', 1048576) or 1048576)
        if sess.wbuf_bytes <= high:
            sess.slow_since = None
            return
        if sess.slow_since is None:
            sess.slow_since = time.monotonic()
            log_debug(f"客户端 {sess.addr} 积压 {sess.wbuf_bytes}B 超过水位，开始计时",
                      'ntrip')

    def _enforce_slow_clients(self, now: float):
        """超水位且超宽限期 → 主动断连（S1）。

        阈值 1MB / 30s，**不照搬 millipede 的 16KB**：RTK 接收机被踢会失锁
        重初始化，宁可多占一点内存也要给它追赶的时间。
        thread 模式行为不变（仍然只丢不踢）。
        """
        high = int(getattr(config, 'IO_WRITE_HIGH_WATER', 1048576) or 1048576)
        grace = float(getattr(config, 'IO_SLOW_CLIENT_GRACE', 30) or 30)

        expired = []
        for sess in self._sessions.values():
            if sess.closing:
                continue
            if sess.wbuf_bytes <= high:
                sess.slow_since = None
                continue
            if sess.slow_since is None:
                sess.slow_since = now
                continue
            if now - sess.slow_since >= grace:
                expired.append(sess)

        for sess in expired:
            # 踢之前先记账，否则这部分已发送字节永远进不了用户流量统计
            self._report_bytes(sess)
            self.slow_clients_kicked += 1
            log_warning(f"客户端 {sess.addr} 积压 {sess.wbuf_bytes}B 超过 "
                        f"{grace:.0f}s 未消化，主动断开(mount={sess.mount})")
            self._release_session(sess, reason='slow_client')

    def _report_bytes(self, sess: Session, force: bool = False):
        """把未上报的发送字节增量写进连接记账。

        为什么是"增量 + 批量"而不是每包落库：旧实现每次 flush 成功都调一次
        `update_user_activity`，12k 连接 × 高频下等于持续抢 `user_lock`。
        这里按 `IO_STATS_INTERVAL` 汇总一次，断开/被踢时强制刷尾。

        W5.4 已给 `connection.update_user_activity` 加了
        `connection_id -> record` 索引，单次是 O(1)（原来 upload_only 下
        是所有客户端共用占位用户名导致的 O(n²)），所以 1Hz 上报是安全的。
        """
        ci = sess.client_info
        if ci is None or not sess.connection_id:
            return
        delta = sess.bytes_out - sess.bytes_reported
        if delta <= 0:
            return
        sess.bytes_reported = sess.bytes_out
        ci['bytes_sent'] = ci.get('bytes_sent', 0) + delta
        try:
            connection.update_user_activity(
                ci['user'], sess.connection_id, delta)
        except Exception as exc:
            log_debug(f"更新用户活动失败 {sess.addr}: {exc}", 'ntrip')

    def _report_all_bytes(self, now: float):
        """周期性把各连接的发送字节增量刷进记账（默认 1s 一次）。"""
        interval = float(getattr(config, 'IO_STATS_INTERVAL', 1) or 1)
        if now < self._next_stats_flush:
            return
        self._next_stats_flush = now + interval
        for sess in self._sessions.values():
            if not sess.closing and sess.role == 'client':
                self._report_bytes(sess)

    def _set_events(self, sess: Session, want_write: bool):
        if self.selector is None or sess.closing:
            return
        events = selectors.EVENT_READ
        if want_write:
            events |= selectors.EVENT_WRITE
        if events == sess.registered_events:
            return
        try:
            self.selector.modify(sess.sock, events, ('session', sess))
            sess.registered_events = events
            if self._stats_write_path:
                self.selector_modifies_total += 1
        except (KeyError, ValueError, OSError):
            # fd 已经不在 selector 里（被关闭）——交给回收路径处理
            pass

    # ==================== 事件驱动扇出（W3.3） ====================

    def _session_of(self, client_info) -> Optional[Session]:
        """client_info → Session（扇出时每条客户端都要走，必须 O(1)）。"""
        sess = client_info.get('_sess')
        if sess is not None:
            return sess
        conn_id = client_info.get('connection_id')
        if conn_id:
            return self._by_conn_id.get(conn_id)
        return None

    def _fanout(self, mount: str):
        """把该挂载点的新增数据扇出到所有订阅会话。

        在 reactor 线程里同步执行：**没有队列、没有唤醒、没有第二个写者**。
        这是"尾部滞留"的根治手段——源站读完一批数据就立刻推给下游，
        不再等 10ms 广播轮询。
        """
        if not mount:
            return
        drain = getattr(forwarder.get_forwarder(), 'drain_mount', None)
        if drain is None:
            return
        try:
            plan = drain(mount)
        except Exception as exc:
            log_error(f"扇出 {mount} 失败: {exc}", exc_info=True)
            return

        for client_info, refs in plan:
            sess = self._session_of(client_info)
            if sess is None or sess.closing:
                continue
            self._append_refs(sess, refs)
            if not sess.closing:
                self._flush_out(sess, 'fanout')

    def _has_clients(self) -> bool:
        """是否存在订阅者（决定下一轮 select 的超时上限）。

        测试里常把全局 forwarder 换成最小桩，所以这里对缺方法要容错，
        不能让一个测试替身把主循环打挂。
        """
        probe = getattr(forwarder.get_forwarder(), 'has_clients', None)
        if probe is None:
            return False
        try:
            return bool(probe())
        except Exception:
            return False

    def _sweep_fanout(self):
        """100ms 兜底扇出：只扫有客户端的挂载点。

        事件驱动路径已经覆盖了"源站在本 reactor 里读到的数据"，这里兜两类：
          1. 外部 relay 线程 `forwarder.upload_data()` 进来的数据（W4.3 之前）；
          2. 任何漏掉 `_fanout` 调用的新路径（防止永久滞留）。
        没有新数据时 `drain_mount` 只是一次加锁 + 早返回，成本可忽略。
        """
        if not self._has_clients():
            return
        lister = getattr(forwarder.get_forwarder(), 'mounts_with_clients', None)
        if lister is None:
            return
        try:
            mounts = lister()
        except Exception as exc:
            log_debug(f"枚举挂载点失败: {exc}", 'ntrip')
            return
        for mount in mounts:
            self._fanout(mount)

    # ==================== 会话回收 ====================

    def _take_over_source(self, mount: str, client_ip: str) -> bool:
        """同 IP 源站重连：真正回收旧源站会话（P0-2 的核心）。

        由 `SourceRegistrar` 在**认证通过之后、登记新记录之前**同步调用
        （来自认证 worker 线程）。这里必须回到 reactor 才能真正 close——
        fd 唯一所有权是铁律，worker 碰 socket 会留下悬空 fd 号。

        返回 True 表示"旧会话已处理干净"，调用方应改用
        `replace_existing=True` 登记新记录（保留订阅与缓冲区）。
        """
        if threading.current_thread() is self._thread:
            return self._do_take_over_source(mount, client_ip)

        done = threading.Event()
        result = [False]

        def _cmd():
            try:
                result[0] = self._do_take_over_source(mount, client_ip)
            except Exception as exc:
                log_error(f"接管源站 {mount} 失败: {exc}", exc_info=True)
            finally:
                done.set()

        self.submit(_cmd)
        # 源站方只等 10s 就会放弃重连，这里绝不能被一次抖动拖死；
        # 超时后调用方退回"按名清理"，行为与改造前一致。
        if not done.wait(timeout=5.0):
            log_warning(f"接管源站 {mount} 超时（reactor 未响应），退回按名清理")
            return False
        return result[0]

    def _do_take_over_source(self, mount: str, client_ip: str) -> bool:
        sess = self._source_by_mount.get(mount)
        if sess is None or sess.closing:
            # 没有活着的旧会话（可能刚断、或记录来自 Web/外部）：
            # 记录会被 replace_existing 直接换掉，订阅者无需被踢
            return True
        if client_ip and sess.addr and sess.addr[0] != client_ip:
            # 不同 IP 的占用者应该已在注册器里被 409 挡掉，这里再兜一层
            log_warning(f"接管源站 {mount} 被拒：在线源站来自 {sess.addr[0]}，"
                        f"新连接来自 {client_ip}")
            return False

        log_warning(f"同 IP 重连：回收挂载点 {mount} 的旧源站会话 {sess.addr}，"
                    f"保留缓冲区与下游订阅")
        # handover：不排 1.5s 延迟清理、不摘在线记录、不踢订阅——
        # 新源站接下来往同一个缓冲区写，流对下游是连续的
        self._release_session(sess, reason='replaced_by_new_source', handover=True)
        return True

    def _rollback_decision(self, decision, role: str, mount: str = '', sock=None):
        """撤销一次"已经生效但会话已经死了"的注册（W4.1 补偿）。

        异步认证把这件小事先推后了：worker 算出 Decision 时，会话可能
        早就被对端关掉、被踢、或者撞上握手超时。此时注册产生的副作用
        （占位、在线记录、外部 relay 号）必须原样退回，否则名额会被
        幽灵连接永久吃掉——这正是压测里"连接数上不去"的成因之一。
        """
        if decision is None:
            decision = None

        # 源站：把在线记录摘掉（缓冲区不在这里删，交给 1.5s 延迟清理）
        if role == 'source':
            target = (decision.mount if decision is not None and decision.mount
                      else mount)
            if target:
                try:
                    # owner=sock：同 IP 重连时新源站可能已经接管，
                    # 按身份校验保证迟到的回滚不会删掉新记录
                    if connection.get_connection_manager().remove_mount_connection(
                            target, '握手未完成回滚', owner=sock):
                        log_warning(f"补偿回滚：撤销未完成握手的源站 {target}")
                except Exception as exc:
                    log_warning(f"回滚源站 {target} 失败: {exc}")
            return

        if decision is None:
            return

        # 客户端：先退 relay，再摘 forwarder（内部会退连接记账）
        if decision.ext_acquired and decision.ext_holder:
            try:
                from . import external_caster
                external_caster.get_manager().release(decision.mount,
                                                      decision.ext_holder)
            except Exception as exc:
                log_warning(f"回滚外部 relay 失败: {exc}")

        if decision.client_info:
            try:
                decision.client_info.pop('_sess', None)
                forwarder.remove_client(decision.client_info)
                log_warning(f"补偿回滚：撤销已断开会话的订阅 "
                            f"{decision.username}@{decision.mount}")
            except Exception as exc:
                log_warning(f"回滚订阅失败: {exc}")
        elif decision.connection_id:
            try:
                self._cluster.release(decision.username,
                                      decision.connection_id)
            except Exception as exc:
                log_warning(f"回滚连接占位失败: {exc}")

    def _release_session(self, sess: Session, reason: str = 'closed',
                         handover: bool = False):
        """注销并回收一条会话（幂等）。

        `handover=True`：同 IP 重连时被新源站接管的旧会话。此时**不能**做
        源站下线清理——缓冲区要留给新源站继续写，在线记录要被新源站替换，
        订阅者更不能踢（它们订阅的还是同一条流）。
        """
        if sess.closing:
            return
        sess.closing = True

        # 写路径诊断（§9.5）：把本会话的计数结转到全局，再清零。
        # 会话活着时由 `get_performance_stats` 实时遍历累加；这里结转是为了
        # 让"压测中途断开的连接"也计入，否则统计会随断开而丢失。
        if self._stats_write_path:
            self.flush_calls_total += sess.flush_calls
            self.write_events_total += sess.write_events
            self.first_send_blocked_total += sess.first_send_blocked
            self.empty_flushes_total += sess.empty_flushes
            self.flush_fanout_total += sess.flush_from_fanout
            self.flush_wrev_total += sess.flush_from_write_event
            self.flush_retry_total += sess.flush_from_retry
            self.write_backoff_blocked_total += sess.write_backoff_blocked
            sess.flush_calls = 0
            sess.write_events = 0
            sess.first_send_blocked = 0
            sess.empty_flushes = 0
            sess.flush_from_fanout = 0
            sess.flush_from_write_event = 0
            sess.flush_from_retry = 0
            sess.write_backoff_blocked = 0

        # 已死的会话不能留在退避集合里——它再也不会被唤醒，
        # 留着只会让主循环每轮都去算它的 `write_retry_at`。
        self._backoff_sessions.discard(sess)

        fd = sess.fd
        if self._sessions.get(fd) is sess:
            del self._sessions[fd]
            self.active_connections -= 1

        if sess.connection_id:
            if self._by_conn_id.get(sess.connection_id) is sess:
                del self._by_conn_id[sess.connection_id]

        # 源站索引按对象身份摘：同 IP 重连时索引可能已指向新会话
        if sess.mount and self._source_by_mount.get(sess.mount) is sess:
            del self._source_by_mount[sess.mount]

        # 先摘 selector：之后的清理路径可能间接 close 这个 fd（例如
        # connection.remove_mount_connection），一旦 selector 里还留着旧登记，
        # fd 号被新连接复用时就会撞 key
        if self.selector is not None:
            try:
                self.selector.unregister(sess.sock)
            except (KeyError, ValueError, AttributeError):
                pass

        # ---- 客户端：先释放 relay，再摘 forwarder，最后 close ----
        if sess.role == 'client':
            self._report_bytes(sess)
            # 释放写队列里堆着的 RTCM 引用（可能单个客户端就压着 1MB）
            sess.out_queue.clear()
            sess.wbuf_bytes = 0
            sess.out_off = 0

            if sess.ext_acquired and sess.ext_holder:
                try:
                    from . import external_caster
                    external_caster.get_manager().release(sess.mount, sess.ext_holder)
                except Exception as exc:
                    log_warning(f"释放外部 relay 失败: {exc}")
                sess.ext_acquired = False
            if sess.client_info:
                sess.client_info.pop('_sess', None)
                try:
                    forwarder.remove_client(sess.client_info)
                except Exception as exc:
                    log_warning(f"移除客户端失败: {exc}")
                sess.client_info = None

        # ---- 源站：立即摘在线记录，缓冲区走 1.5s 延迟清理 ----
        elif sess.role == 'source' and sess.mount_connection_established:
            if handover:
                # 新源站马上接手同一条流：缓冲区、在线记录、订阅全部保留。
                # 旧实现在这里按名字 remove，会把刚上线的新记录和 600+ 个
                # 订阅一起摘掉（现场：管理页显示离线、订阅端全变 404）。
                log_info(f"挂载点 {sess.mount} 旧源站会话已交出（{reason}），"
                         f"缓冲区与下游订阅保留")
            else:
                try:
                    dead_buffer = forwarder.get_forwarder().mount_buffers.get(sess.mount)
                except Exception:
                    dead_buffer = None
                if dead_buffer is not None:
                    self._dead_buffers.append(
                        (time.monotonic() + 1.5, sess.mount, dead_buffer))
                try:
                    # owner=sess.sock：迟到的清理绝不能删掉新源站的记录
                    connection.get_connection_manager().remove_mount_connection(
                        sess.mount, reason, owner=sess.sock)
                except Exception as exc:
                    log_warning(f"移除挂载点连接失败: {exc}")
                log_warning(f"挂载点 {sess.mount} 连接断开({reason})，"
                            f"将在 1.5 秒后清理数据")

        self._close_socket(sess.sock)

    def _on_forwarder_close(self, client_info):
        """forwarder 想关某个客户端时调用（可能来自发送线程/广播线程）。

        fd 归 reactor 所有：这里只投递命令，由 reactor 线程真正 close。
        """
        if threading.current_thread() is self._thread:
            self._close_client_info(client_info)
        else:
            self.submit(lambda: self._close_client_info(client_info))

    def _close_client_info(self, client_info):
        if not client_info:
            return
        sess = None
        conn_id = client_info.get('connection_id')
        if conn_id:
            sess = self._by_conn_id.get(conn_id)
        if sess is None:
            # 兜底：按 socket 对象身份找（仅在 connection_id 缺失时发生）
            target = client_info.get('socket')
            for candidate in self._sessions.values():
                if candidate.sock is target:
                    sess = candidate
                    break
        if sess is not None:
            self._release_session(sess, reason='forwarder_close')

    @staticmethod
    def _close_socket(sock: socket.socket):
        try:
            sock.close()
        except OSError:
            pass

    # ==================== 定时器（W2.6） ====================

    def _scan_timers(self):
        now = time.monotonic()
        if now < self._next_housekeeping:
            return
        self._next_housekeeping = now + 1.0

        handshake_timeout = float(getattr(config, 'IO_HANDSHAKE_TIMEOUT', 10) or 10)
        source_idle = float(getattr(config, 'IO_SOURCE_IDLE_TIMEOUT', 600) or 600)
        client_idle = float(getattr(config, 'IO_CLIENT_IDLE_TIMEOUT', 600) or 600)

        expired = []
        for sess in self._sessions.values():
            if sess.closing:
                continue
            idle = now - sess.last_activity
            if sess.state == 'handshake':
                if now - sess.connected_at > handshake_timeout:
                    expired.append((sess, 'handshake_timeout'))
            elif sess.state == 'auth_pending':
                # 认证超时 = 握手超时的 2 倍：worker 排队本身也要时间，
                # 但不能无限等——池被打满时必须把会话收掉，否则名额泄漏
                if now - sess.connected_at > handshake_timeout * 2:
                    expired.append((sess, 'auth_timeout'))
            elif sess.role == 'source':
                if idle > source_idle:
                    expired.append((sess, 'source_idle'))
            elif sess.role == 'client':
                # 有源在线时数据本身就是心跳，不看 idle；否则才按 idle 判死。
                # 在线判定走 ClusterState：多进程下必须用"本地视图"（总线维护），
                # 读共享表会把 reactor 拖进进程间锁。单进程下等价于原来那次查询。
                if idle > client_idle and not self._cluster.mount_online(sess.mount):
                    expired.append((sess, 'client_idle'))

        for sess, reason in expired:
            if reason == 'handshake_timeout':
                self.handshake_timeouts += 1
                self._reject_handshake(sess, sess.ntrip_version, 408,
                                       "Request Timeout", sess.protocol_type)
            elif reason == 'auth_timeout':
                self.handshake_timeouts += 1
                log_warning(f"认证超时断开: {sess.addr} "
                            f"(pending={self.auth_pool.pending if self.auth_pool else 0})")
                self._reject_handshake(sess, sess.ntrip_version, 408,
                                       "Request Timeout", sess.protocol_type)
            elif reason == 'source_idle':
                self.idle_timeouts += 1
                log_info(f"源站 idle 超时断开: mount={sess.mount} {sess.addr}")
                self._release_session(sess, reason=reason)
            else:
                self.idle_timeouts += 1
                log_debug(f"客户端 idle 超时断开: {sess.addr} mount={sess.mount}")
                self._release_session(sess, reason=reason)

        self._process_dead_buffers(now)
        self._enforce_slow_clients(now)
        self._report_all_bytes(now)

    def _process_dead_buffers(self, now: float):
        if not self._dead_buffers:
            return
        remaining = []
        for deadline, mount, buf_obj in self._dead_buffers:
            if now < deadline:
                remaining.append((deadline, mount, buf_obj))
                continue
            try:
                current = forwarder.get_forwarder().mount_buffers.get(mount)
                # 对象身份校验：1.5s 内源站可能已重连，新缓冲区绝不能删
                if current is not None and current is buf_obj:
                    forwarder.remove_mount_buffer(mount)
                else:
                    log_debug(f"挂载点 {mount} 已被新连接接管，跳过缓冲区清理")
            except Exception as exc:
                log_warning(f"清理转发器缓冲区失败: {exc}")
        self._dead_buffers = remaining

    # ==================== 跨线程命令 ====================

    def submit(self, fn: Callable[[], None]):
        """从任意线程投递一个"只碰 reactor 状态"的回调。"""
        self._cmd_queue.put(fn)
        self._wake()

    def _dispatch_commands(self):
        for _ in range(256):
            try:
                fn = self._cmd_queue.get_nowait()
            except queue.Empty:
                return
            try:
                fn()
            except Exception as exc:
                log_error(f"reactor 命令执行失败: {exc}", exc_info=True)

    # ==================== ReactorControl（W2.7） ====================

    def kick_user(self, username: str, reason: str = 'web'):
        """踢掉某用户的全部连接（Web 管理界面用，任意线程可调）。"""
        self.submit(lambda: self._do_kick_user(username, reason))

    def _do_kick_user(self, username: str, reason: str):
        targets = [s for s in self._sessions.values()
                   if s.username and s.username == username]
        for sess in targets:
            self.kicked += 1
            self._release_session(sess, reason=f'kick_{reason}')
        if targets:
            log_info(f"已踢出用户 {username} 的 {len(targets)} 条连接({reason})")
        return len(targets)

    def kick_mount(self, mount: str, reason: str = 'web'):
        self.submit(lambda: self._do_kick_mount(mount, reason))

    def _do_kick_mount(self, mount: str, reason: str):
        targets = [s for s in self._sessions.values()
                   if s.role == 'client' and s.mount == mount]
        for sess in targets:
            self.kicked += 1
            self._release_session(sess, reason=f'kick_{reason}')
        if targets:
            log_info(f"已踢出挂载点 {mount} 的 {len(targets)} 条订阅({reason})")
        return len(targets)

    # ==================== 统计（与旧类同构） ====================

    def get_performance_stats(self) -> dict:
        pool = self.auth_pool
        stats = {
            'active_connections': self.active_connections,
            'total_connections': self.total_connections,
            'rejected_connections': self.rejected_connections,
            'accept_errors': self.accept_errors,
            'handshake_timeouts': self.handshake_timeouts,
            'idle_timeouts': self.idle_timeouts,
            'kicked': self.kicked,
            'slow_clients_kicked': self.slow_clients_kicked,
            'auth_workers': pool.workers if pool else 0,
            'auth_pending': pool.pending if pool else 0,
            'auth_rejected': pool.rejected if pool else 0,
            'queue_size': 0,
            'max_connections': config.MAX_CONNECTIONS,
            'max_workers': pool.workers if pool else 0,
            'connection_queue_size': pool.pending if pool else 0,
            'io_mode': 'epoll',
            'sessions': len(self._sessions),
            # 握手排队（W7.1）：源站是否被客户端风暴饿死，看
            # `auth_wait_source_max_ms` 与 `auth_wait_over_1s`
            'auth_wait_max_ms': round(self.auth_wait_max * 1000, 1),
            'auth_wait_source_max_ms': round(self.source_auth_wait_max * 1000, 1),
            'auth_wait_over_100ms': self.auth_wait_over_100ms,
            'auth_wait_over_1s': self.auth_wait_over_1s,
            'auth_wait_over_5s': self.auth_wait_over_5s,
        }
        if self._stats_write_path:
            stats.update(self._write_path_stats())
        if pool is not None:
            stats.update(pool.lane_stats())
        return stats

    def _write_path_stats(self) -> dict:
        """写路径诊断汇总（§9.5 假设验证）。

        `waste_ratio` 是核心指标：`first_send_blocked / flush_calls`，
        即"进入 flush 却一个字节都没写出去"的比例。这个比例乘以
        flush 速率就是纯浪费的 `epoll_ctl` + `send` 次数。
        """
        flush = self.flush_calls_total
        wrev = self.write_events_total
        blocked = self.first_send_blocked_total
        empty = self.empty_flushes_total
        fanout = self.flush_fanout_total
        wr_call = self.flush_wrev_total
        retry = self.flush_retry_total
        blocked_out = self.write_backoff_blocked_total
        bytes_out = 0
        source_in = 0
        active = 0
        # 活着但还没断开的会话也要算进来
        for sess in self._sessions.values():
            if sess.closing:
                continue
            active += 1
            flush += sess.flush_calls
            wrev += sess.write_events
            blocked += sess.first_send_blocked
            empty += sess.empty_flushes
            fanout += sess.flush_from_fanout
            wr_call += sess.flush_from_write_event
            retry += sess.flush_from_retry
            blocked_out += sess.write_backoff_blocked
            bytes_out += sess.bytes_out
            if sess.role == 'source':
                source_in += sess.bytes_in
        return {
            'flush_calls': flush,
            'write_events': wrev,
            'first_send_blocked': blocked,
            'empty_flushes': empty,
            'flush_from_fanout': fanout,
            'flush_from_write_event': wr_call,
            'flush_from_retry': retry,
            'write_backoff_blocked': blocked_out,
            'bytes_out': bytes_out,
            'selector_modifies': self.selector_modifies_total,
            'waste_ratio': round(blocked / flush, 4) if flush else 0.0,
            # 背压丢弃量：`_enforce_backpressure` + `_align_to_frame` 累计。
            # 与 `bytes_out` 一起看才能区分"没送到内核"（内核 buffer 满）
            # 和"在用户态就被丢了"（积压超 256KB 窗口）。
            'dropped_bytes': int(
                forwarder.get_forwarder().stats.get('dropped_bytes', 0) or 0),
            # 源站入站字节：客户端应收到的总量 = source_bytes_in × 订阅者数。
            # 拿它和 bytes_out + dropped 对账，就能判定"缺的帧到底去哪了"：
            # 两者都对不上 → 帧根本没进 out_queue（扇出侧没产出）。
            'source_bytes_in': source_in,
            'clients': active,
        }

    def dump_stats(self, path: str):
        """把写路径计数器写进 JSON 文件（任意线程可调）。

        为什么不走 Web：`.20` 的压测配置是 `[web] enabled = false`（排除 Flask
        与 psutil 的干扰），此时 `/api/system/stats` 根本不存在。为了让计数器
        在**压测中途**也能取到，这里给一条只依赖 reactor 自己的通道。

        `flush_seconds` 让"每秒多少次空转"可以被算出来，不必依赖外部采样节拍。
        """
        now = time.monotonic()
        prev = getattr(self, '_dump_prev', None)
        self._dump_prev = (now, {k: v for k, v in self._write_path_stats().items()})
        stats = self._write_path_stats()
        if prev is not None:
            dt = now - prev[0]
            stats['flush_seconds'] = round(dt, 3)
            stats['flush_per_sec'] = round(
                (stats['flush_calls'] - prev[1]['flush_calls']) / dt, 1) if dt > 0 else 0
            stats['blocked_per_sec'] = round(
                (stats['first_send_blocked'] - prev[1]['first_send_blocked']) / dt, 1) \
                if dt > 0 else 0
        stats['sessions'] = len(self._sessions)
        stats['pid'] = os.getpid()
        stats['at'] = time.strftime('%H:%M:%S')
        tmp = path + '.tmp'
        try:
            with open(tmp, 'w', encoding='utf-8') as fh:
                json.dump(stats, fh, ensure_ascii=False)
            os.replace(tmp, path)
        except OSError as exc:
            log_warning(f"写路径计数器落盘失败 {path}: {exc}")

    def _install_dump_signal(self):
        """`SIGUSR1` → 把写路径计数器 dump 到 `[io] stats_dump_path`。

        压测时 Web 是关着的（`[web] enabled = false`），没有 HTTP 入口可取数；
        而 `py-spy` 只能看调用栈、看不到计数器。信号是最轻的通道：
        handler 里只做 `submit`（往 SimpleQueue 塞一个回调 + 写一个字节的
        self-pipe），符合信号处理器的安全要求，计数本身在 reactor 线程里做。

        取数方式：`kill -USR1 <pid>` 然后读文件。

        ⚠️ **必须在主线程调用**：`signal.signal` 在非主线程抛 `ValueError`。
        `main.py` 是用 `Thread(target=self.ntrip_caster.start)` 拉起 reactor 的，
        所以 `start()` 里调不到——由 `main.py` 的启动序列在注册 SIGINT/SIGTERM
        旁边一并调用。`start()` 里那次调用是给"直接在主线程跑 reactor"
        （压测夹具、单测）准备的。
        """
        path = getattr(config, 'IO_STATS_DUMP_PATH', '') or ''
        if not path:
            return False
        try:
            def _on_signal(signum, _frame):
                # handler 里只投命令：计数与写文件都在 reactor 线程完成
                try:
                    self.submit(lambda: self.dump_stats(path))
                except Exception:
                    pass
            signal.signal(signal.SIGUSR1, _on_signal)
        except (ValueError, AttributeError, OSError) as exc:
            # 非主线程 / 平台无 SIGUSR1（Windows）—— 不能只是"跳过"：
            # 装不上就等于 SIGUSR1 保持默认动作（终止进程），
            # `kill -USR1` 会把服务打死。所以这里必须显式告警。
            log_warning(f"写路径计数器钩子未安装（{exc}）；"
                        f"此时 kill -USR1 会终止进程，请勿使用")
            return False
        log_system_event(f"写路径计数器已就绪：kill -USR1 {os.getpid()} "
                         f"→ 写入 {path}")
        return True

def create_ntrip_server(db_manager):
    """按 `[io] mode` 选择数据面实现。"""
    mode = config.IO_MODE
    if mode == 'epoll':
        try:
            import selectors as _sel
            if not hasattr(_sel, 'EpollSelector'):
                log_warning("当前平台无 epoll，NTRIP 数据面回落 thread 模式")
                from .ntrip import NTRIPCaster
                return NTRIPCaster(db_manager)
        except Exception:
            from .ntrip import NTRIPCaster
            return NTRIPCaster(db_manager)

        log_info("NTRIP 数据面使用 epoll 单 reactor 模式")
        return EpollNTRIPCaster(db_manager)

    from .ntrip import NTRIPCaster
    return NTRIPCaster(db_manager)
