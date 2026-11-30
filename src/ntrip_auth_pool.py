"""认证/注册工作线程池（W4.1 / W7.1 双车道）。

## 为什么必须有这一层

reactor 是单线程的：任何一次阻塞调用都会让 **1.2 万条连接**一起卡住。
握手路径上有三类阻塞，全都不能留在 reactor 里：

1. `sqlite3` 查询（挂载点存在性、用户校验）——受 `db_lock` 约束，
   一次慢查询会把整条队列堵死；
2. `hashlib.pbkdf2_hmac` 1 万轮——单次约 2–5ms，100 个源站同时重连就是
   半秒级停顿；
3. 文件日志 I/O（`log_client_connect` 等）。

## 设计要点

* **固定 N 个线程**，不随连接数伸缩：默认 8（`[io] auth_workers`）。
* **命令式提交**：worker 只负责"算出一个 Decision"，绝不碰 socket、
  不碰 selector、不改会话状态。所有状态变更都投回 reactor 线程执行
  （`control.submit`），保持"只有 reactor 能碰 fd"的铁律。
* **有界队列**：待处理任务超过 `max_pending` 直接返回 False，由调用方
  回 503。宁可让少量新连接重试，也不让队列无限膨胀吃掉内存。
* **会话可能在等待期间断开**：完成回调必须先判 `sess.closing`，
  再对已产生的副作用做补偿回滚（见 reactor `_rollback_decision`）。

## 双车道（W7.1，P0-1）

原来是 `queue.SimpleQueue` 纯 FIFO：**源站握手与客户端订阅同队**。
实测建连成本 3.6ms/条（稳态转发只要 85μs/帧），12,000 个客户端重连风暴
把队列堆到上万条时，`.19` 源站的重连握手排在队尾要等 10s 以上——而对方
`NTRIP_HANDSHAKE_TIMEOUT = 10` 是硬超时，于是源站自己断开、挂载点闪断、
整轮压测出现数百个 404。

所以队列拆两条车道：

* **hi**：源站注册。数量由挂载点个数决定（个位数到几十），永远堆不起来；
* **lo**：客户端订阅。可能上万条。

worker 每次取任务都**先 hi 后 lo**。于是源站握手最多等 8 个在途任务
（≈30ms，与 lo 深度无关），而不是等 10,000 个。

不额外开线程是刻意的：.20（ARMv8 4 核）上 14 个线程的 GIL 已经打满，
再加线程只会增加切换开销。双车道只改**取任务的顺序偏好**，成本为零。
"""
import collections
import threading

from .logger import log_error

# 队列上限默认值：8 个 worker × 128，足够吸收一次重连风暴
DEFAULT_MAX_PENDING = 1024
# 高优先级车道（源站）上限：正常挂载点个位数，给 256 只是防恶意重连
DEFAULT_HI_MAX = 256


class AuthWorkerPool:
    """固定大小的工作池，任务无返回值（结果由任务自己投回 reactor）。"""

    def __init__(self, workers=8, max_pending=DEFAULT_MAX_PENDING,
                 hi_max=DEFAULT_HI_MAX, name='ntrip-auth'):
        self.workers = max(1, int(workers or 1))
        self.max_pending = max(self.workers, int(max_pending or DEFAULT_MAX_PENDING))
        self.hi_max = max(8, int(hi_max or DEFAULT_HI_MAX))
        self.name = name

        self._cond = threading.Condition()
        self._hi = collections.deque()      # 源站握手（优先）
        self._lo = collections.deque()      # 客户端订阅
        self._pending = 0                   # 在途 + 排队（与 W4.1 语义一致）
        self._pending_hi = 0                # 同上，仅 hi 车道
        self._pending_lo = 0                # 同上，仅 lo 车道
        self._threads = []
        self._running = False
        self._rejected = 0
        self._rejected_hi = 0
        self._served_hi = 0
        self._served_lo = 0

    # ---------------- 生命周期 ----------------

    def start(self):
        if self._running:
            return
        self._running = True
        for i in range(self.workers):
            t = threading.Thread(target=self._loop, daemon=True,
                                 name=f'{self.name}-{i}')
            t.start()
            self._threads.append(t)

    def stop(self, timeout=3.0):
        with self._cond:
            if not self._running:
                return
            self._running = False
            # 不丢在途任务：worker 会在队列抽干后才退出（与旧 SimpleQueue
            # 塞 N 个 None 的行为一致）
            self._cond.notify_all()
        for t in self._threads:
            if t.is_alive():
                t.join(timeout=timeout)
        self._threads = []

    # ---------------- 提交 ----------------

    def try_submit(self, fn, priority: bool = False) -> bool:
        """提交一个任务；队列满则返回 False（调用方负责回 503）。

        `priority=True` 走 hi 车道（源站握手）。两条车道容量独立计数：
        lo 堆满一万条也不会影响 hi 能不能进——这是"源站不被客户端风暴
        饿死"的关键，别把两个上限合并成一个。
        """
        with self._cond:
            if not self._running:
                return False
            if priority:
                # 上限按"在途 + 排队"计，不按队列长度：worker 一 pop 队列
                # 长度就掉，按长度判会让上限在并发下失效（和旧 _pending 同理）
                if self._pending_hi >= self.hi_max:
                    self._rejected_hi += 1
                    return False
                self._hi.append(fn)
                self._pending_hi += 1
            else:
                if self._pending_lo >= self.max_pending:
                    self._rejected += 1
                    return False
                self._lo.append(fn)
                self._pending_lo += 1
            self._pending += 1
            self._cond.notify()
            return True

    @property
    def pending(self) -> int:
        return self._pending

    @property
    def pending_hi(self) -> int:
        """源站车道的在途 + 排队数。"""
        return self._pending_hi

    @property
    def pending_lo(self) -> int:
        """客户端车道的在途 + 排队数。"""
        return self._pending_lo

    @property
    def rejected(self) -> int:
        return self._rejected

    @property
    def rejected_hi(self) -> int:
        return self._rejected_hi

    @property
    def served_hi(self) -> int:
        """累计执行过的源站任务数（含重连）。"""
        return self._served_hi

    @property
    def served(self) -> int:
        """累计执行过的任务总数（hi + lo）。"""
        return self._served_hi + self._served_lo

    def stats(self) -> dict:
        return {
            'auth_workers': self.workers,
            'auth_pending': self._pending,
            'auth_rejected': self._rejected,
        }

    def lane_stats(self) -> dict:
        """车道细节（诊断用，不进 `stats()` 以免动 W4.1 的契约）。"""
        return {
            'auth_pending_hi': self._pending_hi,
            'auth_pending_lo': self._pending_lo,
            'auth_queued_hi': len(self._hi),
            'auth_queued_lo': len(self._lo),
            'auth_rejected_hi': self._rejected_hi,
            'auth_served_hi': self._served_hi,
            'auth_hi_max': self.hi_max,
            'auth_lo_max': self.max_pending,
        }

    # ---------------- 执行 ----------------

    def _loop(self):
        while True:
            with self._cond:
                while self._running and not self._hi and not self._lo:
                    self._cond.wait()
                if not self._hi and not self._lo:
                    if not self._running:
                        return
                    continue
                # 先 hi 后 lo：源站握手插队到所有客户端订阅之前
                if self._hi:
                    fn = self._hi.popleft()
                    self._served_hi += 1
                    lane_hi = True
                else:
                    fn = self._lo.popleft()
                    self._served_lo += 1
                    lane_hi = False
            try:
                fn()
            except Exception as exc:      # 任务自己应该兜住，这里是最后一道网
                log_error(f"认证任务执行失败: {exc}", exc_info=True)
            finally:
                with self._cond:
                    self._pending -= 1
                    if lane_hi:
                        self._pending_hi -= 1
                    else:
                        self._pending_lo -= 1
