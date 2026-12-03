"""源表在浏览器与 NTRIP 客户端下的返回形态（验收脚本）。

为什么要有这个文件：`http://host:2101/` 一度在浏览器里返回一句
"This is an NTRIP Caster server." 的占位页——因为浏览器不带
`Ntrip-Version` 头，协议被判定成普通 `http`，dispatch 把它当成
"普通 HTTP GET" 而不是源表请求。NTRIP 客户端一直是好的，所以只有
用浏览器打开 2101 才看得出问题。

覆盖：
  1. 浏览器 GET /            → HTTP/1.1 200 + text/html，`<pre>` 内含源表
  2. 浏览器 GET /sourcetable → 同上
  3. NTRIP 2.0 客户端        → HTTP/1.1 200 + text/plain（不能是 HTML）
  4. NTRIP 1.0 客户端        → `SOURCETABLE 200 OK`
  5. 浏览器访问不存在的路径  → 404
  6. 订阅路径不受影响        → 200

跑法：
    python tests/test_sourcetable_browser.py           # epoll（默认）
    python tests/test_sourcetable_browser.py thread    # 线程池模式

两种模式的输出必须一致（G1 门禁的意图）。本脚本自带 `main()`，
pytest 只 import 不执行，收集到 0 条用例——与 tests/ 下其余验收脚本一致。
"""
import base64
import os
import socket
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
        print(f'  PASS  {name}')
    else:
        FAILED += 1
        print(f'  FAIL  {name}  {detail}')


def free_port():
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    port = s.getsockname()[1]
    s.close()
    return port


def request(port, raw, timeout=5):
    s = socket.create_connection(('127.0.0.1', port), timeout=timeout)
    s.sendall(raw)
    buf = b''
    while True:
        try:
            d = s.recv(65536)
        except socket.timeout:
            break
        if not d:
            break
        buf += d
    s.close()
    return buf


def split_head_body(resp):
    """返回 (状态行, 头部dict, body bytes)。"""
    idx = resp.find(b'\r\n\r\n')
    if idx < 0:
        return resp.split(b'\r\n')[0], {}, b''
    head = resp[:idx].decode('utf-8', 'replace')
    body = resp[idx + 4:]
    lines = head.split('\r\n')
    status = lines[0]
    headers = {}
    for line in lines[1:]:
        if ':' in line:
            k, v = line.split(':', 1)
            headers[k.strip().lower()] = v.strip()
    return status, headers, body


def main():
    tmpdir = tempfile.mkdtemp(prefix='ntrip_st_')
    os.environ['DATABASE_PATH'] = os.path.join(tmpdir, 'st.db')
    os.environ['LOG_DIR'] = os.path.join(tmpdir, 'logs')
    os.environ.setdefault('NTRIP_CONFIG_FILE',
                          os.path.join(ROOT, 'config.ini.example'))
    os.makedirs(os.path.join(tmpdir, 'logs'), exist_ok=True)

    from src import config
    from src import forwarder
    from src import ntrip_reactor
    from src import ntrip as ntrip_mod
    from src.database import DatabaseManager

    dm = DatabaseManager()
    dm.init_database()
    dm.add_user('stuser', 'mp12345')
    dm.add_mount('STTEST', 'mp12345')

    port = free_port()
    config.NTRIP_PORT = port
    config.NTRIP_HOST = '127.0.0.1'
    config.AUTH_MODE = 'full'
    config.EXTERNAL_CASTER_ENABLED = False
    config.IO_HANDSHAKE_TIMEOUT = 10

    forwarder.start_forwarder()
    io_mode = sys.argv[1] if len(sys.argv) > 1 else 'epoll'
    if io_mode == 'thread':
        caster = ntrip_mod.NTRIPCaster(dm)
    else:
        caster = ntrip_reactor.EpollNTRIPCaster(dm)
    print(f'io_mode = {io_mode}')
    threading.Thread(target=caster.start, daemon=True).start()

    end = time.time() + 8
    while time.time() < end:
        try:
            socket.create_connection(('127.0.0.1', port), timeout=1).close()
            break
        except OSError:
            time.sleep(0.05)

    browser_ua = (b'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                  b'AppleWebKit/537.36 (KHTML, like Gecko) '
                  b'Chrome/131.0.0.0 Safari/537.36')

    # 源表的 STR 行只列**在线**挂载点，先起一个源站把 STTEST 顶上线，
    # 否则只能看到 CAS + NET 两行（那是正常行为，不是 bug）。
    from src import connection as conn_mod
    cred = base64.b64encode(b'stuser:mp12345').decode()
    src = socket.create_connection(('127.0.0.1', port), timeout=5)
    src.sendall((f"SOURCE /STTEST HTTP/1.0\r\n"
                 f"Authorization: Basic {cred}\r\n"
                 f"User-Agent: verify-source\r\n\r\n").encode())
    src.settimeout(5)
    src_line = src.recv(128)
    print(f'\n[0] 源站上线: {src_line[:40]!r}')
    deadline = time.time() + 5
    while time.time() < deadline and not conn_mod.is_mount_online('STTEST'):
        time.sleep(0.02)
    check('挂载点 STTEST 已上线', conn_mod.is_mount_online('STTEST'))

    print('\n[1] 浏览器 GET /（Chrome UA，无 Ntrip-Version）')
    resp = request(port,
                   b'GET / HTTP/1.1\r\n'
                   b'Host: 127.0.0.1:' + str(port).encode() + b'\r\n'
                   b'User-Agent: ' + browser_ua + b'\r\n'
                   b'Accept: text/html,application/xhtml+xml,*/*;q=0.8\r\n'
                   b'Connection: keep-alive\r\n\r\n')
    status, headers, body = split_head_body(resp)
    check('状态行是 HTTP/1.1 200 OK', status.startswith('HTTP/1.1 200'), status)
    check('Content-Type 是 HTML',
          'text/html' in headers.get('content-type', ''),
          headers.get('content-type'))
    check('body 是 HTML 包装（含 <pre>）', b'<pre>' in body)
    check('body 含 CAS/NET/STR/ENDSOURCETABLE',
          all(x in body for x in (b'CAS;', b'NET;', b'STR;', b'ENDSOURCETABLE')))
    check('Content-Length 与实际 body 一致',
          int(headers.get('content-length', '-1')) == len(body),
          f"{headers.get('content-length')} vs {len(body)}")
    check('不再是占位欢迎页', b'This is an NTRIP Caster server' not in body)

    print('\n[2] 浏览器 GET /sourcetable')
    resp = request(port,
                   b'GET /sourcetable HTTP/1.1\r\n'
                   b'Host: 127.0.0.1:' + str(port).encode() + b'\r\n'
                   b'User-Agent: ' + browser_ua + b'\r\n'
                   b'Connection: keep-alive\r\n\r\n')
    status, headers, body = split_head_body(resp)
    check('/sourcetable 也返回源表',
          b'STR;' in body and b'ENDSOURCETABLE' in body, status)

    print('\n[3] NTRIP 2.0 客户端 GET /（带 Ntrip-Version）')
    resp = request(port,
                   b'GET / HTTP/1.1\r\n'
                   b'Host: 127.0.0.1:' + str(port).encode() + b'\r\n'
                   b'User-Agent: NTRIP RTKLIB/2.4.3\r\n'
                   b'Ntrip-Version: Ntrip/2.0\r\n'
                   b'Connection: close\r\n\r\n')
    status, headers, body = split_head_body(resp)
    check('状态行 HTTP/1.1 200 OK', status.startswith('HTTP/1.1 200'), status)
    check('Content-Type 是 text/plain',
          headers.get('content-type', '').startswith('text/plain'),
          headers.get('content-type'))
    check('不含 HTML 包装', b'<pre>' not in body and b'<html>' not in body)
    check('含 STR 行与 ENDSOURCETABLE',
          b'STR;' in body and b'ENDSOURCETABLE' in body)

    print('\n[4] NTRIP 1.0 客户端 GET /（HTTP/1.0，无 Host/Connection）')
    resp = request(port,
                   b'GET / HTTP/1.0\r\n'
                   b'User-Agent: NTRIP test\r\n\r\n')
    status, headers, body = split_head_body(resp)
    check('状态行是 SOURCETABLE 200 OK',
          status.startswith('SOURCETABLE 200'), status)
    check('含 STR 行', b'STR;' in body)

    print('\n[5] 浏览器访问不存在的路径')
    resp = request(port,
                   b'GET /no-such-path HTTP/1.1\r\n'
                   b'Host: 127.0.0.1:' + str(port).encode() + b'\r\n'
                   b'User-Agent: ' + browser_ua + b'\r\n'
                   b'Connection: keep-alive\r\n\r\n')
    status, headers, body = split_head_body(resp)
    check('返回 404', '404' in status, status)

    print('\n[6] 订阅仍可用（带认证 GET /STTEST）')
    resp = request(port,
                   b'GET /STTEST HTTP/1.1\r\n'
                   b'Host: 127.0.0.1:' + str(port).encode() + b'\r\n'
                   b'User-Agent: NTRIP RTKLIB/2.4.3\r\n'
                   b'Ntrip-Version: Ntrip/2.0\r\n'
                   b'Authorization: Basic ' + cred.encode() + b'\r\n'
                   b'Connection: keep-alive\r\n\r\n',
                   timeout=2)
    status, headers, body = split_head_body(resp)
    check('订阅返回 200（挂载点在线）', '200' in status, status)

    src.close()

    print(f'\nPASS={PASSED} FAIL={FAILED}')
    return 0 if FAILED == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
