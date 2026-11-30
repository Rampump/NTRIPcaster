"""W0.4 假死 P0 回归测试

复现并验证修复：线程池 submit 失败时，旧实现会无退避自旋（CPU 100%）、
socket 不关闭（fd 泄漏）、拒绝数不计数。修复后必须满足：

  1. 每个拿到的连接 socket 都被关闭（fd 不泄漏）
  2. rejected_connections 精确等于失败次数
  3. active_connections 回到 0（不受负数漂移影响）
  4. submit 尝试频率被退避限制（1 秒内远小于连接数，证明不自旋）

不启动真实监听端口，直接驱动 _connection_handler，保证快速确定性。
"""
import os
import socket
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src import ntrip


class _FailingPool:
    """submit 必抛 can't start new thread 的假线程池"""

    def __init__(self):
        self.attempts = []

    def submit(self, fn, *a, **kw):
        self.attempts.append(time.time())
        raise RuntimeError("can't start new thread")


def _make_pair():
    """返回 (服务端 socket, 客户端 socket)，服务端用于入队"""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(('127.0.0.1', 0))
    srv.listen(1)
    cli = socket.create_connection(srv.getsockname(), timeout=2)
    conn, _ = srv.accept()
    return conn, cli


def main():
    passed = failed = 0

    def check(name, cond, detail=''):
        nonlocal passed, failed
        if cond:
            passed += 1
            print(f'  OK   {name}')
        else:
            failed += 1
            print(f'  FAIL {name}  {detail}')

    caster = ntrip.NTRIPCaster(db_manager=None)
    caster.running = True
    caster.thread_pool = _FailingPool()

    # 预置 40 个连接，全部会在 submit 时失败
    pairs = []
    for _ in range(40):
        conn, cli = _make_pair()
        pairs.append((conn, cli))
        caster.connection_queue.put((conn, ('127.0.0.1', 12345)))

    t = threading.Thread(target=caster._connection_handler, daemon=True)
    t.start()
    time.sleep(1.5)
    caster.running = False
    t.join(timeout=3)

    pool = caster.thread_pool
    attempts = len(pool.attempts)
    print(f'  连接数=40  submit 尝试={attempts}  拒绝={caster.rejected_connections} '
          f'活跃={caster.active_connections}')

    # 1) 退避必须生效：1.5s 内 20ms→1s 指数退避，尝试次数应远小于 40
    check('退避抑制自旋（尝试次数 < 20）', attempts < 20, f'attempts={attempts}')

    # 2) 拒绝计数 == 实际失败次数
    check('拒绝数等于失败次数', caster.rejected_connections == attempts,
          f'{caster.rejected_connections} != {attempts}')

    # 3) 活跃计数不漂移
    check('活跃连接回零', caster.active_connections == 0,
          f'active={caster.active_connections}')

    # 4) 已处理的 socket 必须被关闭（客户端侧读到 EOF）
    closed = 0
    still_open = []
    for i, (conn, cli) in enumerate(pairs):
        if i >= attempts:
            # 未被处理，仍在队列中，跳过
            continue
        cli.settimeout(0.3)
        try:
            if cli.recv(1) == b'':
                closed += 1
            else:
                still_open.append(i)
        except (ConnectionResetError, ConnectionAbortedError):
            closed += 1
        except socket.timeout:
            still_open.append(i)

    check('失败连接的 socket 已关闭（无 fd 泄漏）',
          closed == attempts and not still_open,
          f'closed={closed} attempts={attempts} open={still_open[:5]}')

    for conn, cli in pairs:
        try:
            conn.close()
        except OSError:
            pass
        try:
            cli.close()
        except OSError:
            pass

    print(f'\nPASS={passed} FAIL={failed}')
    return 0 if failed == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
