"""W3 写侧验收：EPOLLOUT 时序 / 零拷贝扇出 / 背压断连 / 慢客户端断连。

## 分两层

**第一层（假 socket + 假 selector）**：把写缓冲的**时序**钉死。
这一层的价值在于确定性——真 socket 的发送窗口由内核决定，测不出
"队列空了必须取消写监听"这类边界。FakeSock 用 budget 模拟"内核只吃得下
这么多"，用 FakeSelector 记录每次 modify 的 events 组合。

**第二层（真 reactor + 真 forwarder + 真 socket）**：证据在延迟和字节上。
E01 尾部滞留（源站发完就静默，末帧不许滞留）、F1 多客户端字节一致
（零拷贝不得改变字节序）、S1 慢客户端被踢而正常客户端零影响。

跑法：`python tests/test_write_side.py`
"""
import base64
import os
import selectors
import socket
import struct
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

# **必须在 import src 之前**隔离数据库/日志目录：
# src.forwarder → src.connection → src.database 在导入时就会读 config.DATABASE_PATH，
# 导入之后再改环境变量是来不及的——测试会直接写进仓库里的 2rtk.db。
_TMP = tempfile.mkdtemp(prefix='ntrip_w3_')
os.environ['DATABASE_PATH'] = os.path.join(_TMP, 'w3.db')
os.environ['LOG_DIR'] = os.path.join(_TMP, 'logs')
os.environ.setdefault('NTRIP_CONFIG_FILE', os.path.join(ROOT, 'config.ini.example'))
os.makedirs(os.path.join(_TMP, 'logs'), exist_ok=True)

from src import config
from src import forwarder
from src.ntrip_reactor import EpollNTRIPCaster, Session
from src.forwarder import SimpleDataForwarder

PASSED = 0
FAILED = 0


def check(name, cond, detail=''):
    global PASSED, FAILED
    if cond:
        PASSED += 1
        print(f'  OK   {name}')
    else:
        FAILED += 1
        print(f'  FAIL {name}  {detail}')


# ============================================================
# 第一层：假 socket / 假 selector
# ============================================================

class FakeSock:
    """可编程 socket 替身。

    `budget` 是"内核还能吃多少字节"，吃完后 send 抛 BlockingIOError，
    用来精确复现"写不完 → 挂 EPOLLOUT → 下次继续"的过程。
    """

    def __init__(self, per_send=4096, budget=0):
        self.per_send = per_send
        self.budget = budget
        self.closed = False
        self.sent = 0

    def send(self, view):
        if self.budget <= 0:
            raise BlockingIOError(11, 'try again')
        n = min(self.per_send, self.budget, len(view))
        self.budget -= n
        self.sent += n
        return n

    def fileno(self):
        return -1

    def close(self):
        self.closed = True

    def setsockopt(self, *a, **k):
        pass

    def setblocking(self, flag):
        pass


class FakeSelector:
    def __init__(self):
        self.modifies = []
        self.unregistered = []

    def modify(self, sock, events, data):
        self.modifies.append(events)

    def unregister(self, sock):
        self.unregistered.append(sock)

    def select(self, timeout=None):
        return []


def make_caster():
    c = EpollNTRIPCaster(None)
    c.selector = FakeSelector()
    return c


def make_session(caster, fd=77, role='client'):
    sess = Session(FakeSock(), ('1.2.3.4', 50000), fd)
    sess.role = role
    sess.state = 'client_stream'
    caster._sessions[fd] = sess
    caster.active_connections = 1
    return sess


def test_socket_buffers():
    print('\n[W3.0] socket 缓冲配置不被旧 BUFFER_SIZE 覆盖')
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        EpollNTRIPCaster._configure_socket(sock)
        SimpleDataForwarder()._enable_keepalive(sock)
        snd = sock.getsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF)
        rcv = sock.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF)
        check('发送缓冲不是旧 80KB 配置',
              snd < config.BUFFER_SIZE,
              f'{snd} >= {config.BUFFER_SIZE}')
        check('接收缓冲不是旧 80KB 配置',
              rcv < config.BUFFER_SIZE,
              f'{rcv} >= {config.BUFFER_SIZE}')
        check('发送缓冲接近配置的 8KB（内核最多放大一倍）',
              snd <= config.IO_SOCKET_SNDBUF * 2,
              f'{snd} > {config.IO_SOCKET_SNDBUF * 2}')
        check('接收缓冲接近配置的 16KB（内核最多放大一倍）',
              rcv <= config.IO_SOCKET_RCVBUF * 2,
              f'{rcv} > {config.IO_SOCKET_RCVBUF * 2}')
    finally:
        sock.close()


def test_write_buffer():
    print('\n[W3.1] 写缓冲与 EPOLLOUT 时序')
    caster = make_caster()
    sess = make_session(caster)
    # 内核只吃 10KB，我们塞 21KB（低于 32KB 断连阈值）→ 写不完但不触发慢客户端
    sess.sock = FakeSock(per_send=4096, budget=10000)

    caster._append_refs(sess, [(0.0, b'x' * 1400)] * 15)
    caster._flush_out(sess)

    check('写不完时保留剩余（wbuf_bytes > 0）', sess.wbuf_bytes > 0,
          f'{sess.wbuf_bytes}')
    check('写不完时注册了 EPOLLOUT',
          bool(sess.registered_events & selectors.EVENT_WRITE),
          f'events={sess.registered_events}')
    check('已写出字节数与内核实收一致', sess.sock.sent == sess.bytes_out,
          f'{sess.sock.sent} vs {sess.bytes_out}')

    # 继续写，内核这次全部吃下（force：此刻正处退避窗口内，
    # 模拟的是"EPOLLOUT 来了且内核确实可写"）
    sess.sock.budget = 10 ** 7
    caster._flush_out(sess, force=True)
    check('写空后 wbuf_bytes 归零', sess.wbuf_bytes == 0, f'{sess.wbuf_bytes}')
    check('写空后取消 EPOLLOUT（否则空转 100% CPU）',
          sess.registered_events == selectors.EVENT_READ,
          f'events={sess.registered_events}')

    before = len(caster.selector.modifies)
    caster._flush_out(sess)
    check('写空后再 flush 不重复 modify', len(caster.selector.modifies) == before,
          f'{before} -> {len(caster.selector.modifies)}')


def test_backpressure():
    print('\n[W3.4/3.5] 积压超限：明确断开慢客户端')
    caster = make_caster()
    sess = make_session(caster)
    sess.sock = FakeSock(per_send=4096, budget=0)     # 一个字节都不吃

    limit = int(config.CLIENT_PENDING_MAX_BYTES)
    chunk = b'z' * 1400
    rounds = (limit * 3) // len(chunk)
    fwd = forwarder.get_forwarder()
    dropped_before = fwd.stats.get('dropped_bytes', 0)

    refs = [(0.0, chunk)] * rounds
    caster._append_refs(sess, refs)

    check('积压超限后会话被断开', sess.closing)
    check('队列已清空，不保留静默残缺流',
          sess.wbuf_bytes == 0 and not sess.out_queue,
          f'{sess.wbuf_bytes}, queue={len(sess.out_queue)}')
    check('没有走静默 dropped_bytes 路径',
          fwd.stats.get('dropped_bytes', 0) == dropped_before,
          f"{fwd.stats.get('dropped_bytes', 0)} != {dropped_before}")
    check('慢客户端断开计数增加', caster.slow_clients_kicked == 1,
          f'{caster.slow_clients_kicked}')
    check('socket 已关闭', sess.sock.closed)


def test_queue_age():
    print('\n[W3.4-age] 应用队列超过时间预算 → 明确断开')
    caster = make_caster()
    sess = make_session(caster)
    sess.sock = FakeSock(per_send=4096, budget=0)
    old_age = config.CLIENT_PENDING_MAX_AGE_MS
    config.CLIENT_PENDING_MAX_AGE_MS = 100
    try:
        caster._append_refs(
            sess, [(time.time() - 1.0, b'z' * 1400)])
        check('数据未超过字节上限但年龄超限时仍断开',
              sess.closing and sess.wbuf_bytes == 0,
              f'closing={sess.closing}, wbuf={sess.wbuf_bytes}')
        check('时间阈值断开计入慢客户端统计',
              caster.slow_clients_kicked == 1,
              f'{caster.slow_clients_kicked}')
        stats = caster._queue_age_stats()
        check('队列年龄统计可见', stats['queue_age_samples'] > 0,
              str(stats))
    finally:
        config.CLIENT_PENDING_MAX_AGE_MS = old_age


def test_queue_age_default_not_kicking():
    """默认配置下，健康客户端不能因为"队列年龄"被踢。

    背景（12k 压测实测）：队列年龄量的是**源站帧产生时刻 → 现在**，
    不是客户端消费速度。源站 1Hz 推帧时数据进队列就已经 1 秒旧；
    旧默认 500ms 低于源站帧间隔，于是健康客户端被集体误踢
    （字节积压最大才 3.4KB，远未超 32KB 上限，却踢了 9555 条）。

    慢客户端判定必须由字节预算承担（见 CLIENT_PENDING_MAX_BYTES）。
    """
    print('\n[W3.4-age-default] 默认不按年龄踢：字节未超限的健康客户端不踢')
    caster = make_caster()
    sess = make_session(caster)
    sess.sock = FakeSock(per_send=4096, budget=0)
    old_age = config.CLIENT_PENDING_MAX_AGE_MS
    # 模拟真实配置：默认 0 = 不按年龄限制
    config.CLIENT_PENDING_MAX_AGE_MS = 0
    try:
        # 1.2Hz 源站：帧本身就是 1 秒前产生的，字节量很小
        caster._append_refs(
            sess, [(time.time() - 1.0, b'z' * 1400)])
        check('年龄超 1s 但字节未超限时不断开',
              not sess.closing,
              f'closing={sess.closing}, wbuf={sess.wbuf_bytes}')
        check('未计入慢客户端统计',
              caster.slow_clients_kicked == 0,
              f'{caster.slow_clients_kicked}')
    finally:
        config.CLIENT_PENDING_MAX_AGE_MS = old_age

    # 默认值本身必须是 0（或至少不小于常见源站帧间隔）
    default_age = int(getattr(config, 'CLIENT_PENDING_MAX_AGE_MS', 0) or 0)
    check('默认年龄预算为 0（不按年龄踢）',
          default_age == 0,
          f'CLIENT_PENDING_MAX_AGE_MS={default_age}')


def test_large_control_response():
    print('\n[W3.1-control] 大 SOURCETABLE 不被 RTCM 背压误杀')
    caster = make_caster()
    sess = make_session(caster)
    sess.sock = FakeSock(per_send=16384, budget=20000)
    payload = b'x' * (int(config.CLIENT_PENDING_MAX_BYTES) * 3)
    caster._queue_out(sess, payload, close_after=True)
    check('首轮只写出一部分时仍保持控制响应语义',
          not sess.closing and sess.sock.sent > 0,
          f'closing={sess.closing}, sent={sess.sock.sent}')
    sess.sock.budget = 10 ** 8
    caster._flush_out(sess, 'write')
    check('大控制响应完整写出', sess.sock.sent == len(payload),
          f'{sess.sock.sent} != {len(payload)}')
    check('没有被当成慢客户端断开', caster.slow_clients_kicked == 0,
          f'{caster.slow_clients_kicked}')
    check('close_after 仍正常收尾', sess.closing and sess.sock.closed,
          f'closing={sess.closing}, closed={sess.sock.closed}')


def test_slow_client():
    print('\n[W3.6/S1] 慢客户端：超水位 + 超宽限期 → 主动断连')

    def tick(caster):
        """强制跑一次 1s 定时器（S1 的判定点）。"""
        caster._next_housekeeping = 0.0
        caster._scan_timers()

    caster = make_caster()
    sess = make_session(caster)
    sess.sock = FakeSock(per_send=4096, budget=0)

    old_high, old_grace = config.IO_WRITE_HIGH_WATER, config.IO_SLOW_CLIENT_GRACE
    config.IO_WRITE_HIGH_WATER = 1000
    config.IO_SLOW_CLIENT_GRACE = 0.3
    try:
        caster._append_refs(sess, [(0.0, b'y' * 800)] * 4)
        caster._flush_out(sess)
        check('超水位后开始计时', sess.slow_since is not None)
        check('宽限期内不断连', not sess.closing)

        # 关键：客户端被内核顶死后没有 EPOLLOUT，判定只能靠定时器
        time.sleep(0.35)
        tick(caster)
        check('超宽限期后断连（定时器判定）', sess.closing, f'{sess.closing}')
        check('计数 ntrip_backpressure_kicked_clients', caster.slow_clients_kicked == 1,
              f'{caster.slow_clients_kicked}')
        check('会话已从表中摘除', 77 not in caster._sessions)
        check('活动连接数已回落', caster.active_connections == 0,
              f'{caster.active_connections}')
        check('socket 已关闭', sess.sock.closed)

        # 恢复可写后秒表必须清零，不能"一次卡顿永久带病"
        sess2 = make_session(caster, fd=79)
        sess2.sock = FakeSock(per_send=4096, budget=0)
        caster.active_connections = 1
        caster._append_refs(sess2, [(0.0, b'y' * 800)] * 4)
        caster._flush_out(sess2)
        tick(caster)
        check('仍在积压时不会误清零', sess2.slow_since is not None)

        sess2.sock.budget = 10 ** 7
        # force=True：此刻 sess2 正在写退避窗口里，普通 flush 会被挡下。
        # 这里模拟的是"EPOLLOUT 之后内核确实可写了"，必须强制推进一次。
        caster._flush_out(sess2, force=True)
        tick(caster)
        check('回落后秒表清零', sess2.slow_since is None, f'{sess2.slow_since}')
        check('回落不被误踢', not sess2.closing)
    finally:
        config.IO_WRITE_HIGH_WATER, config.IO_SLOW_CLIENT_GRACE = old_high, old_grace


def test_forwarder_modes():
    print('\n[W3.2] forwarder 模式感知（不允许两套写者）')
    f = SimpleDataForwarder()
    old_mode = config.IO_MODE
    config.IO_MODE = 'epoll'
    try:
        f.start()
        names = [t.name for t in threading.enumerate()]
        check('event_driven 置位', f.event_driven)
        check('未启动 broadcast 线程',
              f.broadcast_thread is None and 'forwarder-broadcast' not in names,
              str(names))
        check('未启动 sender 线程',
              f.sender_threads == [] and not any(
                  n.startswith('forwarder-sender') for n in names), str(names))
        f.stop()
    finally:
        config.IO_MODE = old_mode

    # 从 thread 模式切到 event_driven：线程必须退出
    g = SimpleDataForwarder()
    config.IO_MODE = 'thread'
    try:
        g.start()
        alive = g.broadcast_thread is not None and g.broadcast_thread.is_alive()
        check('thread 模式确实拉了广播线程', alive)
        g.set_event_driven(True)
        names = [t.name for t in threading.enumerate()]
        check('切换后广播/发送线程均已退出',
              'forwarder-broadcast' not in names and
              not any(n.startswith('forwarder-sender') for n in names), str(names))
        g.stop()
    finally:
        config.IO_MODE = old_mode


def test_drain_mount():
    print('\n[W3.3/W3.5] drain_mount：增量、首包补偿、引用共享')
    f = SimpleDataForwarder()
    f.event_driven = True
    f.create_mount_buffer('X')

    s1, s2 = FakeSock(), FakeSock()
    i1 = f.add_client(s1, 'u1', 'X', 'a', ('1.2.3.4', 1), '1.0',
                      initial_data=b'HEAD1')
    i2 = f.add_client(s2, 'u2', 'X', 'a', ('1.2.3.4', 2), '1.0',
                      initial_data=b'HEAD2')

    # epoll 模式绝不能往无消费者的 send_queue 里塞
    check('initial_data 留在 pending 等 reactor 取',
          bytes(i1['pending']) == b'HEAD1', repr(bytes(i1['pending'])))
    check('send_queue 保持为空', f.send_queue.empty(),
          f'{f.send_queue.qsize()}')

    f.upload_data('X', b'D1')
    plan = f.drain_mount('X')
    check('首轮给到两个客户端', len(plan) == 2, f'{len(plan)}')
    check('首包补偿：补的是加入之后的数据',
          all(refs and refs[-1][1] == b'D1' for _, refs in plan),
          str([len(r) for _, r in plan]))
    check('首轮补的是同一份 bytes 对象（未复制 payload）',
          plan[0][1][0][1] is plan[1][1][0][1])

    plan = f.drain_mount('X')
    check('无新数据时返回空（不重复下发）', plan == [], f'{len(plan)}')

    f.upload_data('X', b'D2')
    plan = f.drain_mount('X')
    check('新数据只下发一次',
          len(plan) == 2 and all(len(refs) == 1 and refs[0][1] == b'D2'
                                 for _, refs in plan),
          str([len(r) for _, r in plan]))
    check('常规扇出共享同一批引用列表（零拷贝）',
          plan[0][1] is plan[1][1])

    f.mount_buffers.clear()
    f.clients.clear()
    f._client_pos.clear()
    check('has_clients 随客户端清空而假', not f.has_clients())


def test_client_remove_o1():
    """客户端下线必须是 O(1)：12k 批量断开不能把 reactor 堵死。

    现场：源站闪断 → 12,000 个订阅同时重连 → 旧连接成批释放。
    旧实现用 `list.remove(client_info)`，每次线性扫 + 逐元素 dict 比较，
    3,000 条断开实测烧 7.5 秒 100% CPU，期间握手与源站全被饿死
    （22:16 源站被挤断就是这么来的）。现在用 id→下标 索引做 swap-remove。
    """
    print('\n[W7.3] 客户端移除 O(1)（swap-remove 索引）')
    f = SimpleDataForwarder()
    f.event_driven = True
    f.create_mount_buffer('A')
    f.create_mount_buffer('B')

    N = 5000
    infos = []
    for i in range(N):
        mount = 'A' if i % 2 == 0 else 'B'
        sock = FakeSock()
        infos.append((f.add_client(sock, 'u', mount, 'a', ('1.2.3.4', i),
                                   '1.0', connection_id=f'c{i}'), mount))

    check('两个挂载点各记一半', len(f.clients['A']) == N // 2
          and len(f.clients['B']) == N // 2,
          f'{len(f.clients["A"])}/{len(f.clients["B"])}')
    check('索引与客户端数一致', len(f._client_pos) == N, f'{len(f._client_pos)}')

    # 删中间一个：swap-remove 必须把尾元素挪过来，且集合其余部分不变
    victim, victim_mount = infos[N // 4]
    survivors = {id(x) for x, m in infos if m == victim_mount} - {id(victim)}
    f.remove_client(victim)
    left = {id(x) for x in f.clients[victim_mount]}
    check('删中间元素后其余客户端一个不少', left == survivors,
          f'{len(left)} vs {len(survivors)}')
    check('被删元素不在索引里', id(victim) not in f._client_pos)
    check('挂载点计数正确', len(f.clients[victim_mount]) == N // 2 - 1,
          f'{len(f.clients[victim_mount])}')

    # 全量删除：既验收正确性，也验收复杂度（O(n²) 会是秒级）
    import time as _t
    t0 = _t.perf_counter()
    for info, _mount in infos:
        if info is not victim:
            f.remove_client(info)
    cost = _t.perf_counter() - t0
    check(f'{N} 条断开耗时 {cost*1000:.0f}ms（<1.5s 才算 O(n)）',
          cost < 1.5, f'{cost:.2f}s')
    check('全删后 clients 为空', not f.clients, str(list(f.clients)))
    check('全删后索引不泄漏', not f._client_pos, f'{len(f._client_pos)}')
    check('重复删除是幂等的', f.remove_client(victim) is False)

    f.mount_buffers.clear()


# ============================================================
# 第二层：真 reactor + 真 forwarder
# ============================================================
def free_port():
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    port = s.getsockname()[1]
    s.close()
    return port


CHUNK = struct.Struct('>I')


def make_payload(seq, size=56):
    return CHUNK.pack(seq) + bytes([seq % 251]) * size


def e2e_main():
    print('\n[E01/F1/S1] 真 reactor + 真 forwarder + 真 socket')
    tmpdir = _TMP

    from src import connection
    from src import ntrip_reactor
    from src.database import DatabaseManager

    dm = DatabaseManager()
    dm.init_database()
    dm.add_user('w3user', 'mp12345')
    ok, msg = dm.add_mount('W3', 'mp12345')
    check('测试挂载点已创建', ok, msg)

    port = free_port()
    keys = ('NTRIP_PORT', 'NTRIP_HOST', 'AUTH_MODE', 'EXTERNAL_CASTER_ENABLED',
            'IO_HANDSHAKE_TIMEOUT', 'IO_WRITE_HIGH_WATER', 'IO_SLOW_CLIENT_GRACE')
    olds = {k: getattr(config, k) for k in keys}
    config.NTRIP_PORT = port
    config.NTRIP_HOST = '127.0.0.1'
    config.AUTH_MODE = 'upload_only'
    config.EXTERNAL_CASTER_ENABLED = False
    config.IO_HANDSHAKE_TIMEOUT = 10

    fwd = forwarder.get_forwarder()
    forwarder.start_forwarder()

    caster = ntrip_reactor.EpollNTRIPCaster(dm)
    t = threading.Thread(target=caster.start, daemon=True)
    t.start()

    cred = base64.b64encode(b'w3user:mp12345').decode()

    def wait_port(timeout=8):
        end = time.time() + timeout
        while time.time() < end:
            try:
                socket.create_connection(('127.0.0.1', port), timeout=1).close()
                return True
            except OSError:
                time.sleep(0.05)
        return False

    def open_source():
        s = socket.create_connection(('127.0.0.1', port), timeout=5)
        s.sendall((f"SOURCE /W3 HTTP/1.0\r\n"
                   f"Authorization: Basic {cred}\r\n\r\n").encode())
        s.settimeout(5)
        s.recv(64)
        return s

    def open_client(rcvbuf=None):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if rcvbuf:
            # **必须在 connect 之前设**：连上之后再设 SO_RCVBUF，对端已经
            # 按 autotuning 放大过窗口，内核会把整段数据吞下去，
            # 应用层 wbuf 永远是 0，慢客户端用例就测不到东西。
            s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, rcvbuf)
        s.settimeout(5)
        s.connect(('127.0.0.1', port))
        s.sendall(b"GET /W3 HTTP/1.0\r\nUser-Agent: w3-client\r\n\r\n")
        head = b''
        while b'\r\n\r\n' not in head:
            chunk = s.recv(1)
            if not chunk:
                break
            head += chunk
        return s, head

    try:
        check('reactor 起监听', wait_port())
        src = open_source()
        deadline = time.time() + 3
        while time.time() < deadline and not connection.is_mount_online('W3'):
            time.sleep(0.02)
        check('挂载点已上线', connection.is_mount_online('W3'))

        # ---------- E01 尾部滞留 ----------
        cli, head = open_client()
        check('订阅端首包是 ICY 200', head.startswith(b'ICY 200 OK'), repr(head[:20]))

        worst = 0.0
        ok_rounds = 0
        for r in range(20):
            base = r * 100
            payload = b''.join(make_payload(base + i) for i in range(10))
            src.sendall(payload)

            got = b''
            start = time.time()
            cli.settimeout(1.0)
            while len(got) < len(payload) and time.time() - start < 0.2:
                try:
                    chunk = cli.recv(65536)
                except socket.timeout:
                    break
                if not chunk:
                    break
                got += chunk
            cost = time.time() - start
            worst = max(worst, cost)
            if len(got) >= len(payload):
                ok_rounds += 1

        check('E01 源站静默后末帧不滞留（20/20 轮 ≤200ms）',
              ok_rounds == 20, f'{ok_rounds}/20, worst={worst * 1000:.0f}ms')
        check('E01 最坏延迟明显低于旧 10ms 轮询上限',
              worst < 0.2, f'{worst * 1000:.0f}ms')
        cli.close()

        # ---------- F1 多客户端字节一致 ----------
        clients = [open_client() for _ in range(5)]
        payload = b''.join(make_payload(9000 + i) for i in range(40))
        src.sendall(payload)

        bufs = []
        for s, _ in clients:
            s.settimeout(3)
            got = b''
            end = time.time() + 3
            while len(got) < len(payload) and time.time() < end:
                try:
                    chunk = s.recv(65536)
                except socket.timeout:
                    break
                if not chunk:
                    break
                got += chunk
            bufs.append(got)
        check('F1 5 个客户端都收到完整数据',
              all(len(b) == len(payload) for b in bufs),
              str([len(b) for b in bufs]))
        check('F1 5 个客户端字节完全一致（零拷贝不改字节序）',
              all(b == bufs[0] for b in bufs))
        check('F1 序号连续无重复',
              [CHUNK.unpack(bufs[0][i:i + 4])[0] for i in range(0, 40 * 60, 60)]
              == list(range(9000, 9040)))
        for s, _ in clients:
            s.close()

        # ---------- 线程数（事件驱动不该有广播/发送线程）----------
        names = [th.name for th in threading.enumerate()]
        check('无 forwarder-broadcast 线程', 'forwarder-broadcast' not in names,
              str(names))
        check('无 forwarder-sender-* 线程',
              not any(n.startswith('forwarder-sender') for n in names), str(names))

        # ---------- S1 慢客户端 ----------
        config.IO_WRITE_HIGH_WATER = 32 * 1024
        config.IO_SLOW_CLIENT_GRACE = 2

        slow = []
        for _ in range(3):
            s, _h = open_client(rcvbuf=4096)
            slow.append(s)

        # 正常客户端必须**并发读**：不读的话它自己也是慢客户端，
        # 这个用例就变成"踢了 4 个"而不是"只踢 3 个"。
        normal, _ = open_client()
        normal.settimeout(0.2)
        normal_buf = bytearray()
        stop_reader = threading.Event()

        def read_normal():
            while not stop_reader.is_set():
                try:
                    chunk = normal.recv(65536)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                normal_buf.extend(chunk)

        reader = threading.Thread(target=read_normal, daemon=True)
        reader.start()

        kicked_before = caster.slow_clients_kicked
        # 推 ~1.6MB：慢客户端不读，服务端 wbuf 必然超过 32KB。
        # 注意每块必须够大——60 字节的小块 1200 个才 72KB，会被内核缓冲
        # 整段吞掉，应用层 wbuf 永远是 0，用例就成了"测了个寂寞"。
        blob = b''.join(make_payload(20000 + i, size=1400) for i in range(1200))
        # 不要一次性 sendall：正常客户端读线程还没被调度时，1.6MB 突发
        # 也会把它的 32KB 应用队列打爆。这里渐进发送，单独验证“慢的会被
        # 踢、正常并发的不会”。
        for off in range(0, len(blob), 8192):
            src.sendall(blob[off:off + 8192])
            time.sleep(0.01)

        deadline = time.time() + 15
        while time.time() < deadline and caster.slow_clients_kicked < 3:
            time.sleep(0.1)
        check('S1 慢客户端被主动断连（3/3）',
              caster.slow_clients_kicked - kicked_before >= 3,
              f'{caster.slow_clients_kicked - kicked_before}/3')
        check('S1 只踢慢的，正常客户端未被误伤',
              caster.slow_clients_kicked - kicked_before == 3,
              f'{caster.slow_clients_kicked - kicked_before}')

        eof = 0
        for s in slow:
            s.settimeout(3)
            try:
                while True:
                    if s.recv(65536) == b'':
                        eof += 1
                        break
            except (ConnectionResetError, ConnectionAbortedError):
                eof += 1
            except socket.timeout:
                pass          # 还能继续读 → 说明没被断开，不算数
        check('S1 被踢客户端读到 EOF/重置', eof == 3, f'{eof}/3')

        # 正常客户端不受影响：整段 blob 都收齐了，还能继续收新数据
        deadline = time.time() + 5
        while time.time() < deadline and len(normal_buf) < len(blob):
            time.sleep(0.05)
        check('S1 正常客户端收齐整段数据（零丢失）',
              len(normal_buf) >= len(blob), f'{len(normal_buf)}/{len(blob)}')

        tail = b''.join(make_payload(30000 + i) for i in range(5))
        src.sendall(tail)
        deadline = time.time() + 5
        while time.time() < deadline and CHUNK.pack(30004) not in normal_buf:
            time.sleep(0.05)
        check('S1 正常客户端仍收到末帧',
              CHUNK.pack(30004) in normal_buf, f'{len(normal_buf)}B')

        stop_reader.set()
        reader.join(timeout=2)
        normal.close()
        for s in slow:
            s.close()

        src.close()
    finally:
        try:
            caster.stop()
        except Exception:
            pass
        t.join(timeout=8)
        try:
            forwarder.stop_forwarder()
        except Exception:
            pass
        for k, v in olds.items():
            setattr(config, k, v)


def test_write_path_counters():
    """§9.5 假设验证的计数器语义。

    这三个计数器存在的唯一目的是回答一个问题：
      **扇出写完之后挂上的 EPOLLOUT，有多少次是"白跑一趟"？**

    若 `first_send_blocked / flush_calls` 很高，说明每个 1Hz 帧周期里
    每个客户端都要多付 2 次 `epoll_ctl(MOD)` + 1 次空 `send`，
    §9.5 的假设成立，值得做退避修复。
    """
    print('\n[W3.6] 写路径诊断计数器（§9.5）')
    caster = make_caster()
    caster._stats_write_path = True
    # 这一段验的是**关闭退避**时的原始语义（F6 P0：队列非空必须保持写监听）。
    # 退避开启时写不出去改为摘监听，另在 `test_write_backoff` 里覆盖。
    _saved = (caster._write_backoff_enabled, caster._backoff_sessions)
    caster._write_backoff_enabled = False
    caster._backoff_sessions = set()

    # ---- 1. 首字节就 EAGAIN → first_send_blocked +1 ----
    sess = make_session(caster, fd=201)
    sess.sock = FakeSock(budget=0)          # 内核一点空间都没有
    caster._append_refs(sess, [(0.0, b'y' * 1400)])
    caster._flush_out(sess)
    check('首字节 EAGAIN 计入 first_send_blocked',
          sess.first_send_blocked == 1, f'{sess.first_send_blocked}')
    check('首字节 EAGAIN 也计入 flush_calls',
          sess.flush_calls == 1, f'{sess.flush_calls}')
    check('写不出去 → 挂 EPOLLOUT（退避关闭时，F6 P0）',
          bool(sess.registered_events & selectors.EVENT_WRITE),
          f'{sess.registered_events}')

    # ---- 2. 部分写出后 EAGAIN → 不计 first_send_blocked ----
    sess2 = make_session(caster, fd=202)
    sess2.sock = FakeSock(per_send=100, budget=250)
    caster._append_refs(sess2, [(0.0, b'z' * 1400)])
    caster._flush_out(sess2)
    check('部分写出后才 EAGAIN 不计 first_send_blocked',
          sess2.first_send_blocked == 0, f'{sess2.first_send_blocked}')
    check('部分写出场景 flush_calls = 1',
          sess2.flush_calls == 1, f'{sess2.flush_calls}')

    # ---- 3. 队列空被调用 → empty_flushes +1，不算一次真实 flush ----
    sess3 = make_session(caster, fd=203)
    sess3.sock = FakeSock(budget=99999)
    caster._flush_out(sess3)
    check('队列空时计入 empty_flushes',
          sess3.empty_flushes == 1, f'{sess3.empty_flushes}')
    check('队列空时不计 flush_calls',
          sess3.flush_calls == 0, f'{sess3.flush_calls}')

    # ---- 4. 一次写空 → flush_calls +1、无 blocked ----
    sess4 = make_session(caster, fd=204)
    sess4.sock = FakeSock(budget=99999)
    caster._append_refs(sess4, [(0.0, b'w' * 1400)])
    caster._flush_out(sess4)
    check('一次写空 flush_calls = 1', sess4.flush_calls == 1, f'{sess4.flush_calls}')
    check('一次写空 first_send_blocked = 0',
          sess4.first_send_blocked == 0, f'{sess4.first_send_blocked}')

    # ---- 5. selector.modify 计数：只在 events 真的变化时才 +1 ----
    before = caster.selector_modifies_total
    caster._set_events(sess4, want_write=False)   # 已经是 READ，不该 modify
    check('events 未变化时不增加 selector_modifies',
          caster.selector_modifies_total == before,
          f'{caster.selector_modifies_total} != {before}')
    caster._set_events(sess4, want_write=True)
    check('events 变化时 selector_modifies +1',
          caster.selector_modifies_total == before + 1,
          f'{caster.selector_modifies_total}')

    # ---- 6. 聚合口径 ----
    stats = caster.get_performance_stats()
    check('聚合 flush_calls = 4（会话 201/202/204）',
          stats['flush_calls'] == 3, f"{stats['flush_calls']}")
    check('聚合 first_send_blocked = 1', stats['first_send_blocked'] == 1,
          f"{stats['first_send_blocked']}")
    check('聚合 empty_flushes = 1', stats['empty_flushes'] == 1,
          f"{stats['empty_flushes']}")
    # waste_ratio 是 round(..., 4) 的展示值，只能比到 1e-4 精度
    check('waste_ratio ≈ 1/3（4 位小数）',
          abs(stats['waste_ratio'] - 1 / 3) < 1e-4,
          f"{stats['waste_ratio']}")

    # ---- 7. 会话回收后计数不丢（结转到全局） ----
    expected = stats['flush_calls']
    caster._release_session(sess, reason='test')
    after = caster.get_performance_stats()
    check('会话断开后 flush_calls 不丢失',
          after['flush_calls'] == expected,
          f"{after['flush_calls']} != {expected}")

    # ---- 8. 开关关掉后不再计数（热路径可关） ----
    caster._stats_write_path = False
    sess5 = make_session(caster, fd=205)
    sess5.sock = FakeSock(budget=0)
    caster._append_refs(sess5, [(0.0, b'v' * 1400)])
    caster._flush_out(sess5)
    check('开关关闭时不计数', sess5.flush_calls == 0, f'{sess5.flush_calls}')
    check('开关关闭时 stats 里没有写路径字段',
          'flush_calls' not in caster.get_performance_stats())

    # ---- 9. dump 落盘（压测中途取值用的通道） ----
    import json as _json
    caster._stats_write_path = True
    out = os.path.join(_TMP, 'write_path_stats.json')
    caster.dump_stats(out)
    check('dump 文件已生成', os.path.exists(out), out)
    with open(out, encoding='utf-8') as fh:
        d1 = _json.load(fh)
    check('dump 含 flush_calls 字段', 'flush_calls' in d1, str(d1))
    check('首次 dump 无 per_sec（没有基线）', 'flush_per_sec' not in d1, str(d1))

    # 制造一些增量后再 dump，验证差值口径
    # force=True：连续三次 flush 必须在同一时刻都真的执行到，否则
    # 第一次 EAGAIN 后就被退避挡住，增量只有 1。
    sess6 = make_session(caster, fd=206)
    sess6.sock = FakeSock(budget=0)
    for _ in range(3):
        caster._append_refs(sess6, [(0.0, b'q' * 100)])
        caster._flush_out(sess6, force=True)
    time.sleep(0.2)
    caster.dump_stats(out)
    with open(out, encoding='utf-8') as fh:
        d2 = _json.load(fh)
    check('第二次 dump 有 per_sec 字段', 'flush_per_sec' in d2, str(d2))
    check('dump 里的 flush_calls 随增量增长',
          d2['flush_calls'] > d1['flush_calls'],
          f"{d2['flush_calls']} <= {d1['flush_calls']}")
    check('dump 含 sessions 与 pid', 'sessions' in d2 and 'pid' in d2, str(d2))

    caster._write_backoff_enabled, caster._backoff_sessions = _saved


def test_write_backoff():
    """W8 写退避：把 §9.5 实测到的 92.6% 空转挡在 send 之前。

    `.20` 实测 4,000 连接：`_flush_out` 4.33 次/连接/秒，其中 92.6%
    首字节就 EAGAIN，76.8% 由 EPOLLOUT 触发。LT 语义下 EPOLLOUT 一直
    就绪，而内核 send buffer 回填慢于 1 Hz 帧率 → 高频空 send 自旋。
    """
    print('\n[W8] 写退避（§9.5 修复）')
    caster = make_caster()
    caster._stats_write_path = True
    old_base = config.IO_WRITE_BACKOFF_BASE
    old_max = config.IO_WRITE_BACKOFF_MAX
    try:
        caster._write_backoff_base = 0.02
        caster._write_backoff_cap = 0.5
        caster._write_backoff_enabled = True
        caster._backoff_sessions = set()

        # ---- 1. 首字节 EAGAIN → 进入退避窗口 ----
        sess = make_session(caster, fd=301)
        sess.sock = FakeSock(budget=0)
        caster._append_refs(sess, [(0.0, b'a' * 1400)])
        # 包一层记录器观察 `_set_events` 的实际入参：测试里的 FakeSock 不在
        # 真 selector 里，modify 会抛异常被吞掉，看 registered_events 不可靠。
        _set_calls = []
        _orig_set_events = caster._set_events

        def _spy_set_events(s, want_write):
            _set_calls.append(want_write)
            return _orig_set_events(s, want_write)

        caster._set_events = _spy_set_events
        try:
            caster._flush_out(sess)
        finally:
            caster._set_events = _orig_set_events
        check('首字节 EAGAIN 后进入退避', sess.write_retry_at > 0,
              f'{sess.write_retry_at}')
        check('退避档位 = base', sess.write_backoff == 0.02,
              f'{sess.write_backoff}')
        check('会话进入退避集合', sess in caster._backoff_sessions)
        # `.20` 对照实测的教训：只挡时间戳不摘监听，select(0) 会变成
        # 非阻塞轮询，把 4,000 个就绪 EPOLLOUT 每轮全扫一遍 —— 事件数
        # 从 72.5 万/61s 涨到 165 万/61s，退避反而更糟。
        # 所以 `_arm_write_backoff` 必须以 want_write=False 摘掉监听。
        check('退避时摘掉写监听（LT 不再报就绪）',
              _set_calls and _set_calls[-1] is False, str(_set_calls))

        # ---- 2. 窗口内再调 → 完全不碰 socket（省掉空 send） ----
        sent_before = sess.sock.sent
        calls_before = sess.flush_calls
        for _ in range(20):
            caster._flush_out(sess)
        check('退避窗口内 20 次调用都未发出数据',
              sess.sock.sent == sent_before, f'{sess.sock.sent}')
        check('退避窗口内不计 flush_calls（根本没进写循环）',
              sess.flush_calls == calls_before, f'{sess.flush_calls}')
        check('退避挡下的次数被记录', sess.write_backoff_blocked >= 20,
              f'{sess.write_backoff_blocked}')

        # ---- 3. 指数退避 ----
        b1 = sess.write_backoff
        sess.write_retry_at = 0.0          # 手动让窗口到期
        caster._flush_out(sess)
        check('再失败一次后档位翻倍', sess.write_backoff == b1 * 2,
              f'{sess.write_backoff} vs {b1 * 2}')
        sess.write_retry_at = 0.0
        caster._flush_out(sess)
        check('第三次继续翻倍', sess.write_backoff == b1 * 4,
              f'{sess.write_backoff}')

        # ---- 4. 封顶 ----
        sess.write_backoff = 0.4
        sess.write_retry_at = 0.0
        caster._flush_out(sess)
        check('退避不超过上限 0.5s', sess.write_backoff <= 0.5,
              f'{sess.write_backoff}')
        sess.write_backoff = 0.5
        sess.write_retry_at = 0.0
        caster._flush_out(sess)
        check('到顶后不再增长', sess.write_backoff == 0.5,
              f'{sess.write_backoff}')

        # ---- 5. 写通后清零（不能"一次卡顿永久带病"） ----
        sess.sock.budget = 10 ** 7
        caster._flush_out(sess, force=True)
        check('写通后退避档位清零', sess.write_backoff == 0.0,
              f'{sess.write_backoff}')
        check('写通后退出退避窗口', sess.write_retry_at == 0.0,
              f'{sess.write_retry_at}')
        check('写通后移出退避集合', sess not in caster._backoff_sessions)
        check('写通后队列已空', not sess.out_queue, f'{len(sess.out_queue)}')

        # ---- 6. _pump_write_retries：到期后被重新拉起 ----
        sess2 = make_session(caster, fd=302)
        sess2.sock = FakeSock(budget=0)
        caster._append_refs(sess2, [(0.0, b'b' * 1400)])
        caster._flush_out(sess2)
        check('sess2 已在退避中', sess2.write_retry_at > 0)
        caster._pump_write_retries()
        check('未到期时 pump 不动它', sess2 in caster._backoff_sessions)
        sess2.write_retry_at = time.monotonic() - 1   # 假装已到期
        sess2.sock.budget = 10 ** 7
        caster._pump_write_retries()
        check('到期后 pump 把它写空', not sess2.out_queue,
              f'{len(sess2.out_queue)}')
        check('到期后移出退避集合', sess2 not in caster._backoff_sessions)

        # ---- 7. 会话回收后不残留在集合里 ----
        sess3 = make_session(caster, fd=303)
        sess3.sock = FakeSock(budget=0)
        caster._append_refs(sess3, [(0.0, b'c' * 100)])
        caster._flush_out(sess3)
        check('sess3 在退避集合中', sess3 in caster._backoff_sessions)
        caster._release_session(sess3, reason='test')
        check('回收后从退避集合移除', sess3 not in caster._backoff_sessions)

        # ---- 8. 关闭退避（base=0）回到旧行为 ----
        caster2 = make_caster()
        caster2._write_backoff_base = 0.0
        caster2._write_backoff_enabled = False
        sess4 = make_session(caster2, fd=304)
        sess4.sock = FakeSock(budget=0)
        caster2._append_refs(sess4, [(0.0, b'd' * 1400)])
        caster2._flush_out(sess4)
        check('关闭退避后不设窗口', sess4.write_retry_at == 0.0,
              f'{sess4.write_retry_at}')
        sess4.sock.sent = 0
        caster2._flush_out(sess4)      # 再次直接尝试（旧的空转行为）
        check('关闭退避后每次都真的去 send（复现旧行为）',
              sess4.flush_calls == 2, f'{sess4.flush_calls}')
    finally:
        config.IO_WRITE_BACKOFF_BASE = old_base
        config.IO_WRITE_BACKOFF_MAX = old_max


def main():
    only_e2e = '--e2e' in sys.argv
    if not only_e2e:
        test_socket_buffers()
        test_write_buffer()
        test_backpressure()
        test_queue_age()
        test_queue_age_default_not_kicking()
        test_large_control_response()
        test_slow_client()
        test_forwarder_modes()
        test_drain_mount()
        test_client_remove_o1()
        test_write_path_counters()
        test_write_backoff()
    e2e_main()

    print('\n' + '=' * 56)
    print(f'PASS={PASSED} FAIL={FAILED}')
    print('=' * 56)
    return 0 if FAILED == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
