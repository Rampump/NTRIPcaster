"""W2 读侧验收：握手状态机 / 源站 / 下载 / sourcetable / 超时 / 踢人。

## 为什么用假的 connection + forwarder

真机压测（G-A：1000×10min）跑在 Linux 上，本文件的职责是先把**状态机**
钉死：分片握手、尾随首帧、超长头、`\n\n` 不完成、sourcetable 字节、
401/404 分支、GGA 半行、踢人后的 fd 回收。

这些用例只关心 reactor 自己的逻辑，所以把 `connection` 与 `forwarder`
换成内存假件：不碰 SQLite、不启发送线程，跑起来是毫秒级。
"""
import os
import socket
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src import config
from src import connection
from src import forwarder
from src import ntrip_reactor
from src import ntrip_response
from src.ntrip_reactor import EpollNTRIPCaster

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


def wait_port(port, timeout=8.0):
    end = time.time() + timeout
    while time.time() < end:
        try:
            socket.create_connection(('127.0.0.1', port), timeout=1).close()
            return True
        except OSError:
            time.sleep(0.05)
    return False


class FakeDB:
    def __init__(self, mounts=('M1',), upload_ok=True, download_ok=True):
        self.mounts = set(mounts)
        self.upload_ok = upload_ok
        self.download_ok = download_ok

    def check_mount_exists_in_db(self, mount):
        return mount in self.mounts

    def verify_mount_and_user(self, mount, username, password,
                              mount_password=None, protocol_version='1.0'):
        if mount not in self.mounts:
            return False, 'mount not found'
        return (True, 'ok') if self.upload_ok else (False, 'bad password')

    def verify_download_user(self, mount, username, password):
        if mount not in self.mounts:
            return False, 'mount not found'
        return (True, 'ok') if self.download_ok else (False, 'bad password')


class FakeConnMgr:
    def __init__(self):
        self.online = {}

    def cleanup_zombie_connections(self):
        pass

    def force_refresh_connections(self):
        pass

    def is_mount_online(self, mount):
        return mount in self.online

    def get_mount_info(self, mount):
        return self.online.get(mount)

    def remove_mount_connection(self, mount, reason='', owner=None):
        self.online.pop(mount, None)
        return True

    def add_mount_connection(self, mount, ip, ua='', version='1.0', sock=None,
                             replace_existing=False):
        self.online[mount] = {'ip_address': ip, 'mount': mount}
        return True, 'added'

    def try_reserve_slot(self, username, mount_name=None, ip_address='',
                         user_agent='', protocol_version='1.0',
                         client_socket=None, limit=None, connection_id=None,
                         ip_limit=None):
        return True, None, f'cid-{username}-{mount_name}'


class Harness:
    def __init__(self):
        self.conn_mgr = FakeConnMgr()
        self.uploaded = []      # [(mount, bytes)]
        self.clients = []       # [dict]
        self.removed = []
        self.sourcetable_calls = 0
        self._patch()

    def _patch(self):
        conn = self.conn_mgr
        self._orig = {
            'get_connection_manager': connection.get_connection_manager,
            'is_mount_online': connection.is_mount_online,
            'remove_mount_connection': connection.remove_mount_connection,
            'try_reserve_slot': connection.try_reserve_slot,
            'generate_mount_list': connection.generate_mount_list,
            'add_client': forwarder.add_client,
            'upload_data': forwarder.upload_data,
            'remove_client': forwarder.remove_client,
            'get_forwarder': forwarder.get_forwarder,
        }
        connection.get_connection_manager = lambda: conn
        connection.is_mount_online = conn.is_mount_online
        connection.remove_mount_connection = conn.remove_mount_connection
        connection.try_reserve_slot = conn.try_reserve_slot
        connection.generate_mount_list = lambda: [
            'STR;M1;127.0.0.1;2101;RTCM 3.2;1005(1),1077(1);2;GPS;FAKE;CHN;0;0;'
            'http://localhost;none;B;N;0;']
        forwarder.add_client = self._fake_add_client
        forwarder.upload_data = self._fake_upload
        forwarder.remove_client = self._fake_remove
        forwarder.get_forwarder = lambda: self

    def restore(self):
        for name, orig in self._orig.items():
            setattr({'get_connection_manager': connection,
                     'is_mount_online': connection,
                     'remove_mount_connection': connection,
                     'try_reserve_slot': connection,
                     'generate_mount_list': connection,
                     'add_client': forwarder,
                     'upload_data': forwarder,
                     'remove_client': forwarder,
                     'get_forwarder': forwarder}[name], name, orig)

    # ---- forwarder 假件 ----
    def _fake_add_client(self, client_socket, user, mount, agent, addr,
                         protocol_version, connection_id=None, initial_data=None):
        info = {
            'socket': client_socket, 'user': user, 'mount': mount,
            'connection_id': connection_id, 'closed': False,
            'initial_data': initial_data,
        }
        self.clients.append(info)
        return info

    def _fake_upload(self, mount, data):
        self.uploaded.append((mount, bytes(data)))

    def _fake_remove(self, client_info):
        self.removed.append(client_info)
        return True

    # 给 reactor 的延迟清理用
    @property
    def mount_buffers(self):
        return {}


def read_until(sock, timeout=3.0, limit=65536):
    """读到 EOF 或超时，返回累计字节。"""
    sock.settimeout(timeout)
    out = b''
    while len(out) < limit:
        try:
            chunk = sock.recv(4096)
        except socket.timeout:
            break
        except (ConnectionResetError, ConnectionAbortedError):
            break
        if not chunk:
            break
        out += chunk
    return out


def run():
    port = free_port()
    olds = {k: getattr(config, k) for k in
            ('NTRIP_PORT', 'NTRIP_HOST', 'AUTH_MODE', 'IO_HANDSHAKE_TIMEOUT',
             'IO_SOURCE_IDLE_TIMEOUT', 'IO_CLIENT_IDLE_TIMEOUT',
             'EXTERNAL_CASTER_ENABLED', 'EXTERNAL_GGA_FORWARD')}
    config.NTRIP_PORT = port
    config.NTRIP_HOST = '127.0.0.1'
    config.AUTH_MODE = 'full'
    config.IO_HANDSHAKE_TIMEOUT = 30
    config.EXTERNAL_CASTER_ENABLED = False
    config.EXTERNAL_GGA_FORWARD = True

    h = Harness()
    db = FakeDB()
    caster = EpollNTRIPCaster(db)
    t = threading.Thread(target=caster.start, daemon=True)
    t.start()

    def conn():
        s = socket.create_connection(('127.0.0.1', port), timeout=3)
        s.settimeout(3)
        return s

    try:
        check('reactor 起监听', wait_port(port))

        # ---------- 1. 分 3 段到达的握手 ----------
        s = conn()
        head = (b"SOURCE /M1 HTTP/1.0\r\n"
                b"Authorization: Basic c291cmNlOnB3\r\n"
                b"User-Agent: test\r\n\r\n")
        s.sendall(head[:10]); time.sleep(0.05)
        s.sendall(head[10:40]); time.sleep(0.05)
        s.sendall(head[40:])
        resp = read_until(s, timeout=1.0)
        check('分片握手成功（返回 ICY 200）', resp.startswith(b'ICY 200 OK'), repr(resp[:40]))
        # 必须在 close **之前**断言登记：close() 会把 FIN 交给 reactor，
        # 而 close 时 GIL 会让出去，reactor 常常在下一行之前就把挂载点摘掉了
        # （实测 20 次复现 3 次，特征是 at200=True / after_close=False）。
        # "关闭后仍登记"等价于断言"另一个线程跑得比我慢"，不是有效断言。
        check('源站已登记挂载点', 'M1' in h.conn_mgr.online,
              str(h.conn_mgr.online))
        s.close()

        # ---------- 2. 头 + 首帧同包 ----------
        h.uploaded.clear()
        s = conn()
        s.sendall(b"SOURCE /M1 HTTP/1.0\r\n"
                  b"Authorization: Basic c291cmNlOnB3\r\n\r\n"
                  b"\xd3\x00\x02FIRSTFRAME")
        read_until(s, timeout=0.8)
        s.close()
        joined = b''.join(d for _, d in h.uploaded)
        check('尾随首帧未丢（头后字节进入数据通道）',
              b'FIRSTFRAME' in joined, repr(joined[:40]))

        # ---------- 3. 超长头 ----------
        s = conn()
        s.sendall(b"GET /" + b"A" * 20000)
        resp = read_until(s, timeout=1.5)
        s.close()
        check('超长头返回 400 并关闭', b'400' in resp, repr(resp[:60]))

        # ---------- 4. 空请求 ----------
        s = conn()
        s.sendall(b"\r\n\r\n")
        resp = read_until(s, timeout=1.5)
        s.close()
        check('空请求返回 400', b'400' in resp, repr(resp[:60]))

        # ---------- 5. \n\n 不算握手完成 ----------
        s = conn()
        s.sendall(b"GET /M1 HTTP/1.0\n\n")
        s.settimeout(0.6)
        got = b''
        try:
            got = s.recv(1024)
        except socket.timeout:
            pass
        s.close()
        check(r'\n\n 不判为握手完成（不立即响应）', got == b'', repr(got[:40]))

        # ---------- 6. sourcetable ----------
        s = conn()
        s.sendall(b"GET / HTTP/1.0\r\nUser-Agent: test\r\n\r\n")
        resp = read_until(s, timeout=2.0)
        s.close()
        check('sourcetable 首行正确', resp.startswith(b'SOURCETABLE 200 OK'),
              repr(resp[:40]))
        check('sourcetable 含 CAS/NET/STR/ENDSOURCETABLE',
              all(x in resp for x in (b'CAS;', b'NET;', b'STR;', b'ENDSOURCETABLE')))
        head, body = resp.split(b'\r\n\r\n', 1)
        content_length = next(
            int(line.split(b':', 1)[1]) for line in head.split(b'\r\n')
            if line.lower().startswith(b'content-length:'))
        check('sourcetable 尾部属于 Content-Length 响应体',
              content_length == len(body) and body.endswith(b'ENDSOURCETABLE\r\n'),
              f'Content-Length={content_length}, body={len(body)}, tail={body[-40:]!r}')

        content20 = 'CAS;test\r\nNET;test\r\nSTR;M1;test\r\n'
        resp20 = ntrip_response.sourcetable('2.0', content20)
        head20, body20 = resp20.split(b'\r\n\r\n', 1)
        content_length20 = next(
            int(line.split(b':', 1)[1]) for line in head20.split(b'\r\n')
            if line.lower().startswith(b'content-length:'))
        check('NTRIP 2.0 SOURCETABLE 尾部属于 Content-Length 响应体',
              content_length20 == len(body20)
              and body20.endswith(b'ENDSOURCETABLE\r\n'),
              f'Content-Length={content_length20}, body={len(body20)}, '
              f'tail={body20[-40:]!r}')

        # ---------- 7. 下载未认证 → 401 ----------
        # 前两个用例的源站连接已关闭，这里手动把 M1 置为在线（订阅需要可用挂载点）
        h.conn_mgr.online['M1'] = {'ip_address': '10.0.0.9', 'mount': 'M1'}
        s = conn()
        s.sendall(b"GET /M1 HTTP/1.0\r\nUser-Agent: test\r\n\r\n")
        resp = read_until(s, timeout=2.0)
        s.close()
        check('full 模式无凭据 → 401', b'401' in resp, repr(resp[:40]))

        # ---------- 8. upload_only → 200，且响应是 forwarder 首包 ----------
        config.AUTH_MODE = 'upload_only'
        h.clients.clear()
        s = conn()
        s.sendall(b"GET /M1 HTTP/1.0\r\nUser-Agent: test\r\n\r\n")
        s.settimeout(0.6)
        try:
            s.recv(1024)
        except socket.timeout:
            pass
        s.close()
        check('upload_only 已登记客户端', len(h.clients) == 1, str(len(h.clients)))
        if h.clients:
            first = h.clients[0].get('initial_data') or b''
            check('200 响应作为首包交给 forwarder',
                  first.startswith(b'ICY 200 OK'), repr(first[:40]))
            check('匿名用户名为占位符',
                  h.clients[0]['user'] == config.ANONYMOUS_DOWNLOAD_USERNAME,
                  h.clients[0]['user'])
        config.AUTH_MODE = 'full'

        # ---------- 9. 踢人 ----------
        config.AUTH_MODE = 'upload_only'
        h.clients.clear()
        socks = []
        for _ in range(5):
            s = conn()
            s.sendall(b"GET /M1 HTTP/1.0\r\nUser-Agent: test\r\n\r\n")
            socks.append(s)
        deadline = time.time() + 3
        while time.time() < deadline and len(h.clients) < 5:
            time.sleep(0.05)
        before = caster.active_connections
        caster.kick_user(config.ANONYMOUS_DOWNLOAD_USERNAME)
        deadline = time.time() + 3
        while time.time() < deadline and caster.active_connections >= before:
            time.sleep(0.05)
        check('踢人后连接数下降', caster.active_connections < before,
              f'{before} -> {caster.active_connections}')
        closed = 0
        for s in socks:
            s.settimeout(2)
            try:
                while True:
                    if s.recv(1024) == b'':
                        closed += 1
                        break
            except (ConnectionResetError, ConnectionAbortedError):
                closed += 1
            except socket.timeout:
                break
            finally:
                pass
        for s in socks:
            try:
                s.close()
            except OSError:
                pass
        check('被踢连接读到 EOF', closed >= 4, f'{closed}/5')
        config.AUTH_MODE = 'full'

        # ---------- 10. GGA 半行不丢 ----------
        fed = []
        import src.external_caster as ext_mod
        orig_get = ext_mod.get_manager

        class FakeExt:
            def feed_gga(self, mount, holder, data):
                fed.append(bytes(data))

        ext_mod.get_manager = lambda: FakeExt()
        try:
            sess = ntrip_reactor.Session(sock=None, addr=('1.2.3.4', 0), fd=-1)
            sess.mount = 'M1'
            sess.ext_holder = 'ntrip:cid'
            caster._feed_gga(sess, b'$GPGGA,1,2,3')
            check('GGA 半行不喂给 relay', len(fed) == 0, str(fed))
            caster._feed_gga(sess, b',4*00\r\n$GPGGA,5')
            check('GGA 凑齐一行才喂', len(fed) == 1 and fed[0].endswith(b'\r\n'),
                  str(fed))
            check('GGA 剩余半行保留', bytes(sess.gga_buf) == b'$GPGGA,5',
                  str(bytes(sess.gga_buf)))
        finally:
            ext_mod.get_manager = orig_get

        # ---------- 11. 握手超时 ----------
        config.IO_HANDSHAKE_TIMEOUT = 1
        s = conn()
        s.settimeout(6)
        got = b''
        start = time.time()
        while True:
            try:
                chunk = s.recv(1024)
            except socket.timeout:
                break
            if not chunk:
                break
            got += chunk
        elapsed = time.time() - start
        s.close()
        check('握手超时被断开（1s 量级）', elapsed < 5, f'{elapsed:.1f}s')
        check('握手超时回 408', b'408' in got, repr(got[:40]))

    finally:
        try:
            caster.stop()
        except Exception:
            pass
        t.join(timeout=8)
        h.restore()
        for k, v in olds.items():
            setattr(config, k, v)

    print('\n' + '=' * 56)
    print(f'PASS={PASSED} FAIL={FAILED}')
    print('=' * 56)
    return 0 if FAILED == 0 else 1


if __name__ == '__main__':
    sys.exit(run())
