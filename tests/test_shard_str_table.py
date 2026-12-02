#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SOURCETABLE 在分片下的正确性。

真机症状（.20，shards=4）：客户端 SOURCETABLE 只收到 CAS + NET + ENDSOURCETABLE，
一个 STR 都没有，但 Web 上挂载点显示在线、用挂载点名直接拉流也正常。

根因：`build_sourcetable_content()` 读**本进程**的在线挂载点表。客户端按
SO_REUSEPORT 随机落 shard，只有持有源站的那个进程知道 STR 行，其余 N-1 个
只能回 CAS+NET。

这里测三件事：
1. `merge_sourcetable_lines` 的优先级（本地 → 集群缓存 → 在线兜底）；
2. `RemoteMountTable.str_map()` 的合并口径（本地覆盖外部）；
3. 总线分帧 + reactor 收齐才替换（非 Linux 跳过传输部分）。
"""

import json
import os
import sys
import tempfile
import time

_TMP = tempfile.mkdtemp(prefix='ntrip_strtbl_')
os.environ.setdefault('DATABASE_PATH', os.path.join(_TMP, 't.db'))
os.environ.setdefault('LOG_DIR', os.path.join(_TMP, 'logs'))
os.makedirs(os.environ['LOG_DIR'], exist_ok=True)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src import cluster_view  # noqa: E402
from src import ntrip_bus  # noqa: E402
from src import ntrip_registrar  # noqa: E402

PASSED = 0
FAILED = 0


def check(name, cond, detail=''):
    global PASSED, FAILED
    if cond:
        PASSED += 1
        print(f'  OK   {name}')
    else:
        FAILED += 1
        print(f'  FAIL {name}   {detail}')


def section(title):
    print()
    print('=' * 60)
    print(title)
    print('=' * 60)


def str_line(name, desc='RTCM3.x'):
    return ('STR;%s;%s;%s;1005(3);B2I+E5a;GPS;BDS;2rtk;CHN;25.2035;110.2776;'
            '0;0;2rtk;N;B;N;9600;YES' % (name, desc, desc))


section('1. merge_sourcetable_lines：三段优先级')

local = [str_line('A')]
cluster = {'A': str_line('A', 'STALE'), 'B': str_line('B')}
online = ('A', 'B', 'C')

merged = ntrip_registrar.merge_sourcetable_lines(local, cluster, online)
names = [line.split(';')[1] for line in merged]
check('本地行优先（不被集群缓存覆盖）',
      merged[0].split(';')[3] == 'RTCM3.x', merged[0][:40])
check('集群缓存补上本进程没有的挂载点',
      names == ['A', 'B', 'C'], str(names))
check('在线但两边都没 STR 的用默认模板兜底（不能缺席）',
      merged[-1].startswith('STR;C;'), merged[-1][:40])
check('每行都是合法 STR 开头',
      all(line.split(';')[0] == 'STR' for line in merged), str(names))

only_local = ntrip_registrar.merge_sourcetable_lines([str_line('X')], {}, ())
check('单进程口径（无集群数据）时行为不变',
      len(only_local) == 1 and only_local[0].startswith('STR;X;'), str(only_local))

dup = ntrip_registrar.merge_sourcetable_lines(
    [str_line('D'), str_line('D')], {'D': str_line('D')}, ())
check('本地重复行只保留一条', len(dup) == 1, str(len(dup)))

section('2. build_sourcetable_content 接受外部行')

content = ntrip_registrar.build_sourcetable_content(
    ntrip_registrar.merge_sourcetable_lines(local, cluster, ()))
check('CAS 行在最前', content.startswith('CAS;'), content[:20])
check('NET 行紧随其后', content.split('\r\n')[1].startswith('NET;'),
      content.split('\r\n')[1][:20])
check('STR 行都被带上（不是只有 CAS+NET）',
      content.count('\r\nSTR;') == 2, str(content.count('\r\nSTR;')))

section('3. RemoteMountTable.str_map：本地覆盖外部')

cluster_view.reset_mount_table()
table = cluster_view.init_mount_table()
table.apply_stats(0, {
    'detail_parts': 1, 'detail_part': 0,
    'mount_detail': [{'mount_name': 'LOC', 'str_data': str_line('LOC'),
                      'data_rate': 100.0, 'status': 'online'}],
    'external_rows': [
        {'mount': 'LOC', 'source_name': 'up', 'str_line': str_line('LOC', 'EXT')},
        {'mount': 'EXT1', 'source_name': 'up', 'str_line': str_line('EXT1')},
    ],
})
smap = table.str_map()
check('本机挂载点与外部挂载点都在表里',
      set(smap) == {'LOC', 'EXT1'}, str(sorted(smap)))
check('同名时本机行覆盖外部行',
      smap['LOC'].split(';')[3] == 'RTCM3.x', smap['LOC'][:40])
table.drop_shard(0)
check('shard 退出/过期后表能清空', table.str_map() == {}, str(table.str_map()))

section('4. 总线分帧 + reactor 收齐才替换')

if not ntrip_bus.bus_available():
    print()
    print('SKIP：本平台无 unix dgram（分片本就不会启用），跳过传输测试')
else:
    ns = 'test.strtbl.%d' % os.getpid()
    master_bus = ntrip_bus.Bus(ntrip_bus.MASTER_IDX, 1, ns).open()
    shard_bus = ntrip_bus.Bus(0, 1, ns).open()
    try:
        # 造足够多的行，强制多帧
        rows = [('M%03d' % i, str_line('M%03d' % i) + ';%s' % ('x' * 120))
                for i in range(400)]
        frames = master_bus.publish_str_table(7, rows)
        check('大表被拆成多帧（单帧不超限）', frames > 1, str(frames))

        received = []
        deadline = time.time() + 2.0
        while time.time() < deadline and len(received) < frames:
            for kind, _idx, _seq, payload, _mount in shard_bus.recv_batch(64):
                if kind == ntrip_bus.KIND_STR:
                    received.append(json.loads(bytes(payload).decode('utf-8')))
            time.sleep(0.01)
        check('shard 收齐所有分片', len(received) == frames,
              '%d/%d' % (len(received), frames))
        check('每个分片都带 epoch/part/parts',
              all({'epoch', 'part', 'parts', 'rows'} <= set(d) for d in received),
              str(sorted(received[0])) if received else '')
        merged_rows = [r for d in received for r in d['rows']]
        check('合并后行数与发送一致', len(merged_rows) == len(rows),
              '%d/%d' % (len(merged_rows), len(rows)))

        # 收齐才替换：只喂一帧时缓存不能变
        from src.ntrip_reactor import EpollNTRIPCaster
        reactor = EpollNTRIPCaster.__new__(EpollNTRIPCaster)
        reactor._cluster_str = {'OLD': str_line('OLD')}
        reactor._str_buf = None
        reactor._str_epoch = 0
        reactor._str_updated = 0.0
        reactor._apply_str_frame(json.dumps(
            {'epoch': 9, 'part': 0, 'parts': 2, 'rows': [['NEW', str_line('NEW')]]}
        ).encode())
        check('分帧未收齐时不动缓存（避免闪半张表）',
              set(reactor._cluster_str) == {'OLD'}, str(sorted(reactor._cluster_str)))

        reactor._apply_str_frame(json.dumps(
            {'epoch': 9, 'part': 1, 'parts': 2, 'rows': [['NEW2', str_line('NEW2')]]}
        ).encode())
        check('收齐后整体替换',
              set(reactor._cluster_str) == {'NEW', 'NEW2'},
              str(sorted(reactor._cluster_str)))

        reactor._apply_str_frame(json.dumps(
            {'epoch': 10, 'part': 0, 'parts': 1, 'rows': []}).encode())
        check('空表广播能清空缓存（源站全下线）',
              reactor._cluster_str == {}, str(reactor._cluster_str))

        reactor._apply_str_frame(b'not json')
        check('坏帧被丢弃而不是抛异常', reactor._cluster_str == {}, 'raised')
    finally:
        master_bus.close()
        shard_bus.close()

section('5. shard 启动即拉表（STR_REQ）')

if not ntrip_bus.bus_available():
    print()
    print('SKIP：本平台无 unix dgram')
else:
    ns = 'test.strreq.%d' % os.getpid()
    shard_bus = ntrip_bus.Bus(0, 1, ns).open()
    master_bus = ntrip_bus.Bus(ntrip_bus.MASTER_IDX, 1, ns).open()
    try:
        shard_bus.publish_str_req()
        time.sleep(0.1)
        kinds = [f[0] for f in master_bus.recv_batch(8)]
        check('master 收到 STR_REQ', kinds.count(ntrip_bus.KIND_STR_REQ) == 1,
              str(kinds))
        check('REQ 不广播给别的 shard（否则 master 被自己刷屏）',
              ntrip_bus.KIND_STR not in kinds, str(kinds))
    finally:
        shard_bus.close()
        master_bus.close()

section('6. 外部 relay 全量 STR（不受 STATS 200 条采样上限）')

if not ntrip_bus.bus_available():
    print()
    print('SKIP：本平台无 unix dgram')
else:
    ns = 'test.extstr.%d' % os.getpid()
    pin_bus = ntrip_bus.Bus(0, 2, ns).open()
    other_bus = ntrip_bus.Bus(1, 2, ns).open()
    master_bus = ntrip_bus.Bus(ntrip_bus.MASTER_IDX, 2, ns).open()
    try:
        # pull 只发给 pin：广播会让非 pin 回空表，把 master 的缓存清掉
        master_bus.publish_str_pull(0)
        time.sleep(0.1)
        got_pin = [f[0] for f in pin_bus.recv_batch(8)]
        got_other = [f[0] for f in other_bus.recv_batch(8)]
        check('STR_PULL 只到 pin', got_pin.count(ntrip_bus.KIND_STR_PULL) == 1,
              str(got_pin))
        check('非 pin 收不到 STR_PULL', ntrip_bus.KIND_STR_PULL not in got_other,
              str(got_other))

        # pin 回 600 条外部 STR（远超 200 的展示采样上限）
        from src.ntrip_reactor import EpollNTRIPCaster
        from src import external_caster

        class _FakeExt:
            def get_fused_rows(self):
                return [{'mount': 'EXT%04d' % i,
                         'str_line': str_line('EXT%04d' % i),
                         'lat': 25.0, 'lon': 110.0}
                        for i in range(600)]

        orig = external_caster.get_manager
        external_caster.get_manager = lambda: _FakeExt()
        try:
            reactor = EpollNTRIPCaster.__new__(EpollNTRIPCaster)
            reactor._bus = pin_bus
            reactor._str_pull_epoch = 0
            reactor._reply_external_str()
        finally:
            external_caster.get_manager = orig

        docs = []
        deadline = time.time() + 2.0
        while time.time() < deadline:
            for kind, _idx, _seq, payload, _mount in master_bus.recv_batch(64):
                if kind == ntrip_bus.KIND_STR_DATA:
                    docs.append(json.loads(bytes(payload).decode('utf-8')))
            if docs and len({d['part'] for d in docs}) == docs[0]['parts']:
                break
            time.sleep(0.01)
        check('外部 STR 被分帧回传', len(docs) > 1, str(len(docs)))
        rows = [r for d in docs for r in d['rows']]
        check('600 条一个不少（不再被 200 截断）', len(rows) == 600,
              str(len(rows)))
        check('每行都是合法 STR',
              all(r[1].startswith('STR;') for r in rows), str(rows[:1]))
        check('未超上限时不打 truncated 标记',
              not any(d.get('truncated') for d in docs), str(docs[0].keys()))
    finally:
        pin_bus.close()
        other_bus.close()
        master_bus.close()

print()
print('=' * 60)
print(f'通过 {PASSED} 项，失败 {FAILED} 项')
print('=' * 60)
sys.exit(0 if FAILED == 0 else 1)
