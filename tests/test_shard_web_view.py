#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""S1.6 验收：分片模式下 Web 的"STR 表 / 挂载点明细 / 实时解析"不再是空白。

这三块原来的数据源都只有 master 进程内存（`ConnectionManager`），而分片后
master 没有数据面，于是：

* `/api/str-table` 返回空表 → 监控页整张 STR 表是空的；
* `/api/mounts/online` 没有 basic_info/statistics → 速率、字节数、订阅数全 0；
* 实时 RTCM 解析面板点开只有"解析中"，没有任何消息（字节流在 shard 里）。

本用例用**真进程**（2 shard + Web）验证修复结果：

1. 源站推合法 RTCM3（1005），shard 每秒把明细上报给 master；
2. master 的 `/api/str-table` 能看到这个挂载点的 STR 行；
3. `/api/mounts/online` 的 statistics 里有非零 data_rate / total_bytes；
4. 点开实时解析后，master 通过 TAP 拿到字节流，解析器真的解出了 1005
   （`/api/mount/<m>/realtime` 的 message_stats 非空）。

跑法：`python tests/test_shard_web_view.py`
"""
import base64
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

PASSED = 0
FAILED = 0
SHARDS = 2
MOUNT = 'VIEW'

# ---------------------------------------------------------------- RTCM3 构造
# 只造 1005（天线参考点 ECEF 坐标），因为它是"能被解析器认出来"的最小
# 合法消息：解析线程会把它反算成经纬度填进 location，这就是"字节流真的
# 从 shard 到了 master 并且被解出来"的硬证据。
ECEF = (-2178900, 4388700, 4069600)


def crc24q(data: bytes) -> int:
    crc = 0
    for byte in data:
        crc ^= byte << 16
        for _ in range(8):
            crc <<= 1
            if crc & 0x1000000:
                crc ^= 0x1864CFB
    return crc & 0xFFFFFF


class BitWriter:
    def __init__(self):
        self.bits = []

    def u(self, value, width):
        if value < 0:
            value += 1 << width
        for i in range(width - 1, -1, -1):
            self.bits.append((value >> i) & 1)

    def s(self, value, width):
        """补码有符号整数"""
        self.u(value & ((1 << width) - 1), width)

    def bytes(self):
        while len(self.bits) % 8:
            self.bits.append(0)
        out = bytearray()
        for i in range(0, len(self.bits), 8):
            byte = 0
            for bit in self.bits[i:i + 8]:
                byte = (byte << 1) | bit
            out.append(byte)
        return bytes(out)


def rtcm1005(station_id: int = 1234) -> bytes:
    w = BitWriter()
    w.u(1005, 12)                    # message number
    w.u(station_id, 12)              # station id
    w.u(0, 6)                        # ITRF realization year（0 = 未指定）
    w.u(1, 1)                        # GPS indicator
    w.u(1, 1)                        # GLONASS indicator
    w.u(1, 1)                        # Galileo indicator
    w.u(1, 1)                        # BeiDou indicator
    w.u(0, 1)                        # reference station indicator
    w.s(int(ECEF[0] / 0.0001), 38)   # ECEF-X
    w.u(0, 1)                        # reserved
    w.s(int(ECEF[1] / 0.0001), 38)   # ECEF-Y
    w.u(0, 1)                        # reserved
    w.s(int(ECEF[2] / 0.0001), 38)   # ECEF-Z
    payload = w.bytes()
    head = bytes([0xD3, (len(payload) >> 8) & 0x03, len(payload) & 0xFF])
    body = head + payload
    return body + crc24q(body).to_bytes(3, 'big')


def _absorb(jar, set_cookies):
    """把响应里的 Set-Cookie 合并进本地 jar。

    必须保存 `ntrip_cid`：服务端用这个 cookie 标识"谁在解析哪个站"，
    不保存的话每个请求都是一个新访客 —— 退订时 cid 对不上，
    订阅根本不会被释放（TAP_OFF 要等到 45 秒心跳超时才会发生）。
    """
    for c in set_cookies or []:
        pair = c.split(';')[0]
        if '=' in pair:
            k, v = pair.split('=', 1)
            jar[k] = v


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


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """登录成功是 302 + Set-Cookie。默认 opener 会自动跟到 `/`，
    跟完之后拿到的响应头里已经没有 Set-Cookie 了（测试第一版就栽在这）。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def http(url, data=None, cookie=None, headers=None, timeout=10, method=None):
    """极简 HTTP 客户端（避免依赖 requests）。返回 (status, body, set_cookies)"""
    req = urllib.request.Request(
        url, data=data, method=method or ('POST' if data else 'GET'))
    req.add_header('User-Agent', 'view-test')
    if headers:
        for k, v in headers.items():
            req.add_header(k, v)
    if cookie:
        req.add_header('Cookie', cookie)
    try:
        with _opener.open(req, timeout=timeout) as resp:
            body = resp.read()
            return resp.status, body, resp.headers.get_all('Set-Cookie') or []
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), exc.headers.get_all('Set-Cookie') or []


def main():
    # 这个用例验证的是"分片下 Web 不再空白"，前提是分片真的起来了。
    # Windows / macOS 上 NTRIP_SHARDS 会回落到单进程（没有 fork 与 AF_UNIX），
    # 此时 cluster_view 与 TAP 本就不存在，继续跑只会得到一堆假失败。
    if not (hasattr(os, 'fork') and hasattr(socket, 'AF_UNIX')):
        print('SKIP：分片只在 Linux 上启用，本平台回落单进程，跳过本用例')
        sys.exit(0)

    tmpdir = tempfile.mkdtemp(prefix='ntrip_view_e2e_')
    db_path = os.path.join(tmpdir, 'view.db')
    log_dir = os.path.join(tmpdir, 'logs')
    os.makedirs(log_dir, exist_ok=True)
    os.environ['DATABASE_PATH'] = db_path
    os.environ['LOG_DIR'] = log_dir

    from src.database import DatabaseManager
    dm = DatabaseManager()
    dm.init_database()
    dm.add_user('viewuser', 'vp12345')
    ok, msg = dm.add_mount(MOUNT, 'vp12345')
    check('测试挂载点已创建', ok, msg)

    port = free_port()
    web_port = free_port()

    cfg_src = os.path.join(ROOT, 'config.ini.example')
    cfg_dst = os.path.join(tmpdir, 'config.ini')
    with open(cfg_src, 'r', encoding='utf-8') as fh:
        text = fh.read()
    text = text.replace('mode = thread', 'mode = epoll')
    with open(cfg_dst, 'w', encoding='utf-8') as fh:
        fh.write(text)

    env = os.environ.copy()
    env.update({
        'DATABASE_PATH': db_path,
        'LOG_DIR': log_dir,
        'NTRIP_PORT': str(port),
        'WEB_PORT': str(web_port),
        'NTRIP_CONFIG_FILE': cfg_dst,
        'NTRIP_SHARDS': str(SHARDS),
        'NTRIP_SOURCE_PIN': '0',
        'NTRIP_IO_MODE': 'epoll',
        'WEB_ENABLED': '1',
        'LOG_LEVEL': 'INFO',
    })

    proc = subprocess.Popen(
        [sys.executable, os.path.join(ROOT, 'main.py')],
        env=env, cwd=ROOT,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    out_lines = []

    import threading

    def pump():
        for line in proc.stdout:
            out_lines.append(line.rstrip())

    threading.Thread(target=pump, daemon=True).start()

    base = f'http://127.0.0.1:{web_port}'
    cred = base64.b64encode(b'viewuser:vp12345').decode()

    def wait_tcp(p, timeout=25):
        end = time.time() + timeout
        while time.time() < end:
            if proc.poll() is not None:
                return False
            try:
                socket.create_connection(('127.0.0.1', p), timeout=1).close()
                return True
            except OSError:
                time.sleep(0.1)
        return False

    source = None
    sub = None
    stop_push = threading.Event()
    stop_recv = threading.Event()
    try:
        check('NTRIP 端口已监听', wait_tcp(port), '')
        check('Web 端口已监听', wait_tcp(web_port), '')

        # ---- 源站推合法 RTCM3 ----
        source = socket.create_connection(('127.0.0.1', port), timeout=5)
        source.sendall((f"SOURCE /{MOUNT} HTTP/1.0\r\n"
                        f"Authorization: Basic {cred}\r\n"
                        f"User-Agent: view-source\r\n\r\n").encode())
        source.settimeout(10)
        head = source.recv(128)
        check('源站握手成功（200）', b'200' in head, head[:60].decode('latin1'))

        frame = rtcm1005()

        def push():
            while not stop_push.is_set():
                try:
                    source.sendall(frame)
                except OSError:
                    return
                stop_push.wait(0.2)

        threading.Thread(target=push, daemon=True).start()

        # ---- 一个真实订阅端：在线用户明细要有东西可显示 ----
        # S3 之后 master 的用户表来自 shard 周期回传的连接快照，没有客户端
        # 连接时空表是"正确"的，所以必须真连一个订阅才验得出来。
        sub = socket.create_connection(('127.0.0.1', port), timeout=5)
        sub.sendall((f"GET /{MOUNT} HTTP/1.0\r\n"
                     f"Authorization: Basic {cred}\r\n"
                     f"User-Agent: RTK-RECEIVER\r\n\r\n").encode())
        sub.settimeout(10)
        sub_head = sub.recv(128)
        check('订阅端握手成功（200）', b'200' in sub_head,
              sub_head[:60].decode('latin1', 'replace'))

        def drain_sub():
            while not stop_recv.is_set():
                try:
                    if not sub.recv(4096):
                        return
                except (socket.timeout, OSError):
                    return

        threading.Thread(target=drain_sub, daemon=True).start()
        time.sleep(2.0)   # 让 shard 至少上报一轮明细

        # ---- 登录 Web ----
        form = urllib.parse.urlencode({'username': 'admin',
                                       'password': 'admin123'}).encode()
        jar = {}

        def cookie_header():
            return '; '.join(f'{k}={v}' for k, v in jar.items())

        status, _body, set_cookies = http(f'{base}/login', data=form)
        for c in set_cookies:
            pair = c.split(';')[0]
            if '=' in pair:
                k, v = pair.split('=', 1)
                jar[k] = v
        cookie = cookie_header()
        check('管理员登录成功', status in (200, 302) and jar.get('session'),
              f'{status} {cookie[:60]}')

        # ---- 1. STR 表 ----
        time.sleep(1.5)
        status, body, _sc = http(f'{base}/api/str-table', cookie=cookie_header())
        _absorb(jar, _sc)
        try:
            payload = json.loads(body)
        except Exception:
            payload = {}
        local = (payload.get('local_str_data') or {})
        check('/api/str-table 能返回数据', status == 200 and payload.get('success'),
              f'{status} {str(body)[:120]}')
        check('STR 表里有这个挂载点（分片下不再空白）', MOUNT in local,
              str(list(local)))
        check('STR 行内容是本机生成的',
              (local.get(MOUNT) or '').startswith(f'STR;{MOUNT};'),
              str(local.get(MOUNT))[:80])

        # ---- 2. 在线挂载点明细 ----
        status, body, _sc = http(f'{base}/api/mounts/online', cookie=cookie_header())
        _absorb(jar, _sc)
        try:
            detailed = json.loads(body)
        except Exception:
            detailed = {}
        info = (detailed.get('online_mounts') or {}).get(MOUNT) or {}
        stats = info.get('statistics') or {}
        check('/api/mounts/online 有该挂载点', bool(info),
              str(list(detailed.get('online_mounts') or {})))
        check('明细里有源站 IP',
              (info.get('basic_info') or {}).get('ip_address') == '127.0.0.1',
              str((info.get('basic_info') or {}).get('ip_address')))
        check('速率非零（数据确实在推进）', (stats.get('data_rate') or 0) > 0,
              str(stats))
        check('累计字节非零', (stats.get('total_bytes') or 0) > 0, str(stats))
        check('str_data 随明细一起上报', bool(info.get('str_data')),
              str(info.get('str_data'))[:60])

        # ---- 3. 系统统计（旧口径回归：不能因为这次改动又变 0）----
        status, body, _sc = http(f'{base}/api/system/stats', cookie=cookie_header())
        _absorb(jar, _sc)
        try:
            sysstats = json.loads(body)
        except Exception:
            sysstats = {}
        counts = sysstats.get('counts') or {}
        check('counts.mounts 仍为 1', counts.get('mounts') == 1, str(counts))
        cv = sysstats.get('cluster_view')
        print(f'       cluster_view={cv}')
        check('master 的明细视图有 shard 在上报',
              bool(cv) and cv.get('shards_reporting', 0) >= 1, str(cv))
        check('明细视图里有挂载点', bool(cv) and cv.get('mounts', 0) == 1, str(cv))

        # ---- 4. 实时解析：TAP 是否真的把字节流转到了 master ----
        status, body, _sc = http(
            f'{base}/api/mount/{MOUNT}/rtcm-parse/start', data=b'{}',
            cookie=cookie_header(), headers={'Content-Type': 'application/json'})
        _absorb(jar, _sc)
        check('订阅实时解析成功', status == 200, f'{status} {body[:120]}')

        # 解析线程要 5 秒统计预热，TAP 对齐本身还有 1 秒延迟，给足余量。
        # 判据用 `total_messages` / `lat`：`message_types_str` 只在 10 秒周期
        # 才重算，用它会导致前 10 秒恒定是 'N/A'（第一版就这么误判过）。
        parsed = None
        for _ in range(14):
            time.sleep(1.0)
            _s, body, _sc = http(f'{base}/api/mount/{MOUNT}/realtime',
                                 cookie=cookie_header())
            _absorb(jar, _sc)
            try:
                parsed = json.loads(body)
            except Exception:
                continue
            if (parsed or {}).get('total_messages'):
                break
        parsed = parsed or {}
        check('master 收到并解析出 RTCM 消息（TAP 通了）',
              (parsed.get('total_messages') or 0) > 0, str(parsed)[:220])
        check('1005 解出了位置（经纬度非空）',
              parsed.get('lat') is not None and parsed.get('lon') is not None,
              f"lat={parsed.get('lat')} lon={parsed.get('lon')}")
        check('解析结果里带基准站 ID（DF003）',
              parsed.get('station_id') is not None or parsed.get('id') is not None,
              f"station_id={parsed.get('station_id')}")

        # ---- 4b. 在线用户明细（S3 跨进程连接表）----
        # 快照默认 5 秒一轮，等两轮再断言：一轮可能正好卡在"刚发出请求"的瞬间。
        conn_payload = {}
        user_payload = {}
        for _ in range(10):
            time.sleep(1.0)
            _s, body, _sc = http(f'{base}/api/connections', cookie=cookie_header())
            _absorb(jar, _sc)
            try:
                conn_payload = json.loads(body)
            except Exception:
                conn_payload = {}
            if (conn_payload.get('count') or 0) > 0:
                break
        check('/api/connections 在分片下有数据（不再是空白页）',
              (conn_payload.get('count') or 0) >= 1, str(conn_payload)[:160])
        conns = (conn_payload.get('users') or {}).get('viewuser') or []
        check('明细里能看到订阅账号的连接', bool(conns), str(conn_payload)[:160])
        if conns:
            check('明细带挂载点与来源 IP',
                  conns[0].get('mount_name') == MOUNT
                  and conns[0].get('ip_address') == '127.0.0.1',
                  str(conns[0])[:140])
            check('明细带排查用的 short_id / idle_seconds',
                  bool(conns[0].get('short_id'))
                  and conns[0].get('idle_seconds') is not None,
                  str(sorted(conns[0])))

        status, body, _sc = http(f'{base}/api/users', cookie=cookie_header())
        _absorb(jar, _sc)
        try:
            user_payload = json.loads(body)
        except Exception:
            user_payload = []
        row = next((u for u in (user_payload or [])
                    if u.get('username') == 'viewuser'), {})
        check('/api/users 里这个账号显示在线且连接数正确',
              row.get('online') is True and (row.get('connection_count') or 0) >= 1,
              str(row)[:160])

        # ---- 4c. 改口令必须踢掉旧会话（分片下走 USER_KICK 广播）----
        _s, body, _sc = http(
            f'{base}/api/users/viewuser',
            data=json.dumps({'password': 'vp12345'}).encode(),
            cookie=cookie_header(),
            headers={'Content-Type': 'application/json'}, method='PUT')
        check('改口令接口成功（PUT /api/users/<name>）', _s == 200,
              f'{_s} {body[:120]}')
        # 真正的踢人验证：订阅端必须被服务端断开（recv 返回空 / 连接错误）
        gone = False
        for _ in range(20):
            time.sleep(0.5)
            try:
                if not sub.recv(4096):
                    gone = True
                    break
            except socket.timeout:
                continue
            except OSError:
                gone = True
                break
        check('改口令后旧订阅被断开（分片下踢人不再是 no-op）', gone,
              '订阅端仍然可读')

        # ---- 5. 停解析后 TAP 必须收回（否则 master 一直在抄字节）----
        http(f'{base}/api/mount/rtcm-parse/stop', data=b'{}',
             cookie=cookie_header(),
             headers={'Content-Type': 'application/json'})
        # 退订后解析线程不是立刻停：注册表留 GRACE_SECONDS(5s) 宽限期，
        # 避免用户来回切站时反复重建线程；巡检周期还有 2s；master 再 1s
        # 对齐一次。所以轮询到 12 秒（定长 sleep 会卡在边界上误判）。
        log_path = os.path.join(log_dir, 'main.log')
        log_text = ''
        for _ in range(48):      # 最长 24s：实测从退订到 TAP_OFF 约 14s
            time.sleep(0.5)
            try:
                with open(log_path, encoding='utf-8', errors='replace') as fh:
                    log_text = fh.read()
            except OSError:
                continue
            if '停止回传' in log_text:
                break
        check('停止解析后下发 TAP_OFF（master 停止抄字节）',
              '停止回传' in log_text,
              [l for l in log_text.splitlines() if '回传' in l][-3:])

    finally:
        stop_push.set()
        stop_recv.set()
        for sock in (source, sub):
            try:
                if sock is not None:
                    sock.close()
            except OSError:
                pass
        proc.send_signal(subprocess.signal.SIGTERM)
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)

    print()
    print(f'通过 {PASSED} 项，失败 {FAILED} 项')
    if FAILED:
        print('--- 解析相关日志 ---')
        try:
            for name in sorted(os.listdir(log_dir)):
                if not name.endswith('.log'):
                    continue
                path = os.path.join(log_dir, name)
                with open(path, encoding='utf-8', errors='replace') as fh:
                    lines = fh.readlines()
                if name.startswith('errors'):
                    hits = [l.rstrip() for l in lines[-10:]]
                else:
                    hits = [l.rstrip() for l in lines
                            if any(k in l for k in ('解析', 'parser', '回传', 'TAP',
                                                    'tap', 'shard', 'ERROR', 'WARNING'))]
                if hits:
                    print(f'[{name}]')
                    for line in hits[-12:]:
                        print('   ', line)
        except OSError as exc:
            print('读日志失败:', exc)
        shutil.rmtree(tmpdir, ignore_errors=True)
    else:
        shutil.rmtree(tmpdir, ignore_errors=True)
    sys.exit(0 if FAILED == 0 else 1)


if __name__ == '__main__':
    main()
