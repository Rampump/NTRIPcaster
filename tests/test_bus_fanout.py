#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""S1 验收（三）：发布点收敛在 `forwarder.upload_data` 一处。

分片里最容易写错的是"跨进程回声"：接收侧如果也发布，N 个 shard 会把同一帧
转发成 N² 份；同理接收侧如果也统计，Web 上的流量会虚高 N 倍。

所以这条路径只有两种输入：

* `origin='local'` —— 本进程产生的数据：写本地 buffer + 本地扇出 +
  **发布到总线** + **计统计**；
* `origin='bus'` —— 总线来的数据：写本地 buffer + 本地扇出，**不发布不统计**。

跑法：`python tests/test_bus_fanout.py`
"""
import os
import socket
import sys
import tempfile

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


class FakeBus:
    def __init__(self):
        self.data = []

    def publish_data(self, mount, data):
        self.data.append((mount, bytes(data)))
        return 1


def main():
    tmpdir = tempfile.mkdtemp(prefix='ntrip_busfan_')
    os.environ['DATABASE_PATH'] = os.path.join(tmpdir, 'bf.db')
    os.environ['LOG_DIR'] = os.path.join(tmpdir, 'logs')
    os.environ.setdefault('NTRIP_CONFIG_FILE',
                          os.path.join(ROOT, 'config.ini.example'))
    os.makedirs(os.path.join(tmpdir, 'logs'), exist_ok=True)

    from src import forwarder
    from src import connection
    import src.forwarder as fwmod

    fw = forwarder.get_forwarder()
    fw.set_event_driven(True)     # 不起 broadcast/sender 线程
    bus = FakeBus()
    forwarder.set_bus(bus)

    # 统计调用计数：这条路径的语义就是"local 计一次、bus 计零次"
    stats_calls = []
    orig_stats = connection.update_mount_data_stats
    connection.update_mount_data_stats = (
        lambda m, n: stats_calls.append((m, n)))
    fwmod.connection.update_mount_data_stats = (
        lambda m, n: stats_calls.append((m, n)))

    a, b = socket.socketpair()
    client = None
    try:
        client = fw.add_client(a, 'user1', 'M1', 'ua', ('127.0.0.1', 5000), '2.0')
        check('客户端已登记到挂载点', 'M1' in fw.clients)

        print('--- origin=local（本进程产生） ---')
        stats_calls.clear()
        fw.upload_data('M1', b'\xd3\x00\x05frame-A')
        check('发布到总线一次', len(bus.data) == 1, f'{bus.data}')
        check('发布内容与入参一致',
              bus.data[0] == ('M1', b'\xd3\x00\x05frame-A'), f'{bus.data[0]}')
        check('计入挂载点统计一次', stats_calls == [('M1', 10)],
              f'{stats_calls}')

        plan = fw.drain_mount('M1')
        check('本地扇出拿到刚写入的帧', len(plan) == 1 and
              [bytes(t[1]) for t in plan[0][1]] == [b'\xd3\x00\x05frame-A'],
              f'{[bytes(t[1]) for t in plan[0][1]] if plan else plan}')

        print('--- origin=bus（别的 shard 产生的） ---')
        bus.data.clear()
        stats_calls.clear()
        fw.upload_data('M1', b'\xd3\x00\x05frame-B', origin='bus')
        check('不发布（否则 N 份回声放大成 N²）', bus.data == [], f'{bus.data}')
        check('不统计（否则 Web 流量虚高 N 倍）', stats_calls == [],
              f'{stats_calls}')

        plan = fw.drain_mount('M1')
        check('但本地订阅者照样收到', len(plan) == 1 and
              [bytes(t[1]) for t in plan[0][1]] == [b'\xd3\x00\x05frame-B'],
              f'{plan}')

        print('--- 摘掉总线 = 回到单进程 ---')
        forwarder.set_bus(None)
        bus.data.clear()
        stats_calls.clear()
        fw.upload_data('M1', b'\xd3\x00\x05frame-C')
        check('没有总线时不发布也不报错', bus.data == [])
        check('统计照旧', len(stats_calls) == 1, f'{stats_calls}')

        print('--- 未注册挂载点（总线来的数据先于任何订阅） ---')
        fw.upload_data('M9', b'\xd3\x00\x05cold', origin='bus')
        check('缓冲区被懒创建（冷订阅首包靠它）', 'M9' in fw.mount_buffers)
        check('buffer 里确实有数据',
              fw.mount_buffers['M9'].current_index() > 0,
              f"{fw.mount_buffers['M9'].current_index()}")

    finally:
        connection.update_mount_data_stats = orig_stats
        fwmod.connection.update_mount_data_stats = orig_stats
        forwarder.set_bus(None)
        if client is not None:
            try:
                fw.remove_client(client)
            except Exception:
                pass
        for s in (a, b):
            try:
                s.close()
            except OSError:
                pass

    print()
    print(f'通过 {PASSED} 项，失败 {FAILED} 项')
    return 0 if FAILED == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
