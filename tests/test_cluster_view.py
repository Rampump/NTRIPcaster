#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""S1.6 验收：master 侧的挂载点明细视图 + 按需回传字节流。

这一轮解决的是"分片之后 Web 有一半面板是空白"：

* STR 表、挂载点明细、速率/字节、每个站几个订阅 —— 数据在 shard 里，
  master 只有一张空表；
* 实时 RTCM 解析面板要的是**原始字节**，master 连一条数据都收不到。

对应两条机制：

1. shard 每秒 STATS 带 `mount_detail` / `subs`，master 汇总成
   `cluster_view.RemoteMountTable`，再由 `ShardMountView` 以
   `ConnectionManager` 的同名接口暴露给 Web（路由里不写 `if 分片`）。
2. master 发现自己在解析某个站时下发 `TAP_ON`，shard 把该站的字节流
   单发给 master；解析线程仍从 master 的 forwarder 订阅，一行都不用改。

跑法：`python tests/test_cluster_view.py`
"""
import json
import os
import socket
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

# 测试隔离：import src 之前必须把库和日志目录钉到临时位置，
# 否则会读（并写）开发机上的真实库。
_TMP = os.path.join(ROOT, '.stress_tmp', 'view_test')
os.makedirs(_TMP, exist_ok=True)
os.environ.setdefault('DATABASE_PATH', os.path.join(_TMP, 'test.db'))
os.environ.setdefault('LOG_DIR', os.path.join(_TMP, 'logs'))
os.makedirs(os.environ['LOG_DIR'], exist_ok=True)

from src import cluster_view, ntrip_bus  # noqa: E402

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


def detail(mount, **kw):
    row = {
        'mount_name': mount,
        'ip_address': '10.0.0.9',
        'user_agent': 'RTK-RECEIVER',
        'protocol_version': '2',
        'connect_time': time.time() - 100,
        'connect_datetime': '2026-12-01 10:00:00',
        'last_update': time.time(),
        'station_id': 1005,
        'lat': 39.9,
        'lon': 116.4,
        'height': 50.0,
        'country': 'CHN',
        'city': 'Beijing',
        'total_bytes': 1024,
        'total_messages': 20,
        'data_rate': 4096.0,
        'data_count': 20,
        'last_data_time': time.time(),
        'status': 'online',
        'str_data': f'STR;{mount};Beijing;RTCM 3.3;1005(10);0;GPS;2RTK;CHN;39.9;116.4;0;0;RTK;N;B;N;500;NO',
        'initial_str_generated': True,
        'final_str_generated': False,
        'uptime': 100.0,
        'shard': 0,
        '_ts': time.time(),
    }
    row.update(kw)
    return row


def main():
    print('=' * 60)
    print('1. 明细表：跨 shard 汇总与淘汰')
    print('=' * 60)

    table = cluster_view.RemoteMountTable()
    table.apply_stats(0, {'idx': 0, 'mount_detail': [detail('RTKGL')], 'subs': {'RTKGL': 3}})
    table.apply_stats(1, {'idx': 1, 'subs': {'RTKGL': 7}})
    table.apply_stats(2, {'idx': 2, 'subs': {}})

    mounts = table.mounts()
    check('owner shard 的明细可见', 'RTKGL' in mounts, str(list(mounts)))
    check('订阅数是跨 shard 求和（3+7）', mounts['RTKGL']['subscribers'] == 10,
          str(mounts.get('RTKGL', {}).get('subscribers')))
    check('明细字段完整（速率/字节/STR）',
          mounts['RTKGL']['data_rate'] == 4096.0
          and mounts['RTKGL']['total_bytes'] == 1024
          and mounts['RTKGL']['str_data'].startswith('STR;RTKGL'))
    check('内部时间戳不漏到 Web 层', '_ts' not in mounts['RTKGL'])

    print()
    print('=' * 60)
    print('2. 明细表：分批上报必须收齐才替换')
    print('=' * 60)

    table2 = cluster_view.RemoteMountTable()
    table2.apply_stats(0, {'idx': 0, 'mount_detail': [detail('A')]})
    before = set(table2.mounts())
    # 2 条帧，只到第 1 条：旧内容必须保留，不能变成"只剩一半"
    table2.apply_stats(0, {'idx': 0, 'mount_detail': [detail('B')],
                           'detail_part': 0, 'detail_parts': 2})
    mid = set(table2.mounts())
    check('分批未收齐时不替换（仍是旧集合）', mid == before, f'{before} -> {mid}')
    table2.apply_stats(0, {'idx': 0, 'mount_detail': [detail('C')],
                           'detail_part': 1, 'detail_parts': 2})
    after = set(table2.mounts())
    check('收齐后整体替换', after == {'B', 'C'}, str(after))

    print()
    print('=' * 60)
    print('3. 明细表：过期的 shard 不再采信')
    print('=' * 60)

    table3 = cluster_view.RemoteMountTable()
    table3.apply_stats(0, {'idx': 0, 'mount_detail': [detail('OLD')], 'subs': {'OLD': 1}})
    table3.apply_stats(1, {'idx': 1, 'mount_detail': [detail('NEW')], 'subs': {'NEW': 2}})
    # 手动把 shard 0 的时间戳拨到 10 秒前（超过 STALE_AFTER）
    with table3._lock:
        table3._shards[0]['ts'] = time.time() - 10
    names = set(table3.mounts())
    check('沉默的 shard 的明细被剔除', names == {'NEW'}, str(names))
    check('它的订阅数也不再计入', table3.connection_count('OLD') == 0,
          str(table3.connection_count('OLD')))

    print()
    print('=' * 60)
    print('4. ShardMountView：ConnectionManager 的同名接口')
    print('=' * 60)

    view = cluster_view.ShardMountView(table3)
    check('get_online_mounts', set(view.get_online_mounts()) == {'NEW'})
    check('get_mount_info', (view.get_mount_info('NEW') or {}).get('mount_name') == 'NEW')
    check('get_mount_str_data', view.get_mount_str_data('NEW').startswith('STR;NEW'))
    check('get_all_str_data', set(view.get_all_str_data()) == {'NEW'})
    split = view.get_all_str_data_split()
    check('get_all_str_data_split 结构', set(split) == {'local', 'external'})
    stats = view.get_mount_statistics('NEW')
    check('get_mount_statistics 字段对齐',
          stats['status'] == 'online' and stats['total_bytes'] == 1024
          and stats['source_type'] == 'local', str(stats))
    check('get_mount_connection_count', view.get_mount_connection_count('NEW') == 2)
    check('不存在的挂载点返回 None', view.get_mount_info('NOPE') is None)

    mlist = view.generate_mount_list()
    check('generate_mount_list 返回 STR 行', len(mlist) == 1 and mlist[0].startswith('STR;'))
    # 没有 str_data 的挂载点要按默认模板补一行（否则 STR 表里整行消失）
    table3.apply_stats(1, {'idx': 1,
                           'mount_detail': [detail('NEW', str_data='')],
                           'subs': {'NEW': 2}})
    mlist = view.generate_mount_list()
    check('缺 STR 的挂载点用默认模板补齐',
          len(mlist) == 1 and mlist[0].startswith('STR;NEW;') and 'RTCM 3.3' in mlist[0],
          str(mlist))

    sig = view.get_online_signature()
    check('get_online_signature 返回 (名字元组, 用户签名)',
          isinstance(sig, tuple) and len(sig) == 2 and 'NEW' in sig[0], str(sig))
    # S3 之后用户明细走 `RemoteUserTable`（shard 周期回传快照），不再恒为空。
    # 这里还没有任何快照，所以仍应是空表 —— 但**原因**变了：不是"不支持"，
    # 而是"这一轮还没拉"。真实的合并/过期语义由 test_shard_users.py 覆盖。
    check('没有快照时不返回假记录', view.get_online_users() == {})
    check('未知账号的连接数是 0（不是 None，前端直接拿去做算术）',
          view.get_user_connection_count('nobody') == 0)
    check('prune 是 no-op（master 没有连接可清）',
          view.prune_stale_connections('test') == 0)

    print()
    print('=' * 60)
    print('5. 外部挂载点：由 pin 上报，本机优先')
    print('=' * 60)

    table4 = cluster_view.RemoteMountTable()
    table4.apply_stats(0, {
        'idx': 0,
        'mount_detail': [detail('LOCAL')],
        'external_rows': [
            {'mount': 'EXT1', 'source_name': 'up1', 'str_line': 'STR;EXT1;...',
             'lat': 1.0, 'lon': 2.0, 'data_rate': 100.0, 'data_count': 3,
             'total_bytes': 500, 'status': 'external'},
            {'mount': 'LOCAL', 'source_name': 'up2', 'str_line': 'STR;LOCAL;stale',
             'lat': 0, 'lon': 0, 'data_rate': 0, 'data_count': 0,
             'total_bytes': 0, 'status': 'external'},
        ],
        'relays': {'EXT1': {'state': 'streaming', 'refs': 1}},
    })
    view4 = cluster_view.ShardMountView(table4)
    split4 = view4.get_all_str_data_split()
    check('外部挂载点出现在 external 分组', 'EXT1' in split4['external'])
    check('同名时本地优先（外部不覆盖）',
          'LOCAL' not in split4['external'] and 'LOCAL' in split4['local'])
    check('get_external_rows 供面板补齐', len(view4.get_external_rows()) == 2)
    check('relay 状态上报', view4.get_relay_status().get('EXT1', {}).get('state') == 'streaming')
    check('外部挂载点统计走 external 分支',
          (table4.statistics('EXT1') or {}).get('source_type') == 'external')

    print()
    print('=' * 60)
    print('6. 按需回传：TAP 帧不污染广播流的 seq')
    print('=' * 60)

    # 第 6、7 节要真开一条 unix dgram 总线。Windows 上的 AF_UNIX 不保证可用，
    # 而分片本身也只在 Linux 启用，所以这里整段跳过而不是让脚本崩在 make_pair。
    if not hasattr(socket, 'AF_UNIX'):
        print()
        print('SKIP：本平台无 AF_UNIX，跳过 TAP / 控制帧传输测试（第 6、7 节）')
        print()
        print(f'通过 {PASSED} 项，失败 {FAILED} 项')
        sys.exit(0 if FAILED == 0 else 1)


    def make_pair(shards=2, tag='tap'):
        ns = f'test.{tag}.{os.getpid()}'
        a = ntrip_bus.Bus(0, shards, ns).open()
        b = ntrip_bus.Bus(ntrip_bus.MASTER_IDX, shards, ns).open()
        return a, b, ns


    shard_bus, master_bus, ns = make_pair()
    try:
        shard_bus.publish_data('M1', b'frame-1')          # 广播（这里没有别的 shard，落空）
        shard_bus.publish_tap_data('M1', b'tap-1')
        shard_bus.publish_data('M1', b'frame-2')
        shard_bus.publish_tap_data('M1', b'tap-2')
        time.sleep(0.1)
        frames = master_bus.recv_batch(64)
        data_frames = [f for f in frames if f[0] == ntrip_bus.KIND_DATA]
        check('master 只收到 tap 帧（广播帧不发 master）',
              len(data_frames) == 2, str([f[1] for f in data_frames]))
        check('tap 帧的挂载点已解析', [f[4] for f in data_frames] == ['M1', 'M1'],
              str([f[4] for f in data_frames]))
        check('tap 帧的 sender 标成 master 专用通道',
              all(f[1] == ntrip_bus.MASTER_IDX for f in data_frames),
              str([f[1] for f in data_frames]))
        check('tap 帧的 seq 自成一路（1,2 而不是跳号）',
              [f[2] for f in data_frames] == [1, 2], str([f[2] for f in data_frames]))
        check('recv_batch 不把 tap 流记成 seq_gap', master_bus.seq_gap == 0,
              str(master_bus.seq_gap))
    finally:
        shard_bus.close()
        master_bus.close()

    print()
    print('=' * 60)
    print('7. 控制帧：TAP_ON / TAP_OFF / MOUNT_KICK 能到达 shard')
    print('=' * 60)

    # make_pair 返回的是 (shard 0, master)，别接反了
    shard_bus, master_bus, ns2 = make_pair(tag='ctl')
    try:
        ok = master_bus.publish_control(ntrip_bus.KIND_TAP_ON, 'M1')
        check('publish_control 发出至少一份', ok >= 1, str(ok))
        time.sleep(0.1)
        frames = shard_bus.recv_batch(16)
        kinds = [f[0] for f in frames]
        check('shard 收到 TAP_ON', ntrip_bus.KIND_TAP_ON in kinds, str(kinds))
        name, rest = ntrip_bus.split_name(frames[0][3])
        check('TAP_ON 带挂载点名', name == b'M1' and rest == b'', f'{name} {rest}')

        master_bus.publish_control(ntrip_bus.KIND_MOUNT_KICK, 'M1', 'renamed')
        time.sleep(0.1)
        frames = shard_bus.recv_batch(16)
        kick = [f for f in frames if f[0] == ntrip_bus.KIND_MOUNT_KICK]
        check('shard 收到 MOUNT_KICK', len(kick) == 1, str([f[0] for f in frames]))
        name, rest = ntrip_bus.split_name(kick[0][3])
        check('MOUNT_KICK 带原因', name == b'M1' and rest == b'renamed', f'{name} {rest}')
    finally:
        shard_bus.close()
        master_bus.close()

    print()
    print('=' * 60)
    print('7b. 删除/改名挂载点：master 下方指令而不是本地假装删除')
    print('=' * 60)

    calls = []
    cluster_view.set_kick_hook(lambda mount, reason: calls.append((mount, reason)))
    try:
        view.remove_mount_connection('LOCAL', 'renamed')
        check('remove_mount_connection 触发下发',
              calls == [('LOCAL', 'renamed')], str(calls))
        check('kick_mount 直接调用也通', cluster_view.kick_mount('X', 'deleted') is True)
        check('第二条也到了', calls[-1] == ('X', 'deleted'), str(calls))
        cluster_view.set_kick_hook(None)
        check('没有 hook 时 kick_mount 返回 False（分片没起来）',
              cluster_view.kick_mount('Y') is False)
        calls.clear()
        view.remove_mount_connection('Y', '')
        check('没有 hook 时删挂载点不报错、也不静默成功', calls == [], str(calls))
    finally:
        cluster_view.set_kick_hook(None)

    print()
    print('=' * 60)
    print('8. STATS 帧体量：明细分帧后仍能一次装下')
    print('=' * 60)

    big = cluster_view.RemoteMountTable()
    payload_sizes = []
    for chunk_start in range(0, 64, cluster_view.DETAIL_CHUNK):
        rows = [detail(f'MK{i}', str_data='STR;' + 'x' * 150)
                for i in range(chunk_start,
                               min(chunk_start + cluster_view.DETAIL_CHUNK, 64))]
        frame = {'idx': 0, 'mount_detail': rows,
                 'subs': {r['mount_name']: 1 for r in rows},
                 'detail_part': chunk_start // cluster_view.DETAIL_CHUNK,
                 'detail_parts': (64 + cluster_view.DETAIL_CHUNK - 1) // cluster_view.DETAIL_CHUNK}
        blob = json.dumps(frame, separators=(',', ':')).encode('utf-8')
        payload_sizes.append(len(blob))
        big.apply_stats(0, frame)
    check(f'单帧最大 {max(payload_sizes)}B，远小于 dgram 上限',
          max(payload_sizes) < 60000, str(max(payload_sizes)))
    check('64 个挂载点全部出现在视图里', len(big.mounts()) == 64, str(len(big.mounts())))

    print()
    print(f'通过 {PASSED} 项，失败 {FAILED} 项')
    return 0 if FAILED == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
