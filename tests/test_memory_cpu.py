#!/usr/bin/env python3
"""W5 内存/CPU 收敛验收（无需网络，纯结构 + 复杂度）。

覆盖四件事：
  1. `_conn_index` 与 `online_users` 始终一致（增 / 删 / prune / 重复移除）
  2. `update_user_activity` 是 O(1)：1 万条记录下的单次耗时与 1 千条同量级
     （旧实现是线性扫描，比例会是 10:1）
  3. `RingBuffer` 软上限：无人订阅时收紧到 200 块，有订阅者时放宽
  4. 认证成功日志采样：同一 key 60s 内只放行一次，失败日志不受影响
  5. 拒绝日志按挂载点限频：1000 次重复 404 只写 1 行，且播报被抑制条数
  6. 客户端连接/断开及网络异常 DEBUG 按挂载点限频
  7. 网卡计数降频到 30s，CPU/内存统计仍保持 10s
"""
import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_tmp = tempfile.mkdtemp(prefix='ntrip_w5_')
os.environ['DATABASE_PATH'] = os.path.join(_tmp, 'w5.db')
os.environ['LOG_DIR'] = os.path.join(_tmp, 'logs')
os.environ.setdefault('NTRIP_CONFIG_FILE', os.path.join(ROOT, 'config.ini.example'))
os.makedirs(os.path.join(_tmp, 'logs'), exist_ok=True)

from src import config
from src import connection
from src import forwarder
from src import logger as logger_mod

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


def test_index_consistency():
    print('\n[W5.4a] connection_id 索引与 online_users 一致')
    cm = connection.ConnectionManager()

    ids = []
    for i in range(50):
        ok, reason, cid = cm.try_reserve_slot('u1', 'M1', '10.0.0.1', 'ua',
                                              '1.0', None, limit=0)
        assert ok, reason
        ids.append(cid)

    check('50 条记录都登记了索引', len(cm._conn_index) == 50,
          f'{len(cm._conn_index)}')
    check('索引里的对象就是 online_users 里的对象',
          all(cm._conn_index[c] in cm.online_users['u1'] for c in ids))

    ok = cm.update_user_activity('u1', ids[0], 100)
    check('update_user_activity 命中', ok)
    check('字节增量写进记录', cm._conn_index[ids[0]]['bytes_sent'] == 100,
          str(cm._conn_index[ids[0]]['bytes_sent']))

    cm.remove_user_connection('u1', ids[0])
    check('移除后索引同步收缩', len(cm._conn_index) == 49,
          f'{len(cm._conn_index)}')
    check('已删的 id 不在索引里', ids[0] not in cm._conn_index)
    check('已删的 id 更新返回 False',
          cm.update_user_activity('u1', ids[0], 1) is False)

    # 重复移除必须是幂等的空操作，不能把别人顶掉
    before = dict(cm._conn_index)
    cm.remove_user_connection('u1', ids[0])
    check('重复移除不影响其他记录', before == cm._conn_index)

    # 全部移除后两个结构都清空
    for cid in ids[1:]:
        cm.remove_user_connection('u1', cid)
    check('全部移除后索引为空', not cm._conn_index, f'{len(cm._conn_index)}')
    check('全部移除后下标表也空', not cm._conn_pos, f'{len(cm._conn_pos)}')
    check('全部移除后 online_users 无残留',
          not cm.online_users.get('u1'), str(cm.online_users.get('u1')))


def test_remove_is_o1():
    """12,000 条一起断开必须线性时间。

    旧实现 `_remove_one` 用 `for i, conn in enumerate(conns)` 逐个比
    connection_id 字符串；upload_only 下所有订阅共用一个占位用户名，
    N 条断开 × N 条扫描 = O(N²)。现场实测 3,000 条断开烧 7.5 秒单核，
    期间 reactor 完全停摆 —— 源站握手被饿断（22:16 就是这么丢的）。
    """
    print('\n[W7.3b] _remove_one 是 O(1)（swap-remove 下标表）')
    cm = connection.ConnectionManager()
    N = 6000
    ids = []
    for i in range(N):
        ok, reason, cid = cm.try_reserve_slot('anon', 'M1', '10.0.0.1', 'ua',
                                              '1.0', None, limit=0)
        assert ok, reason
        ids.append(cid)

    # 下标表指向的对象必须就是那条记录
    check('下标表与列表对得上',
          all(cm.online_users['anon'][cm._conn_pos[c]]
              is cm._conn_index[c] for c in ids[::500]))

    # 删中间一个：其余记录一条不少，计数正确
    victim = ids[N // 3]
    cm.remove_user_connection('anon', victim)
    check('删中间元素后计数减一',
          len(cm.online_users['anon']) == N - 1,
          f'{len(cm.online_users["anon"])}')
    check('剩余下标仍然有效',
          all(cm.online_users['anon'][cm._conn_pos[c]]
              is cm._conn_index[c] for c in ids[:2000] if c != victim))

    t0 = time.perf_counter()
    for cid in ids:
        cm.remove_user_connection('anon', cid)
    cost = time.perf_counter() - t0
    check(f'{N} 条断开耗时 {cost*1000:.0f}ms（O(n²) 会是秒级）',
          cost < 2.0, f'{cost:.2f}s')
    check('全删后下标表清空', not cm._conn_pos, f'{len(cm._conn_pos)}')
    check('全删后索引清空', not cm._conn_index, f'{len(cm._conn_index)}')
    check('全删后无残留记录', not cm.online_users.get('anon'))


def test_prune_keeps_index():
    print('\n[W5.4b] prune 路径同样维护索引')
    cm = connection.ConnectionManager()
    ok, _, cid = cm.try_reserve_slot('u2', 'M1', '10.0.0.2', 'ua', '1.0',
                                     None, limit=0)
    assert ok
    # 伪造"很久没活动"，让 prune 判它超时
    cm._conn_index[cid]['last_activity'] = time.time() - 10 ** 6
    old = getattr(config, 'CONNECTION_IDLE_PRUNE', 0)
    config.CONNECTION_IDLE_PRUNE = 60
    try:
        n = cm.prune_stale_connections(check_socket=False, reason_tag='w5')
    finally:
        config.CONNECTION_IDLE_PRUNE = old
    check('prune 清掉了超时记录', n == 1, f'{n}')
    check('prune 后索引无残留', not cm._conn_index, f'{len(cm._conn_index)}')


def test_update_is_o1():
    print('\n[W5.4c] update_user_activity 复杂度与记录数无关')


    def bench(n, rounds=2000):
        cm = connection.ConnectionManager()
        ids = []
        for _ in range(n):
            ok, _, cid = cm.try_reserve_slot('anon', 'M1', '10.0.0.3', 'ua',
                                             '1.0', None, limit=0)
            assert ok
            ids.append(cid)
        target = ids[n // 2]
        cm.update_user_activity('anon', target, 1)     # 预热
        t0 = time.perf_counter()
        for _ in range(rounds):
            cm.update_user_activity('anon', target, 1)
        return (time.perf_counter() - t0) / rounds

    small = bench(1000)
    large = bench(10000)
    ratio = large / small if small else 999
    # 线性扫描时 10 倍记录 = 10 倍耗时；O(1) 应接近 1（留 3 倍冗余给调度抖动）
    check(f'1k vs 10k 单次耗时比 {ratio:.2f} < 3（线性会是 ~10）', ratio < 3,
          f'{small*1e6:.2f}us vs {large*1e6:.2f}us')


def test_ring_soft_limit():
    print('\n[W5.3] RingBuffer 软上限随订阅者数变化')
    rb = forwarder.RingBuffer(maxlen=3000, max_age=600)
    check('默认软上限等于硬上限', rb.soft_max == 3000, f'{rb.soft_max}')

    for i in range(500):
        rb.append(b'x' * 100, timestamp=time.time())
    check('append 到 500 块', len(rb.buffer) == 500, f'{len(rb.buffer)}')

    rb.set_soft_limit(forwarder.RingBuffer.IDLE_CHUNKS)
    check('收紧后立刻裁到 200 块', len(rb.buffer) == 200, f'{len(rb.buffer)}')
    check('软上限已更新', rb.soft_max == 200, f'{rb.soft_max}')

    for i in range(400):
        rb.append(b'y' * 100, timestamp=time.time())
    check('继续 append 不会超过软上限', len(rb.buffer) == 200,
          f'{len(rb.buffer)}')

    rb.set_soft_limit(3000)
    for i in range(400):
        rb.append(b'z' * 100, timestamp=time.time())
    check('放宽后能重新变长', len(rb.buffer) == 600, f'{len(rb.buffer)}')
    check('软上限不会超过硬上限',
          forwarder.RingBuffer(maxlen=100, max_age=60).maxlen == 100)

    # 索引连续性：软上限淘汰后 get_since_index 仍返回尾部连续数据
    items, cursor = rb.get_since_index(rb.current_index() - 5)
    check('淘汰后仍能取到最近 5 块', len(items) == 5, f'{len(items)}')
    check('游标等于当前写位置', cursor == rb.current_index())


def test_log_sampler():
    print('\n[W5.4d] 认证成功日志采样')
    s = logger_mod._auth_log_sampler
    s._seen.clear()
    check('首次放行', s.allow('alice@M1'))
    check('60s 内同 key 抑制', not s.allow('alice@M1'))
    check('不同 key 不受影响', s.allow('bob@M1'))
    check('不同挂载点算不同 key', s.allow('alice@M2'))
    # 时间往前拨过窗口，应重新放行
    s._seen['alice@M1'] = time.time() - 61
    check('过窗口后重新放行', s.allow('alice@M1'))
    # 容量上限：超了要清空而不是无限涨
    s._seen.clear()
    s.max_keys = 8
    try:
        for i in range(20):
            s.allow(f'u{i}@M1')
        check('key 数量受上限约束', len(s._seen) <= 8, f'{len(s._seen)}')
    finally:
        s.max_keys = 8192
        s._seen.clear()


def test_reject_log_sampler():
    print('\n[W7.2] 拒绝日志按挂载点限频')
    s = logger_mod._reject_log_sampler
    s.reset()

    lines = []

    class _FakeLogger:
        def info(self, message):
            lines.append(message)

        def warning(self, message):
            lines.append(message)

    class _FakeLogging:
        def get_logger(self, name='root'):
            return _FakeLogger()

        def log_info(self, message, module='main'):
            lines.append(message)

    orig_init = logger_mod.init_logging
    logger_mod.init_logging = lambda: _FakeLogging()
    try:
        # 1) 同挂载点连打 1000 次 —— 就是源站闪断时 616 个订阅重连的现场
        for i in range(1000):
            logger_mod.log_reject_sampled(
                ('mount_offline', 'M1'), f'拒绝订阅离线挂载点 M1 (客户端 10.0.0.{i % 250})')
        check('1000 次同挂载点拒绝只写出 1 行', len(lines) == 1, f'{len(lines)}')

        # 2) 另一个挂载点独立计数
        logger_mod.log_reject_sampled(('mount_offline', 'M2'), '拒绝订阅离线挂载点 M2')
        check('不同挂载点各自一行', len(lines) == 2, f'{len(lines)}')
        check('元组 key 与拼接字符串等价',
              not logger_mod.log_reject_sampled('mount_offline:M2', 'again'),
              f'{lines}')

        # 3) 窗口过去后重新放行，并把期间抑制的条数播报出来
        s._seen['mount_offline:M1'] = time.time() - 61
        lines.clear()
        ok = logger_mod.log_reject_sampled(('mount_offline', 'M1'), '拒绝订阅离线挂载点 M1')
        check('过窗口后重新放行', ok)
        check('放行时播报被抑制条数', len(lines) == 1 and '999' in lines[0],
              lines[0] if lines else '(无输出)')
        check('播报后该 key 的抑制计数被清空',
              'mount_offline:M1' not in s._suppressed,
              str(s._suppressed.get('mount_offline:M1')))
        # 没有任何抑制时，日志尾巴上不该挂"另有 N 条"
        s._seen['mount_offline:M1'] = time.time() - 61
        lines.clear()
        logger_mod.log_reject_sampled(('mount_offline', 'M1'), '拒绝订阅离线挂载点 M1')
        check('无抑制时不附带说明', lines and '另有' not in lines[0],
              lines[0] if lines else '(无输出)')
    finally:
        logger_mod.init_logging = orig_init

    # 4) 容量上限：挂载点名可被伪造，不设上限就是内存泄漏
    s.reset()
    old_max = s.max_keys
    s.max_keys = 8
    try:
        for i in range(50):
            s.allow(f'mount_offline:M{i}')
        check('key 数量受上限约束', len(s._seen) <= 8, f'{len(s._seen)}')
        check('抑制计数表跟着一起收敛', len(s._suppressed) <= 8,
              f'{len(s._suppressed)}')
    finally:
        s.max_keys = old_max
        s.reset()


def test_client_event_log_sampler():
    print('\n[W7.5] 客户端连接/断开日志限频')
    s = logger_mod._client_event_sampler
    s.reset()
    lines = []
    logger_instance = logger_mod.NTRIPLogger()
    original_log_info = logger_instance.log_info
    original_log_debug = logger_instance.log_debug
    logger_instance.log_info = lambda message, module='main': lines.append(message)
    logger_instance.log_debug = lambda message, module='main': lines.append(message)
    try:
        for i in range(5000):
            logger_instance.log_client_event(
                ('client_disconnect', 'M1'),
                f'用户 anonymous 已从挂载点 M1 断开 (客户端 10.0.0.{i % 250})')
        check('5000 条同事件只写 1 行', len(lines) == 1, f'{len(lines)}')

        logger_instance.log_client_event(
            ('client_disconnect', 'M2'), '用户 anonymous 已从挂载点 M2 断开')
        check('不同挂载点独立限频', len(lines) == 2, f'{len(lines)}')

        s._seen['client_disconnect:M1'] = time.time() - 61
        lines.clear()
        allowed = logger_instance.log_client_event(
            ('client_disconnect', 'M1'), '用户 anonymous 已从挂载点 M1 断开')
        check('窗口过去后重新放行', allowed)
        check('重新放行时播报抑制数',
              len(lines) == 1 and '4999' in lines[0],
              lines[0] if lines else '(无输出)')

        s.reset()
        lines.clear()
        for i in range(5000):
            logger_instance.log_client_event(
                ('client_disconnect_debug', 'M1'),
                f'客户端 10.0.0.{i % 250} 已断开: Connection reset by peer',
                level='debug')
        check('断开诊断 DEBUG 同样限频', len(lines) == 1, f'{len(lines)}')
    finally:
        logger_instance.log_info = original_log_info
        logger_instance.log_debug = original_log_debug
        s.reset()


def test_network_stats_interval():
    print('\n[W7.5] 网络计数降频到 30 秒')
    original_argv = sys.argv
    sys.argv = [original_argv[0]]
    try:
        import main as app_main
    finally:
        sys.argv = original_argv

    calls = []
    original = app_main.psutil.net_io_counters

    class _NetStats:
        bytes_sent = 1000
        bytes_recv = 2000

    app_main.psutil.net_io_counters = lambda: calls.append(1) or _NetStats()
    try:
        svc = app_main.ServiceManager()
        svc._update_system_stats()
        svc._update_system_stats()
        check('10 秒级别的两次刷新只采集 1 次网络计数',
              len(calls) == 1, f'{len(calls)}')
    finally:
        app_main.psutil.net_io_counters = original


def main():
    test_index_consistency()
    test_prune_keeps_index()
    test_remove_is_o1()
    test_update_is_o1()
    test_ring_soft_limit()
    test_log_sampler()
    test_reject_log_sampler()
    test_client_event_log_sampler()
    test_network_stats_interval()
    print(f'\nPASS={PASSED} FAIL={FAILED}')
    return 0 if FAILED == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
