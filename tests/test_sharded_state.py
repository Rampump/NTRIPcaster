#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""S1 验收（二）：`ShardedState`——总线维护的挂载点视图。

S1 只把"挂载点在线"这一条搬到跨进程，其余（名额、订阅计数）仍在本进程。
所以测试就钉这四条：

1. **视图来源**：MOUNT_ON / SNAP 能改变判定结果，MOUNT_OFF 能撤销；
2. **SNAP 是替换不是合并**（合并会让下线的挂载点永远"在线"，客户端不被
   idle 超时踢掉）；
3. **上限切分**：每个 shard 只准接到 `ceil(MAX_CONNECTIONS/N)`；
4. **不假装**：`shards>1` 但没有 bus 时退回单进程并告警，而不是造出
   N 份互相看不见的视图。

跑法：`python tests/test_sharded_state.py`
"""
import os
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
    """只记录"发了什么"，不碰 socket —— 这一层要测的是语义不是传输。"""

    def __init__(self):
        self.on = []
        self.off = []
        self.snaps = []

    def publish_mount_on(self, mount, ip=''):
        self.on.append((mount, ip))
        return 1

    def publish_mount_off(self, mount, reason=''):
        self.off.append((mount, reason))
        return 1

    def publish_snap(self, mounts):
        self.snaps.append(tuple(mounts))
        return 1

    def stats(self):
        return {'sent_frames': 0, 'bus_drop': 0, 'seq_gap': 0}


def main():
    tmpdir = tempfile.mkdtemp(prefix='ntrip_sharded_')
    os.environ['DATABASE_PATH'] = os.path.join(tmpdir, 'ss.db')
    os.environ['LOG_DIR'] = os.path.join(tmpdir, 'logs')
    os.environ.setdefault('NTRIP_CONFIG_FILE',
                          os.path.join(ROOT, 'config.ini.example'))
    os.makedirs(os.path.join(tmpdir, 'logs'), exist_ok=True)

    from src import cluster_state
    from src import config

    bus = FakeBus()
    st = cluster_state.ShardedState(idx=1, shards=3, bus=bus, source_pin=0)

    print('--- 基本语义 ---')
    d = st.describe()
    check('backend=sharded', d['backend'] == 'sharded')
    check('idx / shards 如实上报', d['idx'] == 1 and d['shards'] == 3, f'{d}')
    check('multi_process_ready=True', d['multi_process_ready'] is True)
    check('初始视图为空', st.mount_online('M1') is False)
    check('owner 恒为 source_pin', st.mount_owner('任意') == 0)

    print('--- 上线 / 下线 ---')
    st.on_mount_online('M1', '10.0.0.9')
    check('on_mount_online 后本进程可见', st.mount_online('M1') is True)
    check('on_mount_online 广播了 MOUNT_ON',
          bus.on == [('M1', '10.0.0.9')], f'{bus.on}')
    check('mount_available 跟随在线', st.mount_available('M1') is True)

    st.on_mount_offline('M1', 'source_closed')
    check('on_mount_offline 后不可见', st.mount_online('M1') is False)
    check('on_mount_offline 广播了 MOUNT_OFF（带原因）',
          bus.off == [('M1', 'source_closed')], f'{bus.off}')

    print('--- 从总线收到的控制帧 ---')
    st.apply_mount_on('M2', '10.0.0.10')
    check('apply_mount_on 让远端挂载点变在线', st.mount_online('M2') is True)
    st.apply_mount_off('M2')
    check('apply_mount_off 撤销在线', st.mount_online('M2') is False)
    check('apply_* 不会回发总线（否则 N² 放大）',
          bus.on == [('M1', '10.0.0.9')] and bus.off == [('M1', 'source_closed')],
          f'{bus.on} {bus.off}')

    print('--- 快照自愈 ---')
    st.apply_mount_on('A')
    st.apply_mount_on('B')
    st.apply_snap(['B', 'C'])
    check('SNAP 后 A 被清掉（替换而不是合并）', st.mount_online('A') is False)
    check('SNAP 里的 C 生效', st.mount_online('C') is True)
    check('SNAP 里的 B 仍然在线', st.mount_online('B') is True)
    check('mounts_view 与判定一致', set(st.mounts_view()) == {'B', 'C'},
          f'{st.mounts_view()}')
    st.apply_snap([])
    check('空 SNAP = 全部下线', st.mounts_view() == ())
    check('snap_applied 计数用于排障', st.describe()['snap_applied'] == 2,
          f"{st.describe()['snap_applied']}")

    st.publish_snapshot()
    check('publish_snapshot 发的是当前视图',
          bus.snaps[-1] == (), f'{bus.snaps}')
    st.apply_mount_on('X')
    st.publish_snapshot()
    check('视图变了快照跟着变', set(bus.snaps[-1]) == {'X'}, f'{bus.snaps[-1]}')

    print('--- 上限切分 ---')
    old_max = config.MAX_CONNECTIONS
    try:
        config.MAX_CONNECTIONS = 20000
        check('3 shard 每个 6667（向上取整）', st.connection_limit() == 6667,
              f'{st.connection_limit()}')
        check('admit 在 6666 时放行', st.admit(6666) is True)
        check('admit 在 6667 时拒绝（不允许第 6668 条）',
              st.admit(6667) is False)
        config.MAX_CONNECTIONS = 3
        check('上限小于 shard 数时每个至少 1（不能算出 0 → 全拒）',
              st.connection_limit() == 1, f'{st.connection_limit()}')
    finally:
        config.MAX_CONNECTIONS = old_max

    print('--- 不假装：没有总线就退回单进程 ---')
    cluster_state.reset_cluster_state()
    st2 = cluster_state.init_cluster_state(shards=3, idx=0, bus=None)
    check('没有 bus 时退回 SingleProcessState',
          type(st2).__name__ == 'SingleProcessState', type(st2).__name__)
    check('并按 1 跑（不静默多开）', st2.shards == 1, f'{st2.shards}')
    check('requested_shards 仍记录意图',
          st2.describe()['requested_shards'] == 3)

    cluster_state.reset_cluster_state()
    st3 = cluster_state.init_cluster_state(shards=3, idx=2, bus=bus)
    check('有 bus 时走 ShardedState', type(st3).__name__ == 'ShardedState',
          type(st3).__name__)
    check('idx 被保留（统计归因要它）', st3.idx == 2)
    check('describe 带总线计数（排障要看 bus_drop）',
          'bus' in st3.describe())

    cluster_state.reset_cluster_state()

    print()
    print(f'通过 {PASSED} 项，失败 {FAILED} 项')
    return 0 if FAILED == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
