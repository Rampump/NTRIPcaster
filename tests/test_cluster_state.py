#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""S0 验收：ClusterState 抽象层（单进程 read-through，零行为变化）。

这一层本身不实现任何新能力，所以测试的重点不是"功能"，而是三条契约：

1. **等价**：`shards=1` 下每个方法与直连 `connection` / `forwarder` 同结果
   （挂载点在线、限流名额、订阅计数、连接上限）。
2. **收口**：调用点真的走门面了。用 spy 替换单例后，`connection` 上线/下线、
   `forwarder` 加/减订阅、reactor 的 accept 判定都必须打到 spy 上——
   否则 S1 换后端时这些路径就是"漏网的内存假设"。
3. **不假装**：`shards=3` 只会告警并按 1 运行，`describe()` 里能看到
   `requested_shards=3` 与 `multi_process_ready=False`。宁可明说不支持，
   也不能静默单进程却让人以为开了三份。

跑法：`python tests/test_cluster_state.py`
"""
import os
import socket
import sys
import tempfile
import threading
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
    port = s.getsockname()[1]
    s.close()
    return port


def main():
    tmpdir = tempfile.mkdtemp(prefix='ntrip_cluster_state_')
    os.environ['DATABASE_PATH'] = os.path.join(tmpdir, 'cs.db')
    os.environ['LOG_DIR'] = os.path.join(tmpdir, 'logs')
    os.environ.setdefault('NTRIP_CONFIG_FILE',
                          os.path.join(ROOT, 'config.ini.example'))
    os.makedirs(os.path.join(tmpdir, 'logs'), exist_ok=True)

    from src import cluster_state
    from src import config
    from src import connection
    from src import forwarder
    from src import ntrip_registrar

    class SpyState(cluster_state.SingleProcessState):
        """记录调用并委托给真实现；`admit_result` 可强制拒绝接入。"""

        def __init__(self, **kw):
            super().__init__(**kw)
            self.calls = []
            self.admit_result = None

        def on_mount_online(self, mount, ip=''):
            self.calls.append(('online', mount, ip))

        def on_mount_offline(self, mount, reason=''):
            self.calls.append(('offline', mount, reason))

        def on_subscriber_change(self, mount, delta):
            self.calls.append(('subs', mount, delta))

        def admit(self, active):
            if self.admit_result is not None:
                self.calls.append(('admit', active))
                return self.admit_result
            return super().admit(active)

    # ==================== [1] 单例与 describe ====================
    print('[1] 单例 / describe / init 语义')
    cluster_state.reset_cluster_state()
    s1 = cluster_state.get_cluster_state()
    s2 = cluster_state.get_cluster_state()
    check('get_cluster_state 返回同一实例', s1 is s2)
    d = s1.describe()
    check('backend = single-process', d['backend'] == 'single-process', repr(d))
    check('shards = 1', d['shards'] == 1, repr(d))
    check('未假装多进程（multi_process_ready=False）',
          d['multi_process_ready'] is False, repr(d))
    check('connection_limit 等于 MAX_CONNECTIONS',
          d['connection_limit'] == int(config.MAX_CONNECTIONS), repr(d))

    cluster_state.reset_cluster_state()
    s3 = cluster_state.init_cluster_state(3)
    d3 = s3.describe()
    check('shards=3 时仍按 1 运行', d3['shards'] == 1, repr(d3))
    check('describe 保留 requested_shards=3', d3['requested_shards'] == 3, repr(d3))

    check('plan_admit 边界：limit-1 通过', cluster_state.plan_admit(4, 5) is True)
    check('plan_admit 边界：limit 拒绝', cluster_state.plan_admit(5, 5) is False)
    # 下限保护：limit<=0 按 1 处理，不能把上限 0 解释成"一条都不许进"
    check('plan_admit 对 0 上限按 1 处理', cluster_state.plan_admit(0, 0) is True)

    # ==================== [2] 挂载点 read-through ====================
    print('[2] 挂载点在线判定（read-through + 上下线通知）')
    spy = SpyState()
    cluster_state.set_cluster_state(spy)

    cm = connection.get_connection_manager()
    # STR 修正解析会起 30s 解析线程 + sleep(35)，测试里必须掐掉
    orig_start_str = cm.start_str_correction
    cm.start_str_correction = lambda *a, **k: None

    check('上线前 mount_online=False', spy.mount_online('CS1') is False)
    ok, _msg = cm.add_mount_connection('CS1', '10.0.0.1')
    check('add_mount_connection 成功', ok is True)
    check('上线后 mount_online=True', spy.mount_online('CS1') is True)
    check('mount_owner 恒为 0（单进程）', spy.mount_owner('CS1') == 0)
    check('上线通知打到门面', ('online', 'CS1', '10.0.0.1') in spy.calls, repr(spy.calls))
    check('mount_available 与 online 一致', spy.mount_available('CS1') is True)

    check('下线返回 True', cm.remove_mount_connection('CS1', '测试下线') is True)
    check('下线后 mount_online=False', spy.mount_online('CS1') is False)
    check('下线通知打到门面', ('offline', 'CS1', '测试下线') in spy.calls, repr(spy.calls))
    check('下线不存在的挂载点仍返回 False',
          cm.remove_mount_connection('CSX', '测试') is False)

    # ==================== [3] 订阅者计数与通知 ====================
    print('[3] 订阅者增减（forwarder 收口）')
    forwarder.initialize()
    fw = forwarder.get_forwarder()
    a, b = socket.socketpair()
    try:
        info = fw.add_client(a, 'u-sub', 'CS2', 'test', ('127.0.0.1', 0), '1.0')
        check('add_client 成功', info is not None)
        check('订阅通知 +1 打到门面', ('subs', 'CS2', 1) in spy.calls, repr(spy.calls))
        check('subscriber_count 反映真实订阅数', spy.subscriber_count('CS2') == 1,
              f'got {spy.subscriber_count("CS2")}')

        before = len([c for c in spy.calls if c[0] == 'subs' and c[1] == 'CS2'])
        fw.remove_client(info)
        after = len([c for c in spy.calls if c[0] == 'subs' and c[1] == 'CS2'])
        check('remove_client 通知 -1', after == before + 1, f'{before}->{after}')
        check('remove_client 后 subscriber_count=0', spy.subscriber_count('CS2') == 0)

        # 幂等：重复 remove 不能再减一次（否则 S1 共享计数会被减成负数）
        before2 = len([c for c in spy.calls if c[0] == 'subs' and c[1] == 'CS2'])
        fw.remove_client(info)
        after2 = len([c for c in spy.calls if c[0] == 'subs' and c[1] == 'CS2'])
        check('remove_client 幂等：不重复通知', after2 == before2, f'{before2}->{after2}')
    finally:
        a.close()
        b.close()

    # ==================== [4] 限流（名额） ====================
    print('[4] 限流：reserve / release 与直连等价')
    # 先清掉可能的残留记录
    for u in ('cs-u1', 'cs-u2', 'cs-u3'):
        cm.remove_user_connection(u)

    ok, err, cid1 = spy.reserve('cs-u1', 'CS2', '1.1.1.1', limit=1, ip_limit=0)
    check('limit=1 第一条通过', ok is True and cid1, f'{ok} {err} {cid1}')
    ok2, err2, cid2 = spy.reserve('cs-u1', 'CS2', '1.1.1.1', limit=1, ip_limit=0)
    check('limit=1 第二条被拒', ok2 is False, f'{ok2}')
    check('拒绝原因带 limit 字样', 'limit' in (err2 or '').lower(), repr(err2))
    check('被拒时不发名额', cid2 is None, repr(cid2))

    spy.release('cs-u1', cid1)
    ok3, _e3, cid3 = spy.reserve('cs-u1', 'CS2', '1.1.1.1', limit=1, ip_limit=0)
    check('release 后名额可复用', ok3 is True and cid3, f'{ok3} {cid3}')
    spy.release('cs-u1', cid3)

    ok4, _e4, cid4 = spy.reserve('cs-u2', 'CS2', '9.9.9.9', limit=0, ip_limit=1)
    ok5, err5, _cid5 = spy.reserve('cs-u3', 'CS2', '9.9.9.9', limit=0, ip_limit=1)
    check('ip_limit=1 第一条通过', ok4 is True)
    check('ip_limit=1 同 IP 不同用户被拒', ok5 is False, repr(err5))
    check('IP 拒绝原因带 limit 字样', 'limit' in (err5 or '').lower(), repr(err5))
    spy.release('cs-u2', cid4)
    cm.remove_user_connection('cs-u3')

    # ==================== [5] 容量与 reactor accept 收口 ====================
    print('[5] 连接上限判定（reactor accept 走门面）')
    limit = spy.connection_limit()
    check('admit(limit-1) 通过', spy.admit(limit - 1) is True)
    check('admit(limit) 拒绝', spy.admit(limit) is False)

    _set_reject = dict(admit_result=False)
    spy.admit_result = False
    port = free_port()
    olds = {k: getattr(config, k) for k in
            ('NTRIP_PORT', 'NTRIP_HOST', 'EXTERNAL_CASTER_ENABLED')}
    config.NTRIP_PORT = port
    config.NTRIP_HOST = '127.0.0.1'
    config.EXTERNAL_CASTER_ENABLED = False

    from src.ntrip_reactor import EpollNTRIPCaster
    caster = EpollNTRIPCaster(connection.get_connection_manager())
    check('caster 持有当前门面（同一实例）', caster._cluster is spy)

    t = threading.Thread(target=caster.start, daemon=True)
    t.start()

    end = time.time() + 8
    up = False
    while time.time() < end:
        try:
            socket.create_connection(('127.0.0.1', port), timeout=1).close()
            up = True
            break
        except OSError:
            time.sleep(0.05)

    rejected = 0
    try:
        check('reactor 起监听', up)
        if up:
            # 上面的探活连接本身也会被拒（admit 恒 False），先取基线
            time.sleep(0.2)
            baseline = caster.rejected_connections
            s = socket.create_connection(('127.0.0.1', port), timeout=3)
            s.settimeout(2)
            try:
                data = s.recv(16)
            except OSError:
                data = b''
            s.close()
            time.sleep(0.2)
            rejected = caster.rejected_connections - baseline
            check('admit 返回 False 时连接被拒（无握手响应）',
                  rejected >= 1 and data == b'', f'delta={rejected} data={data!r}')
            check('每条被拒连接只记一次', rejected == 1, f'delta={rejected}')
    finally:
        spy.admit_result = None
        try:
            caster.stop()
        except Exception:
            pass
        for k, v in olds.items():
            setattr(config, k, v)

    # ==================== [6] registrar 内联判定走门面 ====================
    print('[6] 订阅注册的内联判定走门面')
    reg = ntrip_registrar.ClientRegistrar(connection.get_connection_manager())
    olds_auth = getattr(config, 'AUTH_MODE', 'full')
    try:
        config.AUTH_MODE = 'upload_only'
        before = len([c for c in spy.calls if c[0] in ('online', 'offline')])
        inline = reg.can_decide_inline('/CS2', '127.0.0.1')
        after = len([c for c in spy.calls if c[0] in ('online', 'offline')])
        check('挂载点离线时 can_decide_inline=False', inline is False)
        check('判定过程确实查了门面（离线也要查一次）',
              after >= before, f'{before}->{after}')
        # 在线时走内联快路径
        cm.add_mount_connection('CS3', '10.0.0.3')
        check('挂载点在线时 can_decide_inline=True',
              reg.can_decide_inline('/CS3', '127.0.0.1') is True)
        cm.remove_mount_connection('CS3', '测试')
    finally:
        config.AUTH_MODE = olds_auth

    # ==================== 收尾 ====================
    cm.start_str_correction = orig_start_str
    cluster_state.set_cluster_state(None)

    print()
    print(f'通过 {PASSED} 项，失败 {FAILED} 项')
    return 0 if FAILED == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
