"""W4.3/W4.4 验收：停机排空 + 外部 relay 入料唤醒。

* **W4.4 停机排空**：`stop()` 之后不能再读新数据，但**必须**把已经排进
  wbuf 的那几帧写完。否则 RTK 流在停机瞬间被截断，接收机要重新收敛——
  现场表现就是"重启服务后半分钟数据不可用"。
* **W4.3 入料唤醒**：外部 relay 线程往 mount 里写数据时，如果不叫醒
  reactor，只能等 100ms 兜底扫描；这里验证通知真的到达且不重复执行。

跑法：`python tests/test_shutdown.py`
"""
import os
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, 'tests'))

from src import config
from src import forwarder
from src.ntrip_reactor import EpollNTRIPCaster, Session
from test_write_side import FakeSock, FakeSelector, make_caster, make_session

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


def test_drain_writes_out():
    print('\n[W4.4] 停机前把 wbuf 推完')
    caster = make_caster()
    sess = make_session(caster)
    sess.sock = FakeSock(per_send=4096, budget=4 * 1024 * 1024)
    payload = b'z' * 50000
    caster._append_ref(sess, payload)

    before = sess.bytes_out
    t0 = time.time()
    caster._drain_before_exit()
    cost = time.time() - t0

    check('剩余数据全部写出', sess.wbuf_bytes == 0, f'{sess.wbuf_bytes}')
    check('实收字节数 = 期望', sess.sock.sent == len(payload),
          f'{sess.sock.sent}/{len(payload)}')
    check('排空是立即完成的（没白等宽限期）', cost < 0.5, f'{cost * 1000:.0f}ms')
    check('已写出计数同步更新', sess.bytes_out == before + len(payload),
          f'{sess.bytes_out}')


def test_drain_respects_grace():
    print('\n[W4.4] 写不出去时按宽限期收手（不挂死停机）')
    caster = make_caster()
    sess = make_session(caster)
    sess.sock = FakeSock(per_send=4096, budget=0)   # 内核一点都吃不下
    caster._append_ref(sess, b'z' * 20000)
    caster._shutdown_grace = 0.25

    t0 = time.time()
    caster._drain_before_exit()
    cost = time.time() - t0

    check('宽限期到了就返回（0.2–0.6s）', 0.2 <= cost <= 0.6, f'{cost * 1000:.0f}ms')
    check('没写出去的数据仍在队列里（交给关闭流程清理）',
          sess.wbuf_bytes > 0, f'{sess.wbuf_bytes}')


def test_stop_sets_grace():
    print('\n[W4.4] stop() 记录宽限期并置停止标志')
    caster = make_caster()
    caster.running = True
    caster._wake = lambda: None       # 没有 self-pipe，别真的写 socket
    caster.stop(grace=3)
    check('running 已置 False', caster.running is False)
    check('_stopping 已置位', caster._stopping is True)
    check('宽限期来自入参', caster._shutdown_grace == 3, f'{caster._shutdown_grace}')


def test_fanout_notify():
    print('\n[W4.3] 外部 relay 入料唤醒')
    caster = make_caster()
    caster._thread = threading.current_thread()   # 冒充 reactor 线程
    caster.running = True

    calls = []

    class FakeQueue:
        def put(self, fn):
            calls.append(fn)

    caster._cmd_queue = FakeQueue()
    caster._wake = lambda: None

    # 1) reactor 自己调：不投命令（_read_source 已经扇出过一次）
    caster._on_fanout_notify('M1')
    check('reactor 线程内的通知被忽略（避免重复扇出）', calls == [], str(len(calls)))

    # 2) 别的线程调：必须投一条命令
    done = threading.Event()

    class T(threading.Thread):
        def run(self):
            caster._on_fanout_notify('M1')
            done.set()

    tt = T()
    tt.start()
    tt.join(3)
    check('外部线程的通知被投递', len(calls) == 1, str(len(calls)))
    check('投递的是扇出回调', callable(calls[0]))

    # 3) forwarder.upload_data 在事件驱动模式下真的会调通知器
    fired = []
    old = forwarder._fanout_notifier
    forwarder.set_fanout_notifier(lambda m: fired.append(m))
    try:
        fwd = forwarder.get_forwarder()
        was = fwd.event_driven
        fwd.event_driven = True
        try:
            fwd.upload_data('MX', b'\xd3\x00\x01demo')
        finally:
            fwd.event_driven = was
        check('upload_data 触发扇出通知', fired == ['MX'], str(fired))
    finally:
        forwarder.set_fanout_notifier(old)


def main():
    test_drain_writes_out()
    test_drain_respects_grace()
    test_stop_sets_grace()
    test_fanout_notify()

    print('\n' + '=' * 56)
    print(f'PASS={PASSED} FAIL={FAILED}')
    print('=' * 56)
    return 0 if FAILED == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
