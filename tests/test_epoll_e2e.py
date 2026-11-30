"""W2 epoll 端到端：真实 forwarder + 真实 SQLite + 真实 socket。

`test_smoke.py` 用的是 `create_ntrip_server()` 工厂，在非 Linux 平台会自动
回落到 thread 模式，所以它证明不了 reactor 的数据通路。本文件直接实例化
`EpollNTRIPCaster`（选择器后端可以是 select/poll/epoll），把**真**的
connection / forwarder / 数据库接上，验证：

1. 源站推流 → 订阅端收到的第一段字节必须是 `ICY 200 OK`，之后才是 RTCM；
   （这是 `initial_data` 机制的核心，串包就是这里挂）
2. 推 N 块数据，订阅端收到的序号连续、无重复、无丢失；
3. 订阅端断开后连接数回落、挂载点不受影响；
4. 源站断开后挂载点下线，1.5s 延迟清理不误删新连接。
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


def main():
    tmpdir = tempfile.mkdtemp(prefix='ntrip_epoll_e2e_')
    os.environ['DATABASE_PATH'] = os.path.join(tmpdir, 'e2e.db')
    os.environ['LOG_DIR'] = os.path.join(tmpdir, 'logs')
    os.environ.setdefault('NTRIP_CONFIG_FILE',
                          os.path.join(ROOT, 'config.ini.example'))
    os.makedirs(os.path.join(tmpdir, 'logs'), exist_ok=True)

    from src import config
    from src import connection
    from src import forwarder
    from src import ntrip_reactor
    from src.database import DatabaseManager

    dm = DatabaseManager()
    dm.init_database()
    dm.add_user('e2euser', 'mp12345')
    ok, msg = dm.add_mount('E2E', 'mp12345')
    check('测试挂载点已创建', ok, msg)

    port = free_port()
    olds = {k: getattr(config, k) for k in
            ('NTRIP_PORT', 'NTRIP_HOST', 'AUTH_MODE', 'EXTERNAL_CASTER_ENABLED',
             'IO_HANDSHAKE_TIMEOUT')}
    config.NTRIP_PORT = port
    config.NTRIP_HOST = '127.0.0.1'
    config.AUTH_MODE = 'full'
    config.EXTERNAL_CASTER_ENABLED = False
    config.IO_HANDSHAKE_TIMEOUT = 10

    fwd = forwarder.get_forwarder()
    forwarder.start_forwarder()

    caster = ntrip_reactor.EpollNTRIPCaster(dm)
    t = threading.Thread(target=caster.start, daemon=True)
    t.start()

    cred = base64.b64encode(b'e2euser:mp12345').decode()

    def wait_port(timeout=8):
        end = time.time() + timeout
        while time.time() < end:
            try:
                socket.create_connection(('127.0.0.1', port), timeout=1).close()
                return True
            except OSError:
                time.sleep(0.05)
        return False

    def open_source(mount='E2E'):
        s = socket.create_connection(('127.0.0.1', port), timeout=5)
        s.sendall((f"SOURCE /{mount} HTTP/1.0\r\n"
                   f"Authorization: Basic {cred}\r\n"
                   f"User-Agent: e2e-source\r\n\r\n").encode())
        s.settimeout(5)
        line = s.recv(128)
        return s, line

    def open_client(mount='E2E'):
        s = socket.create_connection(('127.0.0.1', port), timeout=5)
        s.sendall((f"GET /{mount} HTTP/1.0\r\n"
                   f"Authorization: Basic {cred}\r\n"
                   f"User-Agent: e2e-client\r\n\r\n").encode())
        s.settimeout(5)
        return s

    try:
        check('reactor 起监听', wait_port())

        src, line = open_source()
        check('源站认证通过（ICY 200）', line.startswith(b'ICY 200 OK'), repr(line[:40]))
        deadline = time.time() + 3
        while time.time() < deadline and not connection.is_mount_online('E2E'):
            time.sleep(0.02)
        check('挂载点已上线', connection.is_mount_online('E2E'))

        # ---------- 首包顺序 + 数据完整性 ----------
        cli = open_client()
        # 先读响应头：必须整段是 ICY 200，不能在它前面出现 RTCM 字节
        head = cli.recv(64)
        check('订阅端首包是 ICY 200（未与 RTCM 串包）',
              head.startswith(b'ICY 200 OK'), repr(head[:40]))

        CHUNK = struct.Struct('>I')
        expect = []
        for i in range(200):
            payload = CHUNK.pack(i) + bytes([i % 251]) * 56
            expect.append(payload)
            src.sendall(payload)
            if i % 20 == 0:
                time.sleep(0.005)

        buf = b''
        cli.settimeout(8)
        deadline = time.time() + 8
        while time.time() < deadline and len(buf) < sum(len(p) for p in expect):
            try:
                chunk = cli.recv(65536)
            except socket.timeout:
                break
            if not chunk:
                break
            buf += chunk

        # 去掉可能粘连在首包里的响应尾巴（ICY 200 OK\r\n\r\n）
        if buf.startswith(b'ICY 200 OK'):
            idx = buf.find(b'\r\n\r\n')
            buf = buf[idx + 4:] if idx >= 0 else buf
        # 首包已经单独 recv 过，这里把 head 里超出头部的内容补回来
        idx = head.find(b'\r\n\r\n')
        if idx >= 0:
            buf = head[idx + 4:] + buf

        seqs = []
        pos = 0
        while pos + 60 <= len(buf):
            seqs.append(CHUNK.unpack(buf[pos:pos + 4])[0])
            pos += 60
        check('收到全部 200 块', len(seqs) >= 200, f'{len(seqs)}')
        check('序号从 0 连续递增且无重复',
              seqs[:200] == list(range(200)), f'{seqs[:10]}...{seqs[-3:]}')

        # ---------- 订阅端断开 ----------
        cli.close()
        deadline = time.time() + 5
        while time.time() < deadline and fwd.stats['active_clients'] > 0:
            time.sleep(0.05)
        check('订阅端断开后转发器客户端归零',
              fwd.stats['active_clients'] == 0,
              str(fwd.stats['active_clients']))
        check('订阅端断开不影响挂载点', connection.is_mount_online('E2E'))

        # ---------- 源站断开 ----------
        src.close()
        deadline = time.time() + 5
        while time.time() < deadline and connection.is_mount_online('E2E'):
            time.sleep(0.05)
        check('源站断开后挂载点下线', not connection.is_mount_online('E2E'))

        # ---------- 立刻重连：1.5s 延迟清理不能误删新连接 ----------
        src2, line2 = open_source()
        check('源站可立即重连', line2.startswith(b'ICY 200 OK'), repr(line2[:40]))
        time.sleep(1.0)   # 跨过旧连接的 1.5s 延迟清理窗口

        # 先订阅再推流：订阅只补"加入之后"的数据（join_index 语义）
        cli2 = open_client()
        cli2.settimeout(5)
        got = b''
        while b'\r\n\r\n' not in got:
            chunk = cli2.recv(4096)
            if not chunk:
                break
            got += chunk
            if len(got) > 4096:
                break

        for i in range(900, 905):
            src2.sendall(CHUNK.pack(i) + b'X' * 56)
            time.sleep(0.01)

        deadline = time.time() + 5
        while time.time() < deadline and got.count(b'X' * 56) < 5:
            try:
                chunk = cli2.recv(4096)
            except socket.timeout:
                break
            if not chunk:
                break
            got += chunk
        check('重连后订阅端仍能收到数据', got.count(b'X' * 56) >= 5,
              f'{len(got)}B, X 块={got.count(b"X" * 56)}')
        cli2.close()
        src2.close()

        time.sleep(2.0)
        check('延迟清理后挂载点已下线', not connection.is_mount_online('E2E'))
        check('延迟清理后缓冲区已删除',
              'E2E' not in fwd.mount_buffers, str(list(fwd.mount_buffers)))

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
        shutil.rmtree(tmpdir, ignore_errors=True)

    print('\n' + '=' * 56)
    print(f'PASS={PASSED} FAIL={FAILED}')
    print('=' * 56)
    return 0 if FAILED == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
