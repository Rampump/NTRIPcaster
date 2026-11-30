"""W1.3 reactor 骨架验收：生命周期、接入、回收、统计。

骨架阶段只验证"壳"是否正确：能不能起来、能不能干净停掉、连接进来能否
登记并回收、统计字段是否与旧类同构。握手与扇出在 W2/W3 才填。

注意：本测试会临时改 config.NTRIP_PORT，跑完恢复。
"""
import os
import socket
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src import config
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


def wait_listen(port, timeout=8.0):
    end = time.time() + timeout
    while time.time() < end:
        try:
            s = socket.create_connection(('127.0.0.1', port), timeout=1)
            s.close()
            return True
        except OSError:
            time.sleep(0.05)
    return False


def main():
    # 骨架用 selectors.DefaultSelector()，在无 epoll 的平台会退化为 select/poll。
    # 生命周期、accept、回收、停机这些逻辑与后端无关，所以这里照样验证；
    # 真正的 epoll 后端行为在 Linux（192.168.1.20）上另做压测。
    has_epoll = hasattr(__import__('selectors'), 'EpollSelector')
    print(f'  选择器后端: {"epoll" if has_epoll else "非 epoll（逻辑仍验证）"}')

    port = free_port()
    old_port = config.NTRIP_PORT
    old_host = config.NTRIP_HOST
    old_hs = config.IO_HANDSHAKE_TIMEOUT
    config.NTRIP_PORT = port
    config.NTRIP_HOST = '127.0.0.1'
    # W2 起：不发数据的连接不再"登记即关"，而是等握手超时。
    # 这里把超时压到 1s，验证超时回收这条路径。
    config.IO_HANDSHAKE_TIMEOUT = 1

    caster = EpollNTRIPCaster(db_manager=None)
    t = threading.Thread(target=caster.start, daemon=True)
    t.start()

    try:
        check('reactor 已监听端口', wait_listen(port), f'port={port}')
        check('running 置位', caster.running)

        # 建 50 条连接，但一条都不发请求头 → 应全部停在握手阶段
        socks = []
        for _ in range(50):
            s = socket.create_connection(('127.0.0.1', port), timeout=3)
            socks.append(s)

        deadline = time.time() + 6
        while time.time() < deadline and caster.total_connections < 50:
            time.sleep(0.05)

        check('总连接数统计到位', caster.total_connections >= 50,
              f'total={caster.total_connections}')
        # 握手超时必须"到点才关"：这里只要证明不是登记即关即可
        # （1s 超时下，连接 50 条的过程中最早几条可能已经到期）
        check('未握手连接被登记（不立即关闭）', caster.active_connections >= 40,
              f'active={caster.active_connections}')

        # 握手超时（1s）+ 定时器（1s 粒度）后，服务端应主动关闭并回 408/EOF
        closed = 0
        for s in socks:
            s.settimeout(6)
            try:
                while True:
                    if s.recv(1024) == b'':
                        closed += 1
                        break
            except (ConnectionResetError, ConnectionAbortedError):
                closed += 1
            except socket.timeout:
                pass
            finally:
                try:
                    s.close()
                except OSError:
                    pass
        check('握手超时后连接被回收（读到 EOF/重置）', closed >= 49,
              f'closed={closed}/50')

        # 计数器必须回零，否则就是泄漏
        deadline = time.time() + 5
        while time.time() < deadline and caster.active_connections > 0:
            time.sleep(0.05)
        check('活跃连接回零（无会话泄漏）', caster.active_connections == 0,
              f'active={caster.active_connections}')
        check('会话表已清空', len(caster._sessions) == 0,
              f'sessions={len(caster._sessions)}')

        stats = caster.get_performance_stats()
        for key in ('active_connections', 'total_connections',
                    'rejected_connections', 'max_connections'):
            check(f'统计字段 {key} 存在', key in stats)
        check('统计标记 io_mode=epoll', stats.get('io_mode') == 'epoll')

        # 停机：必须让 start() 返回、线程退出
        caster.stop()
        t.join(timeout=8)
        check('start() 已返回（线程退出）', not t.is_alive())
        check('停机后 running=False', caster.running is False)

        # 停机后端口必须释放：能重新绑定
        try:
            probe = socket.socket()
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind(('127.0.0.1', port))
            probe.close()
            check('停机后端口已释放', True)
        except OSError as exc:
            check('停机后端口已释放', False, str(exc))

    finally:
        try:
            caster.stop()
        except Exception:
            pass
        config.NTRIP_PORT = old_port
        config.NTRIP_HOST = old_host
        config.IO_HANDSHAKE_TIMEOUT = old_hs

    print('\n' + '=' * 56)
    print(f'PASS={PASSED} FAIL={FAILED}')
    print('=' * 56)
    return 0 if FAILED == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
