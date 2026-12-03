#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""S3 验收：分片下的"在线用户明细"（跨进程连接表）。

## 这一轮解决什么

分片之后客户端散在各 shard 上，master 没有连接表，于是 Web 上：

* 用户管理页的"连接数"是 0，悬停看不到用的哪些挂载点、来源 IP；
* `/api/connections` 整页空白，而顶部"在线连接"是真实数字 —— 同一页面两套口径；
* 改口令/删用户后旧会话还在收数据（踢不动，因为 master 的 forwarder 是空的）。

对应两条机制：

1. shard 每 `[io] user_sync_interval`（默认 5s）把**整份**在线连接快照
   （紧凑数组，分帧）回给 master，master 按 shard 分桶、收齐才替换；
2. Web 的改口令/删用户 → `KIND_USER_KICK` 广播 → 持有 socket 的 shard
   真的 `_release_session`。

为什么是"周期全量"而不是"增量事件"：总线是 `SOCK_DGRAM`，增量丢一帧
就是"这条连接永远在线"，还得再写一套补偿；全量丢一帧只是这一轮不更新。

跑法：`python tests/test_shard_users.py`
"""
import json
import os
import sys
import time
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

# 测试隔离：import src 之前必须把库和日志目录钉到临时位置（同其它用例）
_TMP = os.path.join(ROOT, '.stress_tmp', 'users_test')
os.makedirs(_TMP, exist_ok=True)
os.environ.setdefault('DATABASE_PATH', os.path.join(_TMP, 'test.db'))
os.environ.setdefault('LOG_DIR', os.path.join(_TMP, 'logs'))
os.makedirs(os.environ['LOG_DIR'], exist_ok=True)

from src import cluster_view, ntrip_bus  # noqa: E402
from src import ntrip_reactor  # noqa: E402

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


def row(cid, user, mount='M1', ip='10.0.0.1', ctime=1700000000.0,
        cdt='2026-01-01 00:00:00', last=None, sent=100, closed=False):
    """按 `ntrip_bus.USER_ROW_FIELDS` 的顺序造一行"""
    return [cid, user, mount, ip, ctime, cdt,
            last if last is not None else ctime + 1, sent, closed]


def section(title):
    print()
    print('=' * 60)
    print(title)
    print('=' * 60)


# ============================================================ 1. 表语义


def main():
    section('1. RemoteUserTable：分帧收齐才替换')

    table = cluster_view.RemoteUserTable()
    table.apply_reply(0, {'req': 1, 'part': 0, 'parts': 2,
                          'rows': [row('c1', 'bob'), row('c2', 'bob')]})
    check('只收到第 1 帧时不替换（不会闪半张表）',
          table.count() == 0, str(table.stats()))

    table.apply_reply(0, {'req': 1, 'part': 1, 'parts': 2,
                          'rows': [row('c3', 'amy')]})
    check('收齐后整桶替换', table.count() == 3, str(table.stats()))
    check('按账号分组正确',
          sorted(table.users()) == ['amy', 'bob'], str(list(table.users())))

    table.apply_reply(0, {'req': 2, 'part': 0, 'parts': 1, 'rows': [row('c4', 'bob')]})
    check('单帧快照直接替换（不需要凑 parts）',
          table.count() == 1 and table.connections('bob')[0]['connection_id'] == 'c4',
          str(table.stats()))

    # 分帧序号从 0 重来时旧缓冲必须丢掉，否则会把上一轮的半截拼进来
    table.apply_reply(0, {'req': 3, 'part': 0, 'parts': 3, 'rows': [row('x1', 'eve')]})
    table.apply_reply(0, {'req': 3, 'part': 0, 'parts': 2, 'rows': [row('x2', 'eve')]})
    table.apply_reply(0, {'req': 3, 'part': 1, 'parts': 2, 'rows': [row('x3', 'eve')]})
    check('parts 变化时重置缓冲（不混入上一轮）',
          table.count() == 2 and {c['connection_id'] for c in table.connections('eve')}
          == {'x2', 'x3'}, str(table.count()))

    # 新一轮的首帧到达时，如果上一轮的尾帧迟到，两轮绝不能拼在一起
    table.apply_reply(0, {'req': 10, 'part': 0, 'parts': 2, 'rows': [row('r1', 'eve')]})
    table.apply_reply(0, {'req': 9, 'part': 1, 'parts': 2, 'rows': [row('old', 'eve')]})
    check('迟到的旧 req 尾帧被丢弃（不是拼进新快照）',
          table.connections('eve')[0]['connection_id'] != 'old', str(table.stats()))
    table.apply_reply(0, {'req': 10, 'part': 1, 'parts': 2, 'rows': [row('r2', 'eve')]})
    check('收齐新 req 后是干净的两条',
          sorted(c['connection_id'] for c in table.connections('eve')) == ['r1', 'r2'],
          str([c['connection_id'] for c in table.connections('eve')]))

    section('2. RemoteUserTable：跨 shard 合并 / 坏行 / 截断')

    table2 = cluster_view.RemoteUserTable()
    table2.apply_reply(0, {'req': 1, 'part': 0, 'parts': 1,
                           'rows': [row('a1', 'bob', mount='M1')]})
    table2.apply_reply(1, {'req': 1, 'part': 0, 'parts': 1,
                           'rows': [row('b1', 'bob', mount='M2')]})
    check('同一账号在两个 shard 的连接被合并',
          len(table2.connections('bob')) == 2,
          str(table2.connections('bob')))
    check('合并后按接入时间排序',
          [c['connection_id'] for c in table2.connections('bob')] == ['a1', 'b1'],
          str([c['connection_id'] for c in table2.connections('bob')]))
    check('count 是跨 shard 求和', table2.count() == 2)

    # 字段数不符的行必须丢掉：按位置猜字段会把 IP 显示成挂载点名
    table2.apply_reply(1, {'req': 2, 'part': 0, 'parts': 1,
                           'rows': [row('b2', 'bob'), ['too', 'short']]})
    check('字段数不符的行被丢弃（不按位置猜）',
          table2.count() == 2, str(table2.stats()))
    check('空 username 的行被丢弃',
          table2.apply_reply(1, {'req': 3, 'part': 0, 'parts': 1,
                                 'rows': [['c', '', 'M', 'ip', 1, 't', 2, 3, False]]})
          and table2.count() == 1, str(table2.stats()))
    check('被丢掉整桶的那个 shard 不会留下空壳用户',
          table2.users() == {'bob': table2.connections('bob')},
          str(table2.stats()))

    table2.apply_reply(2, {'req': 4, 'part': 0, 'parts': 1,
                           'rows': [row('t1', 'ted')], 'truncated': 1})
    check('截断标记一路保留到 stats', table2.stats()['truncated'] is True,
          str(table2.stats()))
    table2.apply_reply(2, {'req': 5, 'part': 0, 'parts': 1,
                           'rows': [row('t2', 'ted')]})
    check('恢复正常量级后截断标记被清掉（每轮覆盖，不是 or 累积）',
          table2.stats()['truncated'] is False, str(table2.stats()))

    section('3. RemoteUserTable：过期淘汰与 shard 下线')

    table3 = cluster_view.RemoteUserTable()
    table3.apply_reply(0, {'req': 1, 'part': 0, 'parts': 1, 'rows': [row('s1', 'kim')]})
    check('刚上报的 shard 被采信', table3.count() == 1)
    with table3._lock:                      # 直接把时间戳往回拨，比 sleep 20s 快
        table3._shards[0]['ts'] = time.time() - cluster_view.USER_STALE_AFTER - 1
    check('沉默超过 USER_STALE_AFTER 的 shard 不再采信',
          table3.count() == 0, str(table3.stats()))
    table3.apply_reply(0, {'req': 2, 'part': 0, 'parts': 1, 'rows': [row('s2', 'kim')]})
    table3.drop_shard(0)
    check('drop_shard 清掉整桶', table3.count() == 0, str(table3.stats()))

    # ============================================================ 4. 视图接口
    section('4. ShardMountView：ConnectionManager 的同名用户接口')

    mounts = cluster_view.RemoteMountTable()
    users = cluster_view.RemoteUserTable()
    view = cluster_view.ShardMountView(mounts, users)
    users.apply_reply(0, {'req': 1, 'part': 0, 'parts': 1, 'rows': [
        row('v1', 'bob', mount='M1', ip='192.0.2.10', ctime=1700000000.0,
            cdt='2026-01-01 00:00:00'),
        row('v2', 'bob', mount='M2', ip='192.0.2.11', ctime=1700000100.0,
            cdt='2026-01-01 00:01:40'),
        row('v3', 'amy', mount='M1', ip='192.0.2.12'),
    ]})

    online = view.get_online_users()
    check('get_online_users 返回 {账号: [连接]}',
          sorted(online) == ['amy', 'bob'] and len(online['bob']) == 2,
          str({k: len(v) for k, v in online.items()}))
    check('连接记录形状与 ConnectionManager 一致',
          set(online['bob'][0]) == {
              'connection_id', 'username', 'mount_name', 'ip_address',
              'user_agent', 'protocol_version', 'connect_time',
              'connect_datetime', 'last_activity', 'bytes_sent', 'closed'},
          str(sorted(online['bob'][0])))
    check('get_user_connection_count 走索引（不是扫描整张表）',
          view.get_user_connection_count('bob') == 2)
    check('未知账号返回 0 而不是 None',
          view.get_user_connection_count('nobody') == 0)
    check('get_user_connect_time 取最新一条的接入时间',
          view.get_user_connect_time('bob') == '2026-01-01 00:01:40',
          str(view.get_user_connect_time('bob')))
    check('离线账号的 connect_time 是 None',
          view.get_user_connect_time('nobody') is None)
    check('list_user_connections 的字段够排查用（id/短 id/挂载点/IP/空闲秒）',
          {'connection_id', 'short_id', 'mount_name', 'ip_address',
           'idle_seconds'} <= set(view.list_user_connections('bob')[0]),
          str(sorted(view.list_user_connections('bob')[0])))
    sig = view.get_online_signature()
    check('get_online_signature 的用户部分是真实 (账号, 连接数)',
          sig[1] == (('amy', 1), ('bob', 2)), str(sig[1]))
    check('get_statistics 的 users 与单进程同形（逐连接明细列表）',
          view.get_statistics()['total_connections'] == 3
          and len(view.get_statistics()['users']) == 3,
          str(view.get_statistics()['users'])[:120])
    check('用户表诊断口径单独挂在 users_table 上',
          view.get_statistics()['users_table']['connections'] == 3,
          str(view.get_statistics()['users_table']))

    section('5. 踢账号：分片下必须是广播，不是本地 no-op')

    kicked = []
    cluster_view.set_user_kick_hook(lambda u, r='x': kicked.append((u, r)) or 0)
    view.force_disconnect_user('bob')
    check('force_disconnect_user 触发了下发 hook（带默认 reason）',
          kicked == [('bob', 'user_kicked')], str(kicked))
    cluster_view.set_user_kick_hook(None)
    check('没有 hook 时返回 0 而不是抛异常',
          view.force_disconnect_user('bob') == 0)

    # ============================================================ 6. shard 侧
    section('6. shard 侧：快照行格式与分帧体积')


    class FakeCM:
        def __init__(self, users_map):
            self._users = users_map

        def get_online_users(self):
            return self._users


    def fake_reactor():
        """绕过 __init__：这些方法只用到 `_bus`，不需要 selector/socket。"""
        obj = ntrip_reactor.EpollNTRIPCaster.__new__(ntrip_reactor.EpollNTRIPCaster)
        obj._bus = None
        return obj


    reactor = fake_reactor()
    big_map = {}
    for i in range(3000):
        user = f'user{i // 10}'
        big_map.setdefault(user, []).append({
            'connection_id': f'{user}_MOUNT_{1700000000 + i}_ab12cd',
            'username': user,
            'mount_name': 'MOUNT_POINT_NAME',
            'ip_address': f'192.0.2.{i % 250}',
            'connect_time': 1700000000.0 + i,
            'connect_datetime': '2026-01-01 00:00:00',
            'last_activity': 1700000001.0 + i,
            'bytes_sent': 123456,
            'closed': False,
            'client_socket': object(),      # 必须被剔除
        })

    with mock.patch.object(ntrip_reactor.connection, 'get_connection_manager',
                           lambda: FakeCM(big_map)):
        rows, truncated = reactor._user_rows()

    check('行数等于本 shard 连接数', len(rows) == 3000, str(len(rows)))
    check('未触发截断（3000 < USERS_MAX_ROWS）', truncated is False)
    check('每行字段数与协议契约一致',
          all(len(r) == len(ntrip_bus.USER_ROW_FIELDS) for r in rows))
    check('行里全是可 JSON 序列化的标量（混进 socket 会让整帧发不出去）',
          all(isinstance(v, (str, int, float, bool)) for r in rows for v in r))
    check('行里没有 socket 字段（9 列，最后是 closed）',
          len(rows[0]) == 9 and rows[0][-1] is False, str(rows[0]))

    chunks = reactor._split_user_rows(rows)
    sizes = [len(json.dumps(c, separators=(',', ':')).encode()) for c in chunks]
    check(f'分成 {len(chunks)} 帧', len(chunks) > 1, str(len(chunks)))
    check(f'最大帧 {max(sizes)}B 远小于 dgram 上限 65536',
          max(sizes) < ntrip_bus.USERS_FRAME_BYTES, str(max(sizes)))
    check('所有行都被分到某一帧（不丢行）',
          sum(len(c) for c in chunks) == len(rows),
          f'{sum(len(c) for c in chunks)}/{len(rows)}')
    check('空表也能回一帧（master 需要知道"这个 shard 是 0 条"，不是超时）',
          reactor._split_user_rows([]) == [[]])

    section('7. shard 侧：_reply_users 正确分帧下发')


    class FakeBus:
        def __init__(self):
            self.reps = []

        def publish_users_rep(self, req, part, parts, rows, truncated=False):
            self.reps.append((req, part, parts, rows, truncated))
            return 1


    bus = FakeBus()
    reactor._bus = bus
    with mock.patch.object(ntrip_reactor.connection, 'get_connection_manager',
                           lambda: FakeCM(big_map)):
        reactor._reply_users(77)

    check('每帧都带同一个 req（master 靠它丢弃过期应答）',
          all(r[0] == 77 for r in bus.reps), str([r[0] for r in bus.reps[:3]]))
    check('part 从 0 连续到 parts-1',
          [r[1] for r in bus.reps] == list(range(len(bus.reps))),
          str([r[1] for r in bus.reps]))
    check('每帧的 parts 都相同',
          all(r[2] == len(bus.reps) for r in bus.reps), str([r[2] for r in bus.reps]))

    # ============================================================ 8. 总线协议
    section('8. 总线：USERS_REQ / USERS_REP 帧')

    if not ntrip_bus.bus_available():
        print()
        print('SKIP：本平台无 unix dgram（分片本就不会启用），跳过传输测试')
    else:
        ns = f'test.users.{os.getpid()}'
        shard_bus = ntrip_bus.Bus(0, 2, ns).open()
        master_bus = ntrip_bus.Bus(ntrip_bus.MASTER_IDX, 2, ns).open()
        try:
            ok = master_bus.publish_users_req(42)
            check('REQ 广播出去至少一份', ok >= 1, str(ok))
            time.sleep(0.1)
            frames = shard_bus.recv_batch(8)
            reqs = [f for f in frames if f[0] == ntrip_bus.KIND_USERS_REQ]
            check('shard 收到 USERS_REQ', len(reqs) == 1, str([f[0] for f in frames]))
            check('payload 是可解析的 req 序号',
                  int(bytes(reqs[0][3]).decode()) == 42, str(reqs[0][3]))

            shard_bus.publish_users_rep(42, 1, 3, [row('z1', 'bob')], True)
            time.sleep(0.1)
            frames = master_bus.recv_batch(8)
            reps = [f for f in frames if f[0] == ntrip_bus.KIND_USERS_REP]
            check('master 收到 USERS_REP', len(reps) == 1, str([f[0] for f in frames]))
            doc = json.loads(bytes(reps[0][3]).decode())
            check('REP 体是 {req, part, parts, rows, truncated}',
                  doc['req'] == 42 and doc['part'] == 1 and doc['parts'] == 3
                  and doc['rows'] == [row('z1', 'bob')] and doc.get('truncated') == 1,
                  str(doc)[:120])
            check('帧头的 shard 就是发送者（master 靠它分桶）',
                  reps[0][1] == 0, str(reps[0][1]))
        finally:
            shard_bus.close()
            master_bus.close()

    section('9. get_statistics 与单进程同形状（首页「在线 RTK 基准站」列表）')

    from src import cluster_view as cv_mod

    cv_mod.reset_mount_table()
    stat_table = cv_mod.init_mount_table()
    stat_view = cv_mod.get_mount_view()
    stat_users = cv_mod.get_user_table()

    stat_table.apply_stats(0, {
        'subs': {'RTKGL': 2}, 'detail_parts': 1, 'detail_part': 0,
        'mount_detail': [{
            'mount_name': 'RTKGL', 'ip_address': '192.0.2.19', 'uptime': 30.0,
            'data_count': 45, 'total_bytes': 4096, 'total_messages': 45,
            'data_rate': 960.0, 'status': 'online', 'shard': 0,
            'final_str_generated': True, 'str_data': 'STR;RTKGL',
        }],
    })
    stat_users.apply_reply(0, {'req': 1, 'part': 0, 'parts': 1,
                               'rows': [row('s1', 'bob', 'RTKGL')]})

    stats = stat_view.get_statistics()
    check('total_mounts 与卡片口径一致', stats.get('total_mounts') == 1, str(stats.get('total_mounts')))
    check('mounts 是列表且带挂载点名（列表不再空白）',
          isinstance(stats.get('mounts'), list) and stats['mounts']
          and stats['mounts'][0].get('mount_name') == 'RTKGL',
          str(stats.get('mounts'))[:120])
    check('每行的 user_count 来自用户快照（不是 0）',
          stats['mounts'][0].get('user_count') == 1, str(stats['mounts'][0]))
    check('字段与 ConnectionManager 对齐',
          {'mount_name', 'ip_address', 'uptime', 'data_count', 'total_bytes',
           'total_messages', 'data_rate', 'user_count', 'status', 'source_type',
           'str_generated'} <= set(stats['mounts'][0]), str(sorted(stats['mounts'][0])))
    check('users / total_connections 也从快照来',
          stats.get('total_users') == 1 and stats.get('total_connections') == 1,
          str((stats.get('total_users'), stats.get('total_connections'))))
    check('保留 users_table 诊断口径', 'users_table' in stats, str(stats.keys()))

    print()
    print('=' * 60)
    print(f'通过 {PASSED} 项，失败 {FAILED} 项')
    print('=' * 60)
    return 0 if FAILED == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
