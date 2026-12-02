#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""S1.5 验收：分片的**进程生命周期**（fork 一次、之后只 exec）。

这个文件只管"进程怎么生、怎么死、死透了没有"，不测数据面（那是
`test_shard_e2e.py` 的事）。三条断言对应三个曾经真实踩过的坑：

1. **shard 崩了要能被拉起来，而且是 exec 拉起来的**
   —— 启动期的 fork 是安全的（父进程零线程），运行期重启则不是：
   那时 master 里已经有 Flask / socketio / 统计 / 总线四条线程，
   fork 出来的子进程会继承 Web 监听 fd（5757）与线程锁副本。
   子进程只要活着，端口就永远被占着，master 下次重启时
   `check_environment()` bind 失败 → `sys.exit(1)` → systemd 重启循环。
   所以重启必须是 exec（`close_fds=True`），命令行里能看到 `--shard-worker`。

2. **master 被 SIGKILL 后 shard 必须自己死**
   —— 靠 `PR_SET_PDEATHSIG`。没有它，孤儿 shard 会一直占着 2101；
   而 `SO_REUSEPORT` 让新实例照样 bind 成功，于是新旧两套 shard 同时
   接客户端，一半连接落进视图再也不更新的进程里（订阅全 404 但 TCP 通）。

3. **重启后总线地址必须能让出来**
   —— 抽象命名空间地址在 socket 关闭时自动释放，前提是进程真的死了。
   第 2 条守住之后这条自然成立，但还是要测：它是"shard 反复重启起不来"
   的直接原因（EADDRINUSE）。

跑法：`python tests/test_shard_lifecycle.py`（仅 Linux，需要 epoll）
"""
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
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
    p = s.getsockname()[1]
    s.close()
    return p


def children_of(pid):
    """读 /proc 取子进程（不依赖 pgrep，容器里可能没有）。"""
    out = []
    for entry in os.listdir('/proc'):
        if not entry.isdigit():
            continue
        try:
            with open(f'/proc/{entry}/stat', 'rb') as f:
                data = f.read()
            # comm 里可能有空格/括号，父 pid 在**最后一个** ')' 之后第 2 个字段
            tail = data[data.rindex(b')') + 2:].split()
            ppid = int(tail[1])
        except (OSError, ValueError, IndexError):
            continue
        if ppid == pid:
            out.append(int(entry))
    return out


def cmdline_of(pid):
    try:
        with open(f'/proc/{pid}/cmdline', 'rb') as f:
            return f.read().replace(b'\x00', b' ').decode('utf-8', 'replace')
    except OSError:
        return ''


def listening_inode(port):
    """找到监听该端口的 socket inode（`/proc/net/tcp*` 里 state=0A）。"""
    for path in ('/proc/net/tcp', '/proc/net/tcp6'):
        try:
            with open(path, encoding='utf-8') as f:
                for line in f.readlines()[1:]:
                    parts = line.split()
                    if len(parts) < 10 or parts[3] != '0A':
                        continue
                    if int(parts[1].split(':')[1], 16) == port:
                        return int(parts[9])
        except (OSError, ValueError, IndexError):
            continue
    return None


def holds_inode(pid, inode):
    """该进程是否持有这个 socket（= fork 继承下来的监听 fd）。"""
    if inode is None:
        return False
    base = f'/proc/{pid}/fd'
    try:
        names = os.listdir(base)
    except OSError:
        return False
    for name in names:
        try:
            if os.readlink(os.path.join(base, name)) == f'socket:[{inode}]':
                return True
        except OSError:
            continue
    return False


def shard_workers(namespace):
    """本命名空间下所有 shard 工作进程（master exec 出来的那批）。"""
    found = []
    for entry in os.listdir('/proc'):
        if not entry.isdigit():
            continue
        cmd = cmdline_of(int(entry))
        if '--shard-worker' in cmd and namespace in cmd:
            found.append(int(entry))
    return found


def wait_until(pred, timeout, interval=0.1):
    end = time.time() + timeout
    while time.time() < end:
        v = pred()
        if v:
            return v
        time.sleep(interval)
    return None


def main():
    if not sys.platform.startswith('linux'):
        print('SKIP：分片只在 Linux 上跑')
        return 0

    tmp = tempfile.mkdtemp(prefix='ntrip_life_')
    db = os.path.join(tmp, 'life.db')
    logs = os.path.join(tmp, 'logs')
    os.makedirs(logs, exist_ok=True)
    nr_port, web_port = free_port(), free_port()

    cfg = os.path.join(tmp, 'config.ini')
    with open(cfg, 'w', encoding='utf-8') as f:
        f.write(f"""[ntrip]
port = {nr_port}
max_connections = 2000

[web]
port = {web_port}

[database]
path = {db}

[logging]
log_dir = {logs}

[io]
mode = epoll
shards = 2
source_pin = 0
auth_workers = 2

[security]
auth_mode = upload_only
""")

    env = dict(os.environ)
    env['DATABASE_PATH'] = db
    env['LOG_DIR'] = logs
    env['NTRIP_CONFIG_FILE'] = cfg
    env.pop('NTRIP_SHARDS', None)
    env.pop('NTRIP_IO_MODE', None)

    master = subprocess.Popen(
        [sys.executable, os.path.join(ROOT, 'main.py'), '--config', cfg],
        cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

    def port_up():
        try:
            socket.create_connection(('127.0.0.1', nr_port), timeout=0.5).close()
            return True
        except OSError:
            return False

    try:
        check('master 起来了（NTRIP 端口可连）', wait_until(port_up, 25),
              f'port={nr_port}')

        kids = wait_until(lambda: len(children_of(master.pid)) >= 2, 20)
        check('启动期 fork 出 2 个 shard', bool(kids),
              f'children={children_of(master.pid)}')
        first = sorted(children_of(master.pid))
        namespace = None
        for pid in first:
            cmd = cmdline_of(pid)
            check(f'启动期 shard {pid} 是 fork 出来的（无 --shard-worker）',
                  '--shard-worker' not in cmd, cmd[:80])
            break

        # 从 master 的 fd 里拿不到命名空间，直接按配置算（与代码同源）
        from src import ntrip_bus
        namespace = ntrip_bus.bus_namespace(nr_port, db)

        # ---- 1. 崩一个 shard，必须被 exec 拉起 ----
        # 注意：不能用"除 victim 之外的子进程"来认新进程 —— 另一个没被杀的
        # shard 就在这个集合里，会把它误认成重启结果（第一版就是这么错的）。
        before = set(children_of(master.pid))
        victim = sorted(before)[0]
        os.kill(victim, signal.SIGKILL)

        def fresh_child():
            extra = set(children_of(master.pid)) - before
            return extra or None

        extra = wait_until(fresh_child, 25)
        check('shard 崩溃后被重新拉起', bool(extra),
              f'children={children_of(master.pid)}')
        if extra:
            pid = sorted(extra)[0]
            cmd = cmdline_of(pid)
            check('重启走的是 exec（命令行带 --shard-worker）',
                  '--shard-worker' in cmd and namespace in cmd, cmd[:120])
            # exec 出来的进程不能继承 master 的 Web 监听 fd：
            # 直接看它有没有 5757 的 socket 不明显，改为验证它能重新 bind
            # 总线地址（= master 的 fd 没被复制过去占住老地址）
            check('重启后的 shard 仍能接客户端', wait_until(port_up, 10))
            # 这条是 P0-1 的核心：exec 出来的进程**不能**继承 master 的
            # Web 监听 fd。fork 重启时它会攥着 5757，master 下次重启就
            # 再也 bind 不上（systemd 无限重启）。
            web_inode = listening_inode(web_port)
            check('exec 出来的 shard 不持有 Web 监听 fd',
                  web_inode is not None and not holds_inode(pid, web_inode),
                  f'inode={web_inode} pid={pid}')

        # ---- 2. kill -9 master，shard 必须自己死 ----
        alive_before = shard_workers(namespace)
        check('master 之外确有 shard 进程（PDEATHSIG 的作用对象）',
              len(alive_before) >= 1, f'{alive_before}')
        os.kill(master.pid, signal.SIGKILL)
        try:
            master.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass
        gone = wait_until(lambda: not shard_workers(namespace), 15)
        check('master 被 SIGKILL 后没有遗留 shard 进程', bool(gone),
              f'残留={shard_workers(namespace)}')

        # ---- 3. 端口与总线地址都放出来了 ----
        def port_free():
            s = socket.socket()
            try:
                s.bind(('127.0.0.1', nr_port))
                return True
            except OSError:
                return False
            finally:
                s.close()

        check('NTRIP 端口已释放（可以重新启动）', wait_until(port_free, 10),
              f'port={nr_port}')
        busy = ntrip_bus.probe_slots(namespace, 2)
        check('总线地址已释放（没有僵尸占位）', not busy, f'busy={busy}')
    finally:
        if master.poll() is None:
            master.kill()
        try:
            master.wait(timeout=5)
        except Exception:
            pass
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    print(f'PASS={PASSED} FAIL={FAILED}')
    return 1 if FAILED else 0


if __name__ == '__main__':
    sys.exit(main())
