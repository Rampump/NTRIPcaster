"""W4.1 认证工作池验收：reactor 不再被 DB/PBKDF2 阻塞。

三个证据，一个都不能少：

1. **不阻塞**：DB 每次调用故意 sleep 0.4s，串行执行会让 8 个订阅排队 3.2s；
   这里要求"同时发起的 sourcetable 请求 250ms 内返回"——只有认证真的
   搬到别的线程才可能。
2. **有界队列**：1 个 worker + 上限 1 时，后续请求必须收到 503 而不是
   无限堆积。宁可让客户端重试，也不能把内存吃光。
3. **补偿回滚**：会话在等认证期间被对端关掉，注册产生的占位/在线记录
   必须退回去，否则名额被幽灵连接永久吃掉。

跑法：`python tests/test_auth_pool.py`
"""
import os
import socket
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, 'tests'))

from src import config
from src import connection
from src import forwarder
from src import ntrip_auth_pool
from src.ntrip_reactor import EpollNTRIPCaster
from test_read_side import FakeDB, Harness, free_port, wait_port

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


class PoolHarness(Harness):
    """补上 `pending`（首包 200）：真 forwarder 用 initial_data 装它，
    reactor 会把它挪进写队列；假件不补的话客户端一个字节都收不到。"""

    def _fake_add_client(self, client_socket, user, mount, agent, addr,
                         protocol_version, connection_id=None, initial_data=None):
        info = super()._fake_add_client(
            client_socket, user, mount, agent, addr, protocol_version,
            connection_id, initial_data)
        info['pending'] = bytearray(initial_data or b'')
        return info


class SlowDB(FakeDB):
    """每次查询都 sleep，模拟"SQLite 被锁 + PBKDF2 一万轮"的真实耗时。"""

    def __init__(self, delay=0.4, **kw):
        super().__init__(**kw)
        self.delay = delay
        self.calls = 0
        self._lock = threading.Lock()

    def _slow(self):
        with self._lock:
            self.calls += 1
        time.sleep(self.delay)

    def check_mount_exists_in_db(self, mount):
        self._slow()
        return super().check_mount_exists_in_db(mount)

    def verify_mount_and_user(self, mount, username, password,
                              mount_password=None, protocol_version='1.0'):
        self._slow()
        return super().verify_mount_and_user(
            mount, username, password, mount_password, protocol_version)

    def verify_download_user(self, mount, username, password):
        self._slow()
        return super().verify_download_user(mount, username, password)


def test_pool_unit():
    print('\n[W4.1] AuthWorkerPool 单元语义')
    pool = ntrip_auth_pool.AuthWorkerPool(workers=2, max_pending=2)
    results = []
    lock = threading.Lock()

    def job(i):
        def run():
            time.sleep(0.15)
            with lock:
                results.append(i)
        return run

    check('start 前提交被拒', pool.try_submit(lambda: None) is False)
    pool.start()
    check('提交 1', pool.try_submit(job(1)))
    check('提交 2', pool.try_submit(job(2)))
    check('队列满后提交被拒', pool.try_submit(job(3)) is False)
    check('拒绝计数已累加', pool.rejected == 1, f'{pool.rejected}')

    deadline = time.time() + 3
    while time.time() < deadline and len(results) < 2:
        time.sleep(0.02)
    check('任务都被执行', sorted(results) == [1, 2], str(results))
    check('pending 归零', pool.pending == 0, f'{pool.pending}')
    check('stats 字段齐全',
          set(pool.stats()) == {'auth_workers', 'auth_pending', 'auth_rejected'})
    pool.stop()


def run_reactor(db, workers=4, queue_max=64):
    port = free_port()
    olds = {k: getattr(config, k) for k in
            ('NTRIP_PORT', 'NTRIP_HOST', 'AUTH_MODE', 'IO_HANDSHAKE_TIMEOUT',
             'IO_AUTH_WORKERS', 'IO_AUTH_QUEUE_MAX', 'IO_AUTH_IN_THREADPOOL',
             'EXTERNAL_CASTER_ENABLED')}
    config.NTRIP_PORT = port
    config.NTRIP_HOST = '127.0.0.1'
    # 必须用 full 模式才能制造出"DB 慢"：
    # upload_only 下在线挂载点不查库（见 ClientRegistrar 的在线短路优化），
    # 认证几乎是纯内存操作，测不出"reactor 是否被阻塞"。
    config.AUTH_MODE = 'full'
    config.IO_HANDSHAKE_TIMEOUT = 10
    config.IO_AUTH_WORKERS = workers
    config.IO_AUTH_QUEUE_MAX = queue_max
    config.IO_AUTH_IN_THREADPOOL = True
    config.EXTERNAL_CASTER_ENABLED = False

    caster = EpollNTRIPCaster(db)
    t = threading.Thread(target=caster.start, daemon=True)
    t.start()
    return port, caster, t, olds


def stop_reactor(caster, t, olds):
    caster.stop()
    t.join(timeout=8)
    for k, v in olds.items():
        setattr(config, k, v)


def test_non_blocking():
    print('\n[W4.1] reactor 不被 DB 阻塞')
    got_clients = []

    def reader(sock):
        sock.settimeout(8)
        data = b''
        try:
            while b'\r\n\r\n' not in data:
                ch = sock.recv(256)
                if not ch:
                    break
                data += ch
        except OSError:
            pass
        got_clients.append(data)

    h = PoolHarness()
    # 挂载点必须"在线"，否则注册器会按 offline 直接 404，走不到认证延迟
    h.conn_mgr.online['M1'] = {'ip_address': '10.0.0.1', 'mount': 'M1'}
    db = SlowDB(delay=0.4)
    port, caster, t, olds = run_reactor(db, workers=4)
    try:
        check('reactor 起监听', wait_port(port))

        # 并发 8 条订阅：串行认证需要 8×0.4s = 3.2s
        socks = []
        for _ in range(8):
            s = socket.create_connection(('127.0.0.1', port), timeout=5)
            s.sendall(b"GET /M1 HTTP/1.0\r\nAuthorization: Basic eDp5\r\nUser-Agent: t\r\n\r\n")
            socks.append(s)
        for s in socks:
            threading.Thread(target=reader, args=(s,), daemon=True).start()

        time.sleep(0.1)   # 让它们都进入认证队列

        # 同时打一个不需要认证的请求：它必须在 reactor 里被立刻处理
        probe = socket.create_connection(('127.0.0.1', port), timeout=5)
        probe.settimeout(3)
        t0 = time.time()
        probe.sendall(b"GET /sourcetable HTTP/1.0\r\nUser-Agent: t\r\n\r\n")
        resp = b''
        while b'ENDSOURCETABLE' not in resp and time.time() - t0 < 2:
            ch = probe.recv(4096)
            if not ch:
                break
            resp += ch
        cost = time.time() - t0
        probe.close()

        check('认证期间 reactor 仍能服务其它请求（<250ms）', cost < 0.25,
              f'{cost * 1000:.0f}ms')
        check('sourcetable 内容正确', b'ENDSOURCETABLE' in resp, repr(resp[:40]))

        deadline = time.time() + 12
        while time.time() < deadline and len(got_clients) < 8:
            time.sleep(0.05)
        check('8 条订阅最终都完成认证',
              len(got_clients) == 8, f'{len(got_clients)}/8')
        check('认证结果都是 200',
              all(b'200' in g for g in got_clients),
              str([g[:12] for g in got_clients]))
        check('DB 查询确实被调用（>0 次）', db.calls > 0, f'{db.calls}')

        for s in socks:
            s.close()
    finally:
        stop_reactor(caster, t, olds)
        h.restore()


def test_queue_overflow():
    print('\n[W4.1] 认证队列满 → 503（有界降级）')
    h = PoolHarness()
    h.conn_mgr.online['M1'] = {'ip_address': '10.0.0.1', 'mount': 'M1'}
    db = SlowDB(delay=1.0)
    port, caster, t, olds = run_reactor(db, workers=1, queue_max=1)
    try:
        check('reactor 起监听', wait_port(port))

        results = []

        def one():
            s = socket.socket()
            s.settimeout(8)
            try:
                s.connect(('127.0.0.1', port))
                s.sendall(b"GET /M1 HTTP/1.0\r\nAuthorization: Basic eDp5\r\nUser-Agent: t\r\n\r\n")
                data = b''
                while b'\r\n\r\n' not in data:
                    ch = s.recv(256)
                    if not ch:
                        break
                    data += ch
                results.append(data)
            except OSError as exc:
                results.append(repr(exc).encode())
            finally:
                s.close()

        threads = [threading.Thread(target=one, daemon=True) for _ in range(6)]
        for th in threads:
            th.start()
            time.sleep(0.03)
        for th in threads:
            th.join(timeout=15)

        busy = sum(1 for r in results if b'503' in r)
        ok = sum(1 for r in results if b'200' in r)
        check('部分请求被 503 挡下（有界队列生效）', busy >= 1,
              f'503={busy}, 200={ok}, all={[r[:12] for r in results]}')
        check('没有把队列无限堆下去（总响应数=6）', len(results) == 6,
              f'{len(results)}')
        check('至少有一条正常完成', ok >= 1, f'{ok}')
    finally:
        stop_reactor(caster, t, olds)
        h.restore()


def test_rollback_on_disconnect():
    print('\n[W4.1] 认证期间断开 → 补偿回滚（不泄漏名额）')
    h = PoolHarness()
    h.conn_mgr.online['M1'] = {'ip_address': '10.0.0.1', 'mount': 'M1'}
    db = SlowDB(delay=0.6)
    port, caster, t, olds = run_reactor(db, workers=2)
    try:
        check('reactor 起监听', wait_port(port))

        # 发起订阅后**立刻**关掉：Decision 回来时会话已经不在了
        for _ in range(4):
            s = socket.create_connection(('127.0.0.1', port), timeout=5)
            s.sendall(b"GET /M1 HTTP/1.0\r\nAuthorization: Basic eDp5\r\nUser-Agent: t\r\n\r\n")
            s.close()

        time.sleep(2.5)   # 等认证任务全部完成 + 回滚执行

        alive = len(h.clients) - len(h.removed)
        check('转发器里没有幽灵客户端', alive == 0,
              f'added={len(h.clients)}, removed={len(h.removed)}')
        check('reactor 会话表已清空（除无）',
              len(caster._sessions) == 0, f'{len(caster._sessions)}')
        check('活动连接数归零', caster.active_connections == 0,
              f'{caster.active_connections}')
        check('认证池没有残留 pending',
              caster.auth_pool is not None and caster.auth_pool.pending == 0,
              f'{caster.auth_pool.pending if caster.auth_pool else "-"}')

        # 回滚后仍能正常接入：新订阅必须成功
        s = socket.create_connection(('127.0.0.1', port), timeout=5)
        s.settimeout(5)
        s.sendall(b"GET /M1 HTTP/1.0\r\nAuthorization: Basic eDp5\r\nUser-Agent: t\r\n\r\n")
        data = b''
        while b'\r\n\r\n' not in data:
            ch = s.recv(256)
            if not ch:
                break
            data += ch
        check('回滚后仍能正常订阅（名额没被吃掉）', b'200' in data, repr(data[:20]))
        s.close()
    finally:
        time.sleep(0.2)
        stop_reactor(caster, t, olds)
        h.restore()


def test_inline_anon_fastpath():
    """匿名订阅不该进池子：判定里不碰库，就在 reactor 里做完。

    现场：`.20` 上 12,000 条订阅按 300/s 爬坡，走池子只能建成 7,500 条
    （其余 30 秒拿不到 200）；同样的负载改内联后 12,000 条全部建成。
    这里锁住三件事：判定边界正确、e2e 能建成、**池子确实没被用过**。
    """
    print('\n[W7.4] 匿名订阅内联判定（不进认证池）')

    from src.ntrip_registrar import ClientRegistrar

    h = PoolHarness()
    h.conn_mgr.online['M1'] = {'ip_address': '10.0.0.1', 'mount': 'M1'}
    reg = ClientRegistrar(FakeDB())
    old_mode = config.AUTH_MODE
    try:
        config.AUTH_MODE = 'upload_only'
        check('upload_only + 在线挂载点 → 内联', reg.can_decide_inline('/M1'))
        check('离线挂载点 → 回池子（要查库区分 404）',
              not reg.can_decide_inline('/NOPE'))
        check('非法挂载点名 → 内联（纯字符串判定）',
              reg.can_decide_inline('/bad name!'))
        config.AUTH_MODE = 'full'
        check('full 模式 → 回池子（要撞 SQLite + PBKDF2）',
              not reg.can_decide_inline('/M1'))
    finally:
        config.AUTH_MODE = old_mode

    # e2e：8 条并发订阅，池子必须一条都没执行
    port, caster, t, olds = run_reactor(SlowDB(delay=0.0), workers=4)
    # run_reactor 里为了"造慢库"固定成 full，这里在发请求前改回 upload_only
    config.AUTH_MODE = 'upload_only'
    try:
        check('reactor 起监听', wait_port(port))
        socks = []
        for _ in range(8):
            s = socket.create_connection(('127.0.0.1', port), timeout=5)
            s.settimeout(5)
            s.sendall(b"GET /M1 HTTP/1.0\r\nUser-Agent: t\r\n\r\n")
            socks.append(s)
        ok = 0
        for s in socks:
            try:
                if b' 200 ' in s.recv(256):
                    ok += 1
            except OSError:
                pass
            s.close()
        check('8 条订阅全部 200', ok == 8, f'{ok}/8')
        pool = caster.auth_pool
        check('认证池没有执行任何订阅任务',
              pool is not None and pool.pending == 0 and pool.served == 0,
              f'pending={getattr(pool, "pending", None)} '
              f'served={getattr(pool, "served", None)}')
    finally:
        time.sleep(0.2)
        stop_reactor(caster, t, olds)
        h.restore()


def main():
    test_pool_unit()
    test_non_blocking()
    test_queue_overflow()
    test_rollback_on_disconnect()
    test_inline_anon_fastpath()

    print('\n' + '=' * 56)
    print(f'PASS={PASSED} FAIL={FAILED}')
    print('=' * 56)
    return 0 if FAILED == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
