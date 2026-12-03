"""MOUNT_RECONNECT_GRACE 验收：源站轮换重连对订阅端透明。

## 背景

客户端（2RTKserver 等）会每 30 分钟主动轮换一次上传会话，目的是规避半开
连接——RTCM 只有 1~2 KB/s，云端断电或 NAT 表老化时 TCP 不发 FIN/RST，
`sendall()` 会一直以为成功。轮换是合理设计，代价只是"断开 → 重连"的间隔，
实测约 2 秒（失败后按 2/5/15/30/60 退避）。

旧实现把源站下线宽限期**硬编码成 1.5 秒**：宽限期先到期 → 踢光订阅者 →
0.5 秒后源站才连上。一次源站轮换被放大成 N 个订阅者重连，它们重连时还
可能撞上"挂载点暂时不在线"变成集体 404（现场实测 600+）。

## 本文件验什么

1. 配置默认值是 10 秒（覆盖首次 2 秒 + 退避第一档 5 秒）；
2. **断开 2 秒后重连**：订阅者不踢、缓冲区复用、新源站数据继续下发；
3. 宽限期由配置驱动且"该踢还踢"：把宽限期压到 0.4 秒后，同样等 2 秒
   再重连就来不及了，订阅者必须被正常清理——否则等于把真故障保活。

跑法：`python tests/test_mount_grace.py`
"""
import base64
import configparser
import os
import socket
import struct
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

# 必须在 **import src 之前** 设好：`src.forwarder → src.connection → src.database`
# 在 import 期就把 config.DATABASE_PATH 固化下来了。
_TMPDIR = tempfile.mkdtemp(prefix='ntrip_grace_')
os.environ['DATABASE_PATH'] = os.path.join(_TMPDIR, 'grace.db')
os.environ['LOG_DIR'] = os.path.join(_TMPDIR, 'logs')
os.environ.setdefault('NTRIP_CONFIG_FILE',
                      os.path.join(ROOT, 'config.ini.example'))
os.makedirs(os.path.join(_TMPDIR, 'logs'), exist_ok=True)

PASSED = 0
FAILED = 0

CHUNK = struct.Struct('>I')
CHUNK_SIZE = 60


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


def chunk(seq, filler=b'X'):
    return CHUNK.pack(seq) + filler * (CHUNK_SIZE - 4)


def read_until(sock, marker, budget=5.0):
    buf = b''
    end = time.time() + budget
    sock.settimeout(0.5)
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


def seqs_in(buf):
    out = []
    pos = 0
    while pos + CHUNK_SIZE <= len(buf):
        out.append(CHUNK.unpack(buf[pos:pos + 4])[0])
        pos += CHUNK_SIZE
    return out


class Harness:
    """起一套真实 epoll caster（临时库 + 随机端口），退出时完整回收。"""

    _KEEP = ('NTRIP_PORT', 'NTRIP_HOST', 'AUTH_MODE',
             'EXTERNAL_CASTER_ENABLED', 'IO_HANDSHAKE_TIMEOUT',
             'IO_AUTH_IN_THREADPOOL', 'IO_MODE', 'MOUNT_RECONNECT_GRACE')

    def __init__(self, grace, mount, user, password='mp12345'):
        self.grace = grace
        self.mount = mount
        self.user = user
        self.password = password
        self.cred = base64.b64encode(
            f'{user}:{password}'.encode()).decode()
        self.port = free_port()
        self._olds = {}
        self._caster = None
        self._thread = None

    def __enter__(self):
        from src import config
        from src import forwarder
        from src import ntrip_reactor
        from src.database import DatabaseManager

        self._olds = {k: getattr(config, k, None) for k in self._KEEP}
        config.NTRIP_PORT = self.port
        config.NTRIP_HOST = '127.0.0.1'
        config.AUTH_MODE = 'full'
        config.EXTERNAL_CASTER_ENABLED = False
        config.IO_HANDSHAKE_TIMEOUT = 10
        config.IO_AUTH_IN_THREADPOOL = True
        config.IO_MODE = 'epoll'
        config.MOUNT_RECONNECT_GRACE = self.grace

        dm = DatabaseManager()
        dm.init_database()
        dm.add_user(self.user, self.password)
        dm.add_mount(self.mount, self.password)

        forwarder.start_forwarder()
        self._caster = ntrip_reactor.EpollNTRIPCaster(dm)
        self._thread = threading.Thread(
            target=self._caster.start, daemon=True)
        self._thread.start()
        self.wait_port()
        return self

    def __exit__(self, *exc):
        from src import config
        from src import forwarder
        try:
            self._caster.stop()
        except Exception:
            pass
        if self._thread is not None:
            self._thread.join(timeout=8)
        try:
            forwarder.stop_forwarder()
        except Exception:
            pass
        for k, v in self._olds.items():
            if v is not None:
                setattr(config, k, v)
        return False

    def wait_port(self, timeout=8):
        end = time.time() + timeout
        while time.time() < end:
            try:
                socket.create_connection(
                    ('127.0.0.1', self.port), timeout=1).close()
                return True
            except OSError:
                time.sleep(0.05)
        return False

    def open_source(self):
        s = socket.create_connection(('127.0.0.1', self.port), timeout=5)
        s.sendall((f'SOURCE /{self.mount} HTTP/1.0\r\n'
                   f'Authorization: Basic {self.cred}\r\n'
                   f'User-Agent: grace-source\r\n\r\n').encode())
        s.settimeout(5)
        return s, s.recv(128)

    def open_client(self):
        s = socket.create_connection(('127.0.0.1', self.port), timeout=5)
        s.sendall((f'GET /{self.mount} HTTP/1.0\r\n'
                   f'Authorization: Basic {self.cred}\r\n'
                   f'User-Agent: grace-client\r\n\r\n').encode())
        s.settimeout(5)
        return s, s.recv(64)


def wait_mount_online(mount, timeout=3.0):
    from src import connection
    end = time.time() + timeout
    while time.time() < end:
        if connection.is_mount_online(mount):
            return True
        time.sleep(0.02)
    return False


def subscriber_counts(user, mount):
    from src import connection
    cm = connection.get_connection_manager()
    return (cm.get_user_connection_count(user),
            cm.mount_connection_count.get(mount, 0))


def test_config_default():
    print('\n[grace] 配置默认值')
    cp = configparser.ConfigParser()
    cp.read(os.path.join(ROOT, 'config.ini.example'))
    val = cp.getfloat('ntrip', 'mount_reconnect_grace', fallback=None)
    check('config.ini.example 里写了 mount_reconnect_grace', val is not None)
    check('默认值是 10.0 秒（覆盖首次 2s + 退避第一档 5s）',
          val == 10.0, str(val))

    from src import config
    check('config.MOUNT_RECONNECT_GRACE 已加载且为 float',
          isinstance(config.MOUNT_RECONNECT_GRACE, float),
          repr(config.MOUNT_RECONNECT_GRACE))
    check('默认值大于客户端首次重连间隔（2s）',
          config.MOUNT_RECONNECT_GRACE > 2.0,
          str(config.MOUNT_RECONNECT_GRACE))


def test_reconnect_within_grace():
    """核心：断开 2 秒后重连（2RTKserver 的真实节奏），订阅端无感。"""
    print('\n[grace] 断开 2 秒后重连：订阅者不踢、缓冲区复用')
    mount, user = 'GRACE', 'graceuser'

    with Harness(grace=10.0, mount=mount, user=user) as h:
        from src import connection, forwarder

        src1 = cli = src2 = None
        try:
            src1, line1 = h.open_source()
            check('源站 1 认证通过', line1.startswith(b'ICY 200 OK'),
                  repr(line1[:40]))
            check('挂载点上线', wait_mount_online(mount))

            cli, head = h.open_client()
            check('订阅端首包 ICY 200', head.startswith(b'ICY 200 OK'),
                  repr(head[:40]))

            src1.sendall(chunk(1))
            got = read_until(cli, CHUNK.pack(1))
            check('轮换前数据可通', CHUNK.pack(1) in got, f'{len(got)}B')

            buf_before = forwarder.get_forwarder().mount_buffers.get(mount)
            check('缓冲区已建立', buf_before is not None)

            # ---------- 模拟 2RTKserver 的 30 分钟轮换：主动 close ----------
            src1.close()
            src1 = None
            time.sleep(2.0)                     # 真实重连间隔

            check('宽限期内订阅者仍在（用户记账）',
                  subscriber_counts(user, mount)[0] == 1,
                  str(subscriber_counts(user, mount)))
            check('宽限期内挂载点订阅数未归零',
                  subscriber_counts(user, mount)[1] == 1,
                  str(subscriber_counts(user, mount)))
            check('宽限期内挂载点已离线（记录即时摘除，新订阅会 404 但老订阅保留）',
                  not connection.is_mount_online(mount))

            # ---------- 2 秒后源站重连 ----------
            src2, line2 = h.open_source()
            check('重连返回 ICY 200（没有被 503 挡掉）',
                  line2.startswith(b'ICY 200 OK'), repr(line2[:40]))
            check('重连后挂载点恢复在线', wait_mount_online(mount))

            check('订阅者未被踢（用户记账仍为 1）',
                  subscriber_counts(user, mount)[0] == 1,
                  str(subscriber_counts(user, mount)))
            check('订阅数未归零（_drop_mount_subscribers 未被触发）',
                  subscriber_counts(user, mount)[1] == 1,
                  str(subscriber_counts(user, mount)))

            buf_after = forwarder.get_forwarder().mount_buffers.get(mount)
            check('缓冲区是同一个对象（复用，没有重建）',
                  buf_after is not None and buf_after is buf_before,
                  f'{id(buf_before)} -> {id(buf_after)}')

            # ---------- 新源站的数据必须继续下发到老订阅 ----------
            for i in range(2, 5):
                src2.sendall(chunk(i))
                time.sleep(0.02)
            got = read_until(cli, CHUNK.pack(4))
            seqs = seqs_in(got)
            check('老订阅收到新源站的数据',
                  seqs[-1] == 4 if seqs else False, str(seqs[-5:]))
            check('序号无回退/无重复（不是两条源站交错写）',
                  seqs == sorted(set(seqs)), str(seqs))

        finally:
            for s in (src1, src2, cli):
                try:
                    if s is not None:
                        s.close()
                except OSError:
                    pass


def test_grace_expiry_kicks():
    """反向：宽限期压到 0.4 秒，等 2 秒再重连就来不及 —— 必须踢。"""
    print('\n[grace] 超过宽限期：订阅者被正常清理（该踢还踢）')
    mount, user = 'EXPIRY', 'expiryuser'

    with Harness(grace=0.4, mount=mount, user=user) as h:
        from src import connection, forwarder

        src1 = cli = src2 = None
        try:
            src1, line1 = h.open_source()
            check('源站认证通过', line1.startswith(b'ICY 200 OK'),
                  repr(line1[:40]))
            check('挂载点上线', wait_mount_online(mount))

            cli, head = h.open_client()
            check('订阅端首包 ICY 200', head.startswith(b'ICY 200 OK'),
                  repr(head[:40]))

            src1.sendall(chunk(1))
            got = read_until(cli, CHUNK.pack(1))
            check('断开前数据可通', CHUNK.pack(1) in got, f'{len(got)}B')

            buf_before = forwarder.get_forwarder().mount_buffers.get(mount)
            check('缓冲区已建立', buf_before is not None)

            src1.close()
            src1 = None
            # 0.4s 宽限 + 1s 定时器节流：等 1.6s 保证清理确实跑过一轮
            time.sleep(1.6)

            check('超过宽限期后用户记账归零',
                  subscriber_counts(user, mount)[0] == 0,
                  str(subscriber_counts(user, mount)))
            check('超过宽限期后挂载点订阅数归零',
                  subscriber_counts(user, mount)[1] == 0,
                  str(subscriber_counts(user, mount)))

            buf_after = forwarder.get_forwarder().mount_buffers.get(mount)
            check('超过宽限期后缓冲区被删除',
                  buf_after is None, repr(buf_after))

            cli.settimeout(2.0)
            try:
                tail = cli.recv(64)
            except socket.timeout:
                tail = b'<timeout>'
            except OSError:
                tail = b''
            check('订阅 socket 收到 EOF（连接真的被关）',
                  tail == b'', repr(tail))

            # 源站此时重连仍然可以进来（新订阅另说，但挂载点要能恢复）
            src2, line2 = h.open_source()
            check('宽限期过后源站仍能重连成功',
                  line2.startswith(b'ICY 200 OK'), repr(line2[:40]))
            check('挂载点重新上线', wait_mount_online(mount))

        finally:
            for s in (src1, src2, cli):
                try:
                    if s is not None:
                        s.close()
                except OSError:
                    pass


def main():
    print('=' * 60)
    print('MOUNT_RECONNECT_GRACE 验收')
    print('=' * 60)
    test_config_default()
    test_reconnect_within_grace()
    test_grace_expiry_kicks()
    print(f'\nPASS={PASSED} FAIL={FAILED}')
    return 0 if FAILED == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
