#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""S1.5 验收：名额拆分 + 挂载点下线的本地收尾。

这个文件覆盖两条**只有在真实事故里才会暴露**的规则：

1. **源站不能被客户端挤出局**
   连接上限是按 shard 平分的，客户端把某一片占满之后，落到这一片的源站
   连 accept 都过不去（握手前无法区分源站与客户端）。现场表现是"压测一切
   正常，接收机一重启挂载点就再也不上线"，然后全量订阅变 404。
   规则：客户端只能用 `上限 - 预留`，源站单独吃那 `预留`。

2. **挂载点下线要把本 shard 收干净**
   `connection._drop_mount_subscribers` 只把 `client_info['closed']` 置 True，
   而 `forwarder.drain_mount` 对 closed 直接 `continue` —— 没人消费这个标记。
   不补这一步，订阅端会挂着"永远没有数据"的连接直到 600 秒 idle 超时。
   分片下 pin 的那份清理只覆盖 1/N 订阅者，其余必须各 shard 自己做。

跑法：`python tests/test_shard_quota.py`
"""
import os
import socket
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


class FakeCluster:
    """最小 ClusterState 替身：只回答"挂载点还在不在线"与名额上限。"""

    shards = 1

    def __init__(self, online=False, limit=1000):
        self.online = online
        self._limit = limit
        self.off = None

    def mount_online(self, mount):
        return self.online

    def mount_available(self, mount):
        return self.online

    def connection_limit(self):
        return self._limit

    def admit(self, active):
        return active < self._limit

    def apply_mount_off(self, mount):
        self.off = mount

    def reserve(self, *a, **kw):
        return True, None, None

    def release(self, *a, **kw):
        return True


def main():
    tmpdir = tempfile.mkdtemp(prefix='ntrip_quota_')
    os.environ['DATABASE_PATH'] = os.path.join(tmpdir, 'q.db')
    os.environ['LOG_DIR'] = os.path.join(tmpdir, 'logs')
    os.environ.setdefault('NTRIP_CONFIG_FILE',
                          os.path.join(ROOT, 'config.ini.example'))
    os.makedirs(os.path.join(tmpdir, 'logs'), exist_ok=True)

    from src import config
    from src import forwarder
    from src.database import DatabaseManager
    from src import ntrip_reactor

    dm = DatabaseManager()
    dm.init_database()
    caster = ntrip_reactor.EpollNTRIPCaster(dm)
    caster._cluster = FakeCluster(limit=1000)

    old_max = config.MAX_CONNECTIONS
    old_reserve = getattr(config, 'IO_SOURCE_RESERVE', 0)
    config.MAX_CONNECTIONS = 1000
    config.IO_SOURCE_RESERVE = 0
    socks = []

    def make_sess(port=1):
        a, _b = socket.socketpair()
        socks.extend([a, _b])
        return ntrip_reactor.Session(a, ('127.0.0.1', port), a.fileno())

    try:
        print('--- 名额拆分 ---')
        reserve = caster._source_reserve()
        check('预留名额自动计算（1000//50=20 → 封顶 16）', reserve == 16, reserve)
        check('客户端只能用到 上限-预留', caster._client_limit() == 984,
              caster._client_limit())
        check('预留 + 客户端 = 总上限（总量语义没变）',
              reserve + caster._client_limit() == 1000)

        config.IO_SOURCE_RESERVE = 5
        check('配置能覆盖预留名额',
              caster._source_reserve() == 5 and caster._client_limit() == 995,
              (caster._source_reserve(), caster._client_limit()))

        caster._cluster = FakeCluster(limit=200)
        config.IO_SOURCE_RESERVE = 0
        check('小上限时预留仍在 [2,16]',
              2 <= caster._source_reserve() <= 16, caster._source_reserve())
        caster._cluster = FakeCluster(limit=1000)

        print('--- 角色计数 ---')
        sess_a = make_sess()
        sess_a.username = 'u1'
        sess_a.connection_id = 'c1'
        sess_b = make_sess()
        sess_b.username = 'u1'
        sess_b.connection_id = 'c2'

        caster._count_client(sess_a)
        caster._count_client(sess_b)
        check('两条连接 → 连接数 +2', caster.client_connections == 2,
              caster.client_connections)
        check('同一账号只算一个在线用户', len(caster._username_live) == 1,
              caster._username_live)
        caster._uncount_client(sess_a)
        caster._uncount_client(sess_b)
        check('减到 0 后账号从集合里摘掉',
              caster.client_connections == 0 and not caster._username_live,
              caster._username_live)

        print('--- 名额判定 ---')
        caster.client_connections = caster._client_limit()
        check('客户端配额满 → 拒绝', not caster._admit_client())
        caster.client_connections = caster._client_limit() - 1
        check('差一个 → 放行', caster._admit_client())
        caster.source_connections = caster._source_reserve()
        check('源站预留用满 → 拒绝', not caster._admit_source())
        caster.source_connections = 0
        check('客户端占满时源站仍有位置',
              caster._admit_source()
              and caster.client_connections == caster._client_limit() - 1)

        print('--- 挂载点下线：本地收尾 ---')
        fw = forwarder.get_forwarder()
        fw.set_event_driven(True)
        client = make_sess(3)
        client.role = 'client'
        client.mount = 'MD'
        client.username = 'u9'
        client.connection_id = 'c9'
        caster._sessions[client.fd] = client
        caster.active_connections = 1
        caster.client_connections = 1
        caster._username_live = {'u9': 1}

        fw.create_mount_buffer('MD')
        buf = fw.mount_buffers.get('MD')

        # 源站还在线（宽限期内已经重连）→ 不许动
        caster._cluster = FakeCluster(online=True)
        caster._schedule_mount_down('MD', buf)
        caster._process_dead_buffers(time.monotonic() + 100)
        check('宽限期内源站已回来 → 保留缓冲区',
              fw.mount_buffers.get('MD') is buf)
        check('宽限期内源站已回来 → 不踢订阅者', not client.closing)

        # 源站真的没了 → 删缓冲区 + 踢本 shard 的订阅
        caster._cluster = FakeCluster(online=False)
        caster._schedule_mount_down('MD', buf)
        check('同一挂载点只排一次队', len(caster._dead_buffers) == 1,
              caster._dead_buffers)
        # +100 秒：必须超过 MOUNT_RECONNECT_GRACE 的任何合理取值
        caster._process_dead_buffers(time.monotonic() + 100)
        check('挂载点确实下线 → 本地缓冲区被删除',
              fw.mount_buffers.get('MD') is None)
        check('挂载点确实下线 → 本 shard 订阅被断开', client.closing)
        check('离线踢人单独计数（不混进 Web 主动踢）',
              caster.mount_offline_kicks == 1 and caster.kicked == 0,
              (caster.mount_offline_kicks, caster.kicked))
        check('统计里能看到这个计数',
              caster.get_performance_stats().get('mount_offline_kicks') == 1)

        print('--- 非 pin shard：总线 MOUNT_OFF ---')
        from src import ntrip_bus

        frames = [(ntrip_bus.KIND_MOUNT_OFF, 0, 0,
                   memoryview(b'MOUNTX\x00done'), None)]

        class FakeBus:
            def recv_batch(self, n):
                return [frames.pop()] if frames else []

            def stats(self):
                return {}

        caster._bus = FakeBus()
        caster._cluster = FakeCluster(online=False)
        fw.create_mount_buffer('MOUNTX')
        caster._on_bus_readable()
        check('总线 MOUNT_OFF 改了本地视图',
              caster._cluster.off == 'MOUNTX', caster._cluster.off)
        check('非 pin shard 也为下线排了队',
              len(caster._dead_buffers) == 1, caster._dead_buffers)
        caster._process_dead_buffers(time.monotonic() + 100)
        check('非 pin shard 的残留缓冲区被删除',
              fw.mount_buffers.get('MOUNTX') is None)
    finally:
        config.MAX_CONNECTIONS = old_max
        config.IO_SOURCE_RESERVE = old_reserve
        for s in socks:
            try:
                s.close()
            except OSError:
                pass

    print()
    print(f'PASS={PASSED} FAIL={FAILED}')
    return 1 if FAILED else 0


if __name__ == '__main__':
    sys.exit(main())
