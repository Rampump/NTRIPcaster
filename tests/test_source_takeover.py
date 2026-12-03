"""W7.1 两条 P0 的验收：源站不能被客户端风暴饿死，同 IP 重连要真正回收旧会话。

## 背景

`.20` 上 12,000 连接压测期间，`.19` 的源站每 30 秒左右自己断开重连一次，
每次间隔恰好 10.0x 秒 —— 那是对方 `NTRIP_HANDSHAKE_TIMEOUT = 10` 的硬超时。
两个独立成因：

1. **P0-1 饿死**：`AuthWorkerPool` 是纯 FIFO，源站握手排在 10,000 条客户端
   订阅后面。建连 3.6ms/条，排队就超过 10s。
2. **P0-2 双源站**：同 IP 重连时 `remove_mount_connection` 只摘记录不关 socket，
   旧会话仍在 reactor 里读数据 → 两条源站写同一个缓冲区（RTCM 帧交错），
   且记录被摘的瞬间 `is_mount_online()` 为 False → 新订阅全部 404。

## 本文件验什么

* **车道优先级**：lo 排满时 hi 仍可提交；源站任务插队到所有排队客户端之前；
* **同 IP 重连**：旧 socket 必须收到 FIN（证明 reactor 真的关了它）、
  在线记录不出现"掉线窗口"、**下游订阅不被踢**、新源站数据继续下发。

跑法：`python tests/test_source_takeover.py`
"""
import base64
import os
import shutil
import socket
import struct
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, 'tests'))

# 必须在 **import src 之前** 设好：`src.forwarder → src.connection → src.database`
# 在 import 期就把 config.DATABASE_PATH 固化下来了。晚一步设环境变量，
# 测试会把用户和挂载点写进仓库里的 2rtk.db（踩过一次）。
_TMPDIR = tempfile.mkdtemp(prefix='ntrip_takeover_')
os.environ['DATABASE_PATH'] = os.path.join(_TMPDIR, 'takeover.db')
os.environ['LOG_DIR'] = os.path.join(_TMPDIR, 'logs')
os.environ.setdefault('NTRIP_CONFIG_FILE',
                      os.path.join(ROOT, 'config.ini.example'))
os.makedirs(os.path.join(_TMPDIR, 'logs'), exist_ok=True)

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


def free_port():
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    port = s.getsockname()[1]
    s.close()
    return port


# ==================== P0-1：认证池双车道 ====================

def test_priority_lane():
    print('\n[W7.1] 认证池双车道：源站握手优先')
    from src import ntrip_auth_pool

    order = []
    gate = threading.Event()

    def job(tag, block=False):
        def run():
            if block:
                gate.wait(5)
            order.append(tag)
        return run

    pool = ntrip_auth_pool.AuthWorkerPool(workers=1, max_pending=4)
    pool.start()
    try:
        check('提交占位任务', pool.try_submit(job('lo1', block=True)))
        time.sleep(0.15)                       # 让唯一的 worker 进入 lo1
        for i in (2, 3, 4):
            check(f'排队客户端 {i}', pool.try_submit(job(f'lo{i}')))
        check('lo 已排 3 条时源站仍能提交',
              pool.try_submit(job('SRC'), priority=True))
        gate.set()

        deadline = time.time() + 5
        while time.time() < deadline and len(order) < 4:
            time.sleep(0.02)
        check('源站插队到所有排队客户端之前',
              order[:2] == ['lo1', 'SRC'], str(order))
        check('客户端任务没有丢', sorted(order) == ['SRC', 'lo1', 'lo2', 'lo3', 'lo4'],
              str(order))
    finally:
        gate.set()
        pool.stop()

    # lo 车道打满：普通提交被拒，源站照进 —— 这是"不被饿死"的核心性质
    pool2 = ntrip_auth_pool.AuthWorkerPool(workers=1, max_pending=2)
    gate2 = threading.Event()

    def hold():
        gate2.wait(5)

    pool2.start()
    try:
        pool2.try_submit(hold)
        time.sleep(0.15)
        check('lo 排队 1 条', pool2.try_submit(hold))
        check('lo 打满后普通提交被拒（有界降级仍在）',
              pool2.try_submit(hold) is False)
        check('lo 打满时源站仍可提交（不被客户端风暴饿死）',
              pool2.try_submit(hold, priority=True) is True)
        check('拒绝只记在 lo 车道',
              pool2.rejected == 1 and pool2.rejected_hi == 0,
              f'lo={pool2.rejected} hi={pool2.rejected_hi}')
        check('车道计数可分（hi=1，lo=2）',
              pool2.pending_hi == 1 and pool2.pending_lo == 2,
              f'hi={pool2.pending_hi} lo={pool2.pending_lo}')
    finally:
        gate2.set()
        pool2.stop()


# ==================== P0-2：同 IP 重连接管 ====================

def test_same_ip_takeover():
    print('\n[W7.1] 同 IP 重连：真正回收旧源站会话')
    tmpdir = _TMPDIR
    from src import config
    from src import connection
    from src import forwarder
    from src import ntrip_reactor
    from src.database import DatabaseManager

    dm = DatabaseManager()
    dm.init_database()
    dm.add_user('takeuser', 'mp12345')
    ok, msg = dm.add_mount('TAKE', 'mp12345')
    check('测试挂载点已创建', ok, msg)

    port = free_port()
    olds = {k: getattr(config, k) for k in
            ('NTRIP_PORT', 'NTRIP_HOST', 'AUTH_MODE', 'EXTERNAL_CASTER_ENABLED',
             'IO_HANDSHAKE_TIMEOUT', 'IO_AUTH_IN_THREADPOOL', 'IO_MODE',
             'MOUNT_RECONNECT_GRACE')}
    config.NTRIP_PORT = port
    config.NTRIP_HOST = '127.0.0.1'
    config.AUTH_MODE = 'full'
    config.EXTERNAL_CASTER_ENABLED = False
    config.IO_HANDSHAKE_TIMEOUT = 10
    config.IO_AUTH_IN_THREADPOOL = True     # 必须走异步，接管钩子才有意义
    # 必须与生产一致：`remove_mount_connection` 只在非 epoll 模式下才替我们
    # close socket。留在示例配置的 thread 上会让"没修好"也照样通过。
    config.IO_MODE = 'epoll'
    # 本文件测的是"宽限期内接管"：把宽限期压到 0.5s，末尾的 sleep(1.8)
    # 才仍然覆盖得到延迟清理（默认 10s 会让那段断言变成空跑）。
    config.MOUNT_RECONNECT_GRACE = 0.5

    fwd = forwarder.get_forwarder()
    forwarder.start_forwarder()

    caster = ntrip_reactor.EpollNTRIPCaster(dm)
    t = threading.Thread(target=caster.start, daemon=True)
    t.start()

    cred = base64.b64encode(b'takeuser:mp12345').decode()
    CHUNK = struct.Struct('>I')

    def chunk(seq, filler=b'X'):
        return CHUNK.pack(seq) + filler * 56

    def wait_port(timeout=8):
        end = time.time() + timeout
        while time.time() < end:
            try:
                socket.create_connection(('127.0.0.1', port), timeout=1).close()
                return True
            except OSError:
                time.sleep(0.05)
        return False

    def open_source(mount='TAKE'):
        s = socket.create_connection(('127.0.0.1', port), timeout=5)
        s.sendall((f"SOURCE /{mount} HTTP/1.0\r\n"
                   f"Authorization: Basic {cred}\r\n"
                   f"User-Agent: takeover-source\r\n\r\n").encode())
        s.settimeout(5)
        return s, s.recv(128)

    def open_client(mount='TAKE'):
        s = socket.create_connection(('127.0.0.1', port), timeout=5)
        s.sendall((f"GET /{mount} HTTP/1.0\r\n"
                   f"Authorization: Basic {cred}\r\n"
                   f"User-Agent: takeover-client\r\n\r\n").encode())
        s.settimeout(5)
        return s, s.recv(64)

    def read_until(sock, marker, budget=6.0):
        buf = b''
        end = time.time() + budget
        sock.settimeout(1.0)
        while time.time() < end:
            try:
                piece = sock.recv(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            if not piece:
                break
            buf += piece
            if marker in buf:
                break
        return buf

    src1 = cli = src2 = None
    try:
        check('reactor 起监听', wait_port())

        src1, line1 = open_source()
        check('源站 1 认证通过（ICY 200）',
              line1.startswith(b'ICY 200 OK'), repr(line1[:40]))
        deadline = time.time() + 3
        while time.time() < deadline and not connection.is_mount_online('TAKE'):
            time.sleep(0.02)
        check('挂载点已上线', connection.is_mount_online('TAKE'))
        old_sess = caster._source_by_mount.get('TAKE')
        check('源站会话已进索引', old_sess is not None)

        cli, head = open_client()
        check('订阅端首包是 ICY 200', head.startswith(b'ICY 200 OK'), repr(head[:40]))

        src1.sendall(chunk(1))
        got = read_until(cli, CHUNK.pack(1))
        check('切换前数据可通', CHUNK.pack(1) in got, f'{len(got)}B')

        # ---------- 同 IP 再次接入：必须接管，而不是"再挂一个" ----------
        src2, line2 = open_source()
        check('同 IP 重连返回 ICY 200', line2.startswith(b'ICY 200 OK'),
              repr(line2[:40]))

        # 旧 socket 必须收到 FIN：证明是 reactor 真的 close 了它，
        # 而不是只把在线记录换掉（旧实现就是这样，两条源站同时写一个缓冲区）
        src1.settimeout(3.0)
        try:
            tail = src1.recv(256)
        except socket.timeout:
            tail = b'<timeout>'
        except OSError:
            tail = b''
        check('旧源站 socket 已被 reactor 关闭（recv 得到 EOF）',
              tail == b'', repr(tail))

        check('旧会话已标记回收', old_sess.closing is True, str(old_sess.closing))
        new_sess = caster._source_by_mount.get('TAKE')
        check('索引已指向新源站会话',
              new_sess is not None and new_sess is not old_sess)
        check('会话表只剩 2 条（新源站 + 1 订阅）',
              len(caster._sessions) == 2, f'{len(caster._sessions)}')

        # 在线记录不能有"掉线窗口"：否则这期间的新订阅全部 404
        samples = []
        for _ in range(10):
            samples.append(connection.is_mount_online('TAKE'))
            time.sleep(0.02)
        check('接管期间挂载点始终在线（无 404 窗口）', all(samples), str(samples))

        # 订阅者不能被踢：它们订的是同一条流。
        # 光看 forwarder.stats 不够——`_drop_mount_subscribers` 只标记 closed
        # 并摘记账，不会调 forwarder.remove_client，所以必须查记账层。
        cm = connection.get_connection_manager()
        check('下游订阅未被踢（转发器侧）',
              fwd.stats['active_clients'] == 1,
              str(fwd.stats['active_clients']))
        check('下游订阅未被踢（用户记账仍在）',
              cm.get_user_connection_count('takeuser') == 1,
              str(cm.get_user_connection_count('takeuser')))
        check('挂载点订阅数未归零（src/_drop_mount_subscribers 没被触发）',
              cm.mount_connection_count.get('TAKE', 0) == 1,
              str(cm.mount_connection_count.get('TAKE', 0)))

        # ---------- 新源站的数据继续下发给老订阅 ----------
        for i in range(2, 7):
            src2.sendall(chunk(i))
            time.sleep(0.01)
        got = read_until(cli, CHUNK.pack(6))
        seqs = []
        pos = 0
        while pos + 60 <= len(got):
            seqs.append(CHUNK.unpack(got[pos:pos + 4])[0])
            pos += 60
        check('接管后订阅端继续收到新源站数据',
              seqs[-1] == 6 if seqs else False, str(seqs[-5:]))
        check('序号无回退/无重复（不是两条源站交错写）',
              seqs == sorted(set(seqs)), str(seqs))

        # 宽限期到期的延迟清理不能把新源站的记录删掉
        time.sleep(1.8)
        check('延迟清理后新源站仍在线', connection.is_mount_online('TAKE'))
        check('延迟清理后新会话仍在', caster._source_by_mount.get('TAKE') is new_sess)

    finally:
        for s in (src1, src2, cli):
            try:
                if s is not None:
                    s.close()
            except OSError:
                pass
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


def test_source_not_starved():
    """真实 reactor 下的饥饿复现：先压 48 条慢认证订阅，再插一个源站。

    没有 hi 车道时，源站要排在 48 条后面（48/4 × 0.4s ≈ 4.8s）；
    有 hi 车道时只需等一个在途任务（≤0.4s）+ 自己的认证（0.4s）。
    这条用例就是 P0-1 的现场判决：阈值 2s，两侧相差 3 倍以上。
    """
    print('\n[W7.1] 源站握手不被客户端风暴饿死')
    from test_auth_pool import SlowDB, run_reactor, stop_reactor
    from test_read_side import Harness, wait_port

    h = Harness()
    # IP 必须与本地连接一致：否则会先被"挂载点被别的 IP 占用 → 409"挡掉，
    # 测不到排队的部分
    h.conn_mgr.online['M1'] = {'ip_address': '127.0.0.1', 'mount': 'M1'}
    db = SlowDB(delay=0.4)
    port, caster, t, olds = run_reactor(db, workers=4, queue_max=256)
    socks = []
    src = None
    try:
        check('reactor 起监听', wait_port(port))

        for _ in range(48):
            s = socket.create_connection(('127.0.0.1', port), timeout=5)
            s.sendall(b"GET /M1 HTTP/1.0\r\nAuthorization: Basic eDp5\r\n"
                      b"User-Agent: flood\r\n\r\n")
            socks.append(s)

        time.sleep(0.2)      # 让它们都挤进 lo 车道
        queued = caster.auth_pool.pending_lo
        check('订阅已堆在 lo 车道（>20 条在途+排队）', queued > 20, f'{queued}')

        t0 = time.time()
        src = socket.create_connection(('127.0.0.1', port), timeout=5)
        src.sendall(b"SOURCE /M1 HTTP/1.0\r\nAuthorization: Basic eDp5\r\n"
                    b"User-Agent: real-source\r\n\r\n")
        src.settimeout(20)
        line = src.recv(128)
        cost = time.time() - t0

        check('源站握手成功（ICY 200）', line.startswith(b'ICY 200 OK'),
              repr(line[:30]))
        check('源站握手未被 lo 排队拖慢（<2s，无优先级约 4.8s）',
              cost < 2.0, f'{cost:.2f}s')
        check('源站车道等待已打点（0 < x < 2s）',
              0 < caster.source_auth_wait_max < 2.0,
              f'{caster.source_auth_wait_max:.2f}s')
        check('hi 车道确实被用到', caster.auth_pool.served_hi >= 1,
              f'{caster.auth_pool.served_hi}')
        check('源站没有被 lo 车道挤掉（rejected_hi == 0）',
              caster.auth_pool.rejected_hi == 0,
              f'{caster.auth_pool.rejected_hi}')
        check('订阅侧仍按有界语义排队（没有因为 hi 而丢）',
              caster.auth_pool.rejected <= 48, f'{caster.auth_pool.rejected}')
    finally:
        if src is not None:
            try:
                src.close()
            except OSError:
                pass
        for s in socks:
            try:
                s.close()
            except OSError:
                pass
        stop_reactor(caster, t, olds)
        h.restore()


def main():
    test_priority_lane()
    test_source_not_starved()
    test_same_ip_takeover()

    shutil.rmtree(_TMPDIR, ignore_errors=True)

    print('\n' + '=' * 56)
    print(f'PASS={PASSED} FAIL={FAILED}')
    print('=' * 56)
    return 0 if FAILED == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
