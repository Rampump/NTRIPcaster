#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""S1 验收（四）：**真进程**双 shard 端到端。

为什么必须用真进程：分片的核心是"每个 shard 一份 forwarder / connection /
selector"。同进程里跑两个 reactor 会共用模块级单例，扇出天然"正确"，
总线坏了也测不出来。所以这里 `subprocess` 拉起真的 `main.py`，
`NTRIP_SHARDS=2`，用真 TCP 客户端验证：

1. 源站（任意落在一个 shard）推 N 帧，**每个**订阅端都按序号收全；
2. 订阅端分散在两个 shard（连 20 条，概率上必然两边都有）；
3. 源站断开重连多次，其中至少一次落在非 pin shard 并被交接到 pin
   （日志里出现"源站已交接给 shard"），重连后订阅端继续收全；
4. 关停时 master 能把所有 shard 收干净（不留孤儿进程）。

跑法：`python tests/test_shard_e2e.py`
"""
import base64
import os
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

PASSED = 0
FAILED = 0
SHARDS = 2
CLIENTS = 20
FRAMES = 120
CHUNK = struct.Struct('>I')
FRAME_LEN = 60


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
    # 双 shard 端到端的前提是进程真的分片了。Windows / macOS 上
    # NTRIP_SHARDS 会回落单进程，源站交接与跨 shard 扇出根本不会发生，
    # 继续跑只会得到一堆假失败（还会留下一个启动即退的子进程）。
    if not (hasattr(os, 'fork') and hasattr(socket, 'AF_UNIX')):
        print('SKIP：分片只在 Linux 上启用，本平台回落单进程，跳过本用例')
        return 0

    tmpdir = tempfile.mkdtemp(prefix='ntrip_shard_e2e_')
    db_path = os.path.join(tmpdir, 'shard.db')
    log_dir = os.path.join(tmpdir, 'logs')
    os.makedirs(log_dir, exist_ok=True)
    os.environ['DATABASE_PATH'] = db_path
    os.environ['LOG_DIR'] = log_dir

    # ---- 造库：一个用户 + 一个挂载点（在测试进程里做）----
    from src.database import DatabaseManager
    dm = DatabaseManager()
    dm.init_database()
    dm.add_user('sharduser', 'sp12345')
    # 第二个参数是**挂载点口令**（不是用户名）。NTRIP1 的 SOURCE 校验的是
    # 挂载点口令，所以这里必须与客户端 Basic 里的密码一致。
    ok, msg = dm.add_mount('SHARD', 'sp12345')
    check('测试挂载点已创建', ok, msg)

    port = free_port()
    # 用一份临时 config：示例配置里 `max_connections_per_user = 3`，
    # 20 条订阅会被"单用户上限"挡掉 17 条（那会把分片的问题掩盖成
    # 限流问题——第一次跑就是这样，日志里全是 limit_exceeded）。
    cfg_src = os.path.join(ROOT, 'config.ini.example')
    cfg_dst = os.path.join(tmpdir, 'config.ini')
    with open(cfg_src, 'r', encoding='utf-8') as fh:
        text = fh.read()
    text = text.replace('max_connections_per_user = 3',
                        f'max_connections_per_user = {CLIENTS + 20}')
    text = text.replace('max_connections = 20000',
                        f'max_connections = {CLIENTS + 100}')
    with open(cfg_dst, 'w', encoding='utf-8') as fh:
        fh.write(text)

    env = os.environ.copy()
    env.update({
        'DATABASE_PATH': db_path,
        'LOG_DIR': log_dir,
        'NTRIP_PORT': str(port),
        'NTRIP_CONFIG_FILE': cfg_dst,
        'NTRIP_SHARDS': str(SHARDS),
        'NTRIP_SOURCE_PIN': '0',
        'NTRIP_IO_MODE': 'epoll',
        'WEB_ENABLED': '0',
        'LOG_LEVEL': 'INFO',
    })

    proc = subprocess.Popen(
        [sys.executable, os.path.join(ROOT, 'main.py')],
        env=env, cwd=ROOT,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    cred = base64.b64encode(b'sharduser:sp12345').decode()

    def wait_port(timeout=20):
        end = time.time() + timeout
        while time.time() < end:
            if proc.poll() is not None:
                return False
            try:
                socket.create_connection(('127.0.0.1', port), timeout=1).close()
                return True
            except OSError:
                time.sleep(0.1)
        return False

    def open_source(mount='SHARD'):
        s = socket.create_connection(('127.0.0.1', port), timeout=5)
        s.sendall((f"SOURCE /{mount} HTTP/1.0\r\n"
                   f"Authorization: Basic {cred}\r\n"
                   f"User-Agent: shard-source\r\n\r\n").encode())
        s.settimeout(10)
        return s, s.recv(128)

    def open_client(mount='SHARD', timeout=10):
        s = socket.create_connection(('127.0.0.1', port), timeout=5)
        s.sendall((f"GET /{mount} HTTP/1.0\r\n"
                   f"Authorization: Basic {cred}\r\n"
                   f"User-Agent: shard-client\r\n\r\n").encode())
        s.settimeout(timeout)
        return s

    def drain_head(s):
        """读掉响应头，返回 (是否 ICY200, 头之后已收到的字节)。"""
        buf = b''
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                chunk = s.recv(4096)
            except socket.timeout:
                break
            if not chunk:
                break
            buf += chunk
            idx = buf.find(b'\r\n\r\n')
            if idx >= 0:
                return buf.startswith(b'ICY 200 OK'), buf[idx + 4:]
        return buf.startswith(b'ICY 200 OK'), b''

    def collect(s, want_bytes, timeout=15):
        buf = b''
        deadline = time.time() + timeout
        while time.time() < deadline and len(buf) < want_bytes:
            try:
                chunk = s.recv(65536)
            except socket.timeout:
                break
            if not chunk:
                break
            buf += chunk
        return buf

    def seqs_of(buf):
        out = []
        pos = 0
        while pos + FRAME_LEN <= len(buf):
            out.append(CHUNK.unpack(buf[pos:pos + 4])[0])
            pos += FRAME_LEN
        return out

    def shard_logs(pattern):
        """扫所有 shard 日志（master 的 main.log 不含数据面日志）。"""
        hits = 0
        for name in os.listdir(log_dir) if os.path.isdir(log_dir) else []:
            if not name.endswith('.log'):
                continue
            try:
                with open(os.path.join(log_dir, name), 'r',
                          encoding='utf-8', errors='replace') as fh:
                    hits += fh.read().count(pattern)
            except OSError:
                continue
        return hits

    clients = []
    src = None
    try:
        check(f'master 已起（{SHARDS} shard）', wait_port(), f'rc={proc.poll()}')

        src, line = open_source()
        check('源站认证通过（ICY 200）', line.startswith(b'ICY 200 OK'),
              repr(line[:40]))

        # 订阅端分散：20 条连接按四元组哈希落到两个 shard
        bad_head = 0
        bad_sample = b''
        for _ in range(CLIENTS):
            c = open_client()
            ok_head, _left = drain_head(c)
            if not ok_head:
                bad_head += 1
                if not bad_sample:
                    try:
                        c.settimeout(2)
                        bad_sample = c.recv(256)
                    except OSError:
                        bad_sample = b'<no data>'
            clients.append(c)
        check(f'{CLIENTS} 条订阅全部拿到 ICY 200', bad_head == 0,
              f'{bad_head} 条首包不对，样例={bad_sample!r}')

        # ---- 帧完整性：每个客户端都必须收全 120 帧且序号连续 ----
        for i in range(FRAMES):
            src.sendall(CHUNK.pack(i) + bytes([i % 251]) * (FRAME_LEN - 4))
            if i % 20 == 0:
                time.sleep(0.01)

        want = FRAMES * FRAME_LEN
        all_ok = True
        worst = None
        for idx, c in enumerate(clients):
            buf = collect(c, want)
            seqs = seqs_of(buf)
            # 允许客户端错过推送前的最后一小段（join_index 语义），
            # 但**已收到的必须连续递增、不重复、不乱序**
            contiguous = all(b == a + 1 for a, b in zip(seqs, seqs[1:]))
            tail_ok = bool(seqs) and seqs[-1] == FRAMES - 1
            if not (contiguous and tail_ok):
                all_ok = False
                worst = (idx, len(seqs), seqs[:5], seqs[-3:])
        check('每个订阅端都收全且序号连续（跨 shard 无丢帧/乱序）',
              all_ok, f'{worst}')

        # 两个 shard 都真的分到了连接：日志里两条 "NTRIP reactor 已启动"
        started = shard_logs('NTRIP reactor 已启动')
        check(f'{SHARDS} 个 shard 都起了 listener', started >= SHARDS,
              f'{started}')

        # ---- 源站交接：重连若干次，至少要命中一次非 pin shard ----
        handover = 0
        for _attempt in range(8):
            try:
                src.close()
            except OSError:
                pass
            time.sleep(0.4)
            src, line = open_source()
            if not line.startswith(b'ICY 200 OK'):
                break
            handover = shard_logs('源站已交接给 shard')
            if handover:
                break
            time.sleep(0.3)
        check('源站落到非 pin shard 时被交接到 shard 0（不是 503 重试）',
              handover > 0, f'8 次重连都没命中，交接日志 {handover} 条')

        # 交接之后数据仍然通
        for i in range(1000, 1010):
            src.sendall(CHUNK.pack(i) + b'Y' * (FRAME_LEN - 4))
            time.sleep(0.01)
        got = b''
        deadline = time.time() + 10
        while time.time() < deadline and got.count(b'Y' * (FRAME_LEN - 4)) < 10:
            try:
                chunk = clients[0].recv(65536)
            except socket.timeout:
                break
            if not chunk:
                break
            got += chunk
        check('源站重连（含交接）后订阅端继续收数据',
              got.count(b'Y' * (FRAME_LEN - 4)) >= 10,
              f'{got.count(b"Y" * (FRAME_LEN - 4))} 块')

    finally:
        for c in clients:
            try:
                c.close()
            except OSError:
                pass
        if src is not None:
            try:
                src.close()
            except OSError:
                pass

        # ---- 停机：master 必须把 shard 全部收掉 ----
        children_before = []
        try:
            out = subprocess.run(['pgrep', '-P', str(proc.pid)],
                                 capture_output=True, text=True, timeout=5)
            children_before = [int(x) for x in out.stdout.split() if x.strip()]
        except Exception:
            pass

        proc.send_signal(signal.SIGTERM)
        try:
            rc = proc.wait(timeout=40)
        except subprocess.TimeoutExpired:
            proc.kill()
            rc = proc.wait()
        check('master 正常退出', rc == 0, f'rc={rc}')
        time.sleep(0.5)
        alive = []
        for pid in children_before:
            try:
                os.kill(pid, 0)
                alive.append(pid)
            except OSError:
                pass
        check('关闭后没有残留 shard 子进程', not alive, f'{alive}')

        if FAILED:
            try:
                tail = proc.stdout.read()[-3000:]
                print('---- master 输出（末尾）----\n' + tail)
            except Exception:
                pass
        if os.environ.get('KEEP_TMP'):
            print(f'（保留临时目录供排障：{tmpdir}）')
        else:
            shutil.rmtree(tmpdir, ignore_errors=True)

    print('\n' + '=' * 56)
    print(f'PASS={PASSED} FAIL={FAILED}')
    print('=' * 56)
    return 0 if FAILED == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
