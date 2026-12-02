#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多进程分片的进程模型（S1）。

## 谁跑什么

    master（父进程，就是 main.py 本来那个）
      ├── Web 管理界面（Flask）
      ├── 总线统计汇聚线程（收各 shard 每秒一条 STATS）
      ├── 子进程监督循环（waitpid / 重启 / 信号转发）
      └── **没有数据面**：不 accept、不转发、不持客户端 socket

    shard 0（pin，源站落这里）
      ├── listen(:2101, SO_REUSEPORT) → accept 客户端
      ├── 源站握手 / 注册 / 读源站 → forwarder.upload_data → 总线
      └── 源站交接地（收其余 shard 用 SCM_RIGHTS 递过来的 fd）

    shard 1..N-1
      ├── listen(:2101, SO_REUSEPORT) → accept 客户端
      ├── 总线上收源站帧 → 本地 buffer → 本地扇出
      └── 源站落到自己这里时：fd + 已读前缀交给 pin shard

## fork 时机（这是整个文件最关键的约束）

**必须在创建任何线程 / SQLite 连接 / 业务 socket 之前 fork。**
`main.py` 的调用点在 `config.init_config()` + `check_environment()` 之后、
`ServiceManager.start_all_services()` 之前——那时进程里只有日志 handler，
没有任何线程。违反这条会遇到两类经典故障：

* SQLite 连接被 fork 继承 → 两个进程用同一个 fd 写同一个库 → 库损坏；
* reactor/Flask 线程被 fork 继承 → 子进程里线程不存在但锁状态被复制 →
  子进程第一次拿那把锁就永久阻塞（现象是"启动后立刻卡死、无日志"）。

## 为什么子进程自己 bind 同一个端口

`SO_REUSEPORT` 让 N 个 socket 各自有一条 accept 队列，内核按四元组哈希分流。
这样客户端连接是**任意**落 shard 的（不按 mount 亲和），热点单挂载点也能
摊到所有核——这正是分片的目的（见 `MULTIPROC-SHARDING-PLAN.md` §2）。

代价是源站也可能落到非 pin shard，(N-1)/N 的概率。处理方式是 fd 交接
（`ntrip_reactor._handover_source`），不是拒绝重试——接收机的退避表是
2/4/12/22s，一次落错就是十几秒的挂载点空白。
"""

import os
import signal
import socket
import subprocess
import sys
import threading
import time
import zlib
from typing import Dict, List, Optional

from . import config
from . import ntrip_bus
from .logger import (log_debug, log_error, log_info, log_system_event,
                     log_warning)

__all__ = [
    'ShardSupervisor',
    'ShardStatsProxy',
    'shard_child_main',
]

#: 子进程异常退出后的重启退避（秒）。连续崩溃时递增，避免刷爆日志/端口。
_RESTART_BACKOFF = (0.5, 1.0, 2.0, 5.0, 10.0)
#: 正常运行时单次监督循环的轮询间隔
_POLL_INTERVAL = 1.0
#: 超过这个秒数没收到某个 shard 的 STATS，就认为它已经不可信（1 Hz 上报）
_STATS_STALE_SECONDS = 5.0


def _isolate_logging(idx: int):
    """子进程改用独立日志文件（`xxx.shard0.log`）。

    必须做，不是洁癖：多个进程共用一个 `RotatingFileHandler` 时，各自按
    自己的字节计数触发轮转，`os.rename` 会互相截断——现场表现是日志随机
    缺段、甚至整个文件被清空。分开写之后每个 shard 一个文件，排障时按
    shard 看也更直观。
    """
    from . import logger as lg
    try:
        lg.shutdown_logging()
        # 单例的"已初始化"标记也要清：`NTRIPLogger.__init__` 见到
        # `_initialized` 就直接返回，不清它重启日志系统是一次空操作。
        lg.NTRIPLogger._instance = None
    except Exception:
        pass

    if not hasattr(config, 'LOG_FILES') or not isinstance(config.LOG_FILES, dict):
        return
    files = {}
    for key, name in config.LOG_FILES.items():
        base, ext = os.path.splitext(name)
        files[key] = f'{base}.shard{idx}{ext}'
    # 直接改配置字典（不是替换对象）：模块别名 `config.LOG_FILES` 已经被
    # logger 之外的代码引用过，替换对象会让两边看到不同的字典。
    config.LOG_FILES.update(files)
    try:
        lg.init_logging()
    except Exception:
        pass


def install_parent_death_signal(sig: int = signal.SIGTERM,
                                expected_ppid: Optional[int] = None):
    """让本进程在 master 消失时收到 `sig`（Linux `PR_SET_PDEATHSIG`）。

    返回 `(installed, parent_gone)`：

    * `installed=False` —— 非 Linux 或不支持 prctl（分片本来就只在 Linux 上跑）；
    * `parent_gone=True` —— 父进程在 fork 与 prctl 之间死掉了，信号永远等不到，
      必须自己退出（否则就是一个占着 2101 与总线地址的孤儿）。

    孤儿 shard 的危害比"挂载点掉了"大得多：`SO_REUSEPORT` 让新实例照样能 bind
    2101，于是新旧两套 shard 同时接客户端，新客户端有一半落进一个视图永久
    不更新的进程里（订阅全 404，但 TCP 是通的）。总线地址被占还会让新 shard
    起不来，systemd 的 `Restart=always` 把它变成永不停止的重启循环。
    """
    if not sys.platform.startswith('linux'):
        return False, False
    if expected_ppid is None:
        expected_ppid = os.getppid()
    try:
        import ctypes
        libc = ctypes.CDLL('libc.so.6', use_errno=True)
        PR_SET_PDEATHSIG = 1
        if libc.prctl(PR_SET_PDEATHSIG, int(sig), 0, 0, 0) != 0:
            return False, False
    except Exception:
        return False, False
    return True, os.getppid() != expected_ppid


def shard_child_main(idx: int, shards: int, namespace: str, pin: int,
                     expected_parent: int = 0) -> int:
    """子进程入口：建总线 → 建状态 → 跑 reactor（阻塞到退出）。

    返回退出码。任何异常都打印到 stderr 再退出——子进程的 stdout/stderr
    继承自 master，systemd 能收到，比"静默退出然后被重启"可查得多。
    """
    # 第一件事：绑定"父进程死亡即退出"。必须在建 socket / 开 DB 之前，
    # 否则 master 在这中间被 SIGKILL，就把一个孤儿留在了总线上。
    # `expected_parent` 必须由**拉起方**传入：如果父进程在 fork/exec 与 prctl
    # 之间就死了，子进程自己读到的 ppid 已经是 1，永远等不到"父进程变了"这个
    # 信号 —— 那正是留下孤儿 shard 的窗口。传入 master 的 pid 才能判出来。
    _pd_ok, parent_gone = install_parent_death_signal(
        expected_ppid=expected_parent or None)
    if parent_gone:
        sys.stderr.write(f'shard {idx}: master 已退出，放弃启动\n')
        return 3

    # fork 之后子进程立刻与父进程的日志文件脱钩
    _isolate_logging(idx)
    # 父进程的进程级单例全部作废：子进程没有 Web，也不需要明细视图。
    # 不清的话，`cluster_view` 里那张表会一直挂着父进程 pid 的内存。
    try:
        from . import cluster_view
        cluster_view.reset_mount_table()
    except Exception:
        pass
    if not _pd_ok:
        log_warning(f"shard {idx} 无法安装 PR_SET_PDEATHSIG，"
                    f"master 异常退出时可能留下孤儿进程")

    bus = None
    try:
        if not ntrip_bus.bus_available():
            log_error("平台不支持 unix dgram 总线，shard 无法启动")
            return 2
        bus = ntrip_bus.Bus(idx, shards, namespace,
                            rcvbuf=int(getattr(config, 'IO_BUS_RCVBUF',
                                               4 * 1024 * 1024) or 4 * 1024 * 1024))
        bus.open()

        from . import cluster_state
        # 必须清一次单例：重启出来的子进程是从 **master** fork 的，而 master
        # 在 `start_all_services` 里已经初始化过 `SingleProcessState`。不清的话
        # `init_cluster_state` 会因"已有实例"直接返回那个单进程后端，表现为
        # 重启后的 shard 变成单进程视图（每个挂载点都查不到、全部 404）。
        cluster_state.reset_cluster_state()
        cluster_state.init_cluster_state(shards=shards, idx=idx, bus=bus)
        st = cluster_state.get_cluster_state()
        d = st.describe()
        log_system_event(
            f"shard {idx}/{shards} 启动：状态后端={d.get('backend')}，"
            f"本 shard 连接上限={d.get('connection_limit')}，"
            f"源站 pin={pin}，总线={namespace}")

        # 每个子进程自己的 SQLite 连接（绝不能继承父进程的）
        from .database import DatabaseManager
        db = DatabaseManager()
        db.init_database()

        from . import forwarder
        forwarder.initialize()

        # 外部 relay 只在 pin shard 起：它是"我们去连别人的 caster"，
        # 每个 shard 各连一条会在同一条外部挂载点上产生 N 倍上游负载。
        if idx == pin:
            try:
                from . import external_caster
                external_caster.get_manager().start()
            except Exception as exc:
                log_warning(f"外部 Caster 启动失败（不影响分片）: {exc}")

        from .ntrip_reactor import EpollNTRIPCaster
        reactor = EpollNTRIPCaster(db, idx=idx, shards=shards, bus=bus)

        # 子进程是单线程的 reactor：信号直接在 main 线程里装
        def _on_term(signum, _frame):
            log_system_event(f"shard {idx} 收到信号 {signum}，开始优雅退出")
            try:
                reactor.stop()
            except Exception:
                pass

        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                signal.signal(sig, _on_term)
            except (ValueError, OSError):
                pass

        reactor.start()          # 阻塞
        # 主循环异常退出要让监督循环看见（否则崩溃被当成正常退出，
        # 重启计数不涨，运维也拿不到"它在崩"的信号）
        return 1 if getattr(reactor, 'crashed', False) else 0
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        import traceback
        traceback.print_exc()
        log_error(f"shard {idx} 异常退出: {exc}", exc_info=True)
        return 1
    finally:
        try:
            if bus is not None:
                bus.close()
        except Exception:
            pass



class ShardStatsProxy:
    """master 侧冒充 `ntrip_caster`：把各 shard 的统计合并成一份。

    为什么需要它：master 没有数据面，`get_performance_stats()` 会是 0 连接。
    Web 上显示"0 条连接"比"数字晚 1 秒"严重得多——运维会以为服务挂了。
    所以 master 必须有一个最小可用的汇总，字段名与 reactor 完全一致，
    这样 `ServiceManager.get_system_stats()` 一行都不用改。
    """

    running = True
    io_mode = 'epoll'

    def __init__(self, shards: int):
        self.shards = shards
        self._by_idx: Dict[int, dict] = {}
        #: 每个 shard 的**最后一次上报时刻**。没有它的时候，某个 shard 死掉
        #: 之后 master 会永远用它的最后一帧数字参与汇总 —— Web 上体现为
        #: "12,000 条在线，但挂载点明细里只有 3,000 条"，运维会以为统计坏了。
        self._updated: Dict[int, float] = {}
        self._lock = threading.Lock()
        self._last_update = 0.0
        self._bus_stats: Dict[str, int] = {}
        self.stats_gap = 0          # 某个 shard 超过 5 秒没上报（它可能死了）

    # ---- 收 ----
    def apply(self, idx: int, stats: dict) -> None:
        with self._lock:
            self._by_idx[idx] = stats
            self._updated[idx] = time.time()
            self._last_update = time.time()

    # ---- 报（字段名与 EpollNTRIPCaster.get_performance_stats 对齐）----
    def aggregate(self) -> dict:
        now = time.time()
        with self._lock:
            by_idx = dict(self._by_idx)
            updated = dict(self._updated)
            last_update = self._last_update
        # 超过 5 秒没上报的 shard 不参与汇总（1 Hz 上报 → 容忍 5 次抖动），
        # 但仍然列进 `shard_stats` 并标 `stale`，否则排障时看不到"哪一片死了"。
        stale_idx = {i for i in by_idx
                     if now - updated.get(i, 0.0) > _STATS_STALE_SECONDS}
        self.stats_gap = len(stale_idx)
        active = total = rejected = accept_errors = 0
        hs_timeout = idle_timeout = kicked = slow = offline_kicks = 0
        handover_sent = handover_recv = handover_failed = 0
        sources = clients = users = sent_bytes = 0
        queue_age_p50 = queue_age_p95 = queue_age_p99 = queue_age_max = 0.0
        queue_age_samples = 0
        bus_totals = {k: 0 for k in ('bus_drop', 'bus_peer_stall',
                                     'seq_gap', 'bad_frames',
                                     'peer_missing', 'sent_frames',
                                     'recv_frames')}
        per_shard = []
        mounts = []
        for idx in sorted(by_idx):
            s = by_idx[idx]
            bus = s.get('bus') or {}
            if idx in stale_idx:
                per_shard.append({
                    'idx': idx,
                    'pid': s.get('pid'),
                    'active': 0,
                    'total': s.get('total', 0),
                    'bus_drop': bus.get('bus_drop', 0),
                    'seq_gap': bus.get('seq_gap', 0),
                    'stale': True,
                })
                continue
            active += int(s.get('active', 0) or 0)
            total += int(s.get('total', 0) or 0)
            rejected += int(s.get('rejected', 0) or 0)
            accept_errors += int(s.get('accept_errors', 0) or 0)
            hs_timeout += int(s.get('handshake_timeouts', 0) or 0)
            idle_timeout += int(s.get('idle_timeouts', 0) or 0)
            kicked += int(s.get('kicked', 0) or 0)
            slow += int(s.get('slow_clients_kicked', 0) or 0)
            offline_kicks += int(s.get('mount_offline_kicks', 0) or 0)
            handover_sent += int(s.get('handover_sent', 0) or 0)
            handover_recv += int(s.get('handover_recv', 0) or 0)
            handover_failed += int(s.get('handover_failed', 0) or 0)
            sources += int(s.get('sources', 0) or 0)
            clients += int(s.get('clients', 0) or 0)
            # 同一账号在多个 shard 上各算一次，所以这是"账号×shard"的近似值。
            # 精确去重要一张共享哈希表（S3 的控制面），而 Web 只用来显示
            # "在线用户"，差几条不影响判断，明确这里是有意近似。
            users += int(s.get('users', 0) or 0)
            sent_bytes += int(s.get('sent_bytes', 0) or 0)
            queue_age_p50 = max(queue_age_p50,
                                float(s.get('queue_age_p50_ms', 0) or 0))
            queue_age_p95 = max(queue_age_p95,
                                float(s.get('queue_age_p95_ms', 0) or 0))
            queue_age_p99 = max(queue_age_p99,
                                float(s.get('queue_age_p99_ms', 0) or 0))
            queue_age_max = max(queue_age_max,
                                float(s.get('queue_age_max_ms', 0) or 0))
            queue_age_samples += int(s.get('queue_age_samples', 0) or 0)
            for m in (s.get('mounts') or []):
                mounts.append(m)
            for k in bus_totals:
                bus_totals[k] += int(bus.get(k, 0) or 0)
            per_shard.append({
                'idx': idx,
                'pid': s.get('pid'),
                'active': s.get('active', 0),
                'total': s.get('total', 0),
                'sources': s.get('sources', 0),
                'clients': s.get('clients', 0),
                'bus_drop': bus.get('bus_drop', 0),
                'seq_gap': bus.get('seq_gap', 0),
                'stale': False,
            })

        stale = (now - last_update) > _STATS_STALE_SECONDS if last_update else False
        return {
            'active_connections': active,
            'total_connections': total,
            'rejected_connections': rejected,
            'accept_errors': accept_errors,
            'handshake_timeouts': hs_timeout,
            'idle_timeouts': idle_timeout,
            'kicked': kicked,
            'slow_clients_kicked': slow,
            'mount_offline_kicks': offline_kicks,
            'max_connections': int(getattr(config, 'MAX_CONNECTIONS', 0) or 0),
            'io_mode': 'epoll',
            'sessions': active,
            'shards': self.shards,
            'shard_stats': per_shard,
            'stale_shards': sorted(stale_idx),
            'source_mounts': sorted(set(mounts)),
            'sources': sources,
            'clients': clients,
            'users': users,
            'sent_bytes': sent_bytes,
            # 各 shard 的年龄指标取最大值，给 master 一个保守的全局视图；
            # 真正精确的全局分位数需要把每个样本汇总到控制面。
            'queue_age_p50_ms': round(queue_age_p50, 1),
            'queue_age_p95_ms': round(queue_age_p95, 1),
            'queue_age_p99_ms': round(queue_age_p99, 1),
            'queue_age_max_ms': round(queue_age_max, 1),
            'queue_age_samples': queue_age_samples,
            'handover_sent': handover_sent,
            'handover_recv': handover_recv,
            'handover_failed': handover_failed,
            'bus': bus_totals,
            'stats_stale': stale,
        }

    def get_performance_stats(self) -> dict:
        return self.aggregate()

    def stop(self, grace=None):
        self.running = False


class ShardSupervisor:
    """master 侧：fork / 监督 / 重启 / 信号转发 / 统计汇聚。

    只做"让 N 个 shard 活着"这一件事，不碰任何业务逻辑。
    """

    def __init__(self, shards: int, source_pin: int = 0,
                 namespace: Optional[str] = None):
        self.shards = max(2, int(shards))
        # 防御性 clamp（`main.py` 已经校验过一次）：reactor 从 `config` 读 pin，
        # 不是从这个字段读，所以越界时必须把配置一起改掉，否则 master 认 pin=0、
        # 子进程却按 pin=7 行事 —— 那等于"源站交给一个不存在的 shard"。
        pin = max(0, min(int(source_pin), self.shards - 1))
        if pin != int(source_pin):
            log_warning(f"[io] source_pin={source_pin} 越界（shards={self.shards}），"
                        f"已回落到 {pin}")
            config.IO_SOURCE_PIN = pin
        self.source_pin = pin
        self.namespace = namespace or ntrip_bus.bus_namespace(
            int(getattr(config, 'NTRIP_PORT', 2101) or 2101),
            str(getattr(config, 'DATABASE_PATH', '') or ''))
        self.children: Dict[int, int] = {}      # idx -> pid
        self.stats = ShardStatsProxy(self.shards)
        #: master 侧挂载点明细表（`start_stats_reader` 里建，fork 之后）
        self.mount_table = None
        #: master 侧在线连接表（S3 控制面，同上）
        self.user_table = None
        #: 已向 shard 声明的 tap 集合
        self._taps_active: set = set()
        self._taps_next = 0.0
        #: 在线连接快照的请求序号与下次发送时刻
        self._users_req = 0
        self._users_next = 0.0
        #: 最近一次快照的统计（给 `/api/system/stats` 的自检字段用）
        self._users_last = {}
        #: 全站 STR 表的广播状态：内容签名、上次内容刷新时刻、检查节流
        self._str_epoch = 0
        self._str_sig = None
        self._str_check = 0.0
        self._str_refresh = 0.0
        self._str_rows = 0
        #: 外部 relay 的全量 STR（pin 回传，分帧收齐才替换）。
        #: 与 STATS 里的 `external_rows`（≤200 条展示采样）是两回事：
        #: SOURCETABLE 必须全量，否则 200 条之后的外部挂载点客户端查不到。
        self._ext_str: Dict[str, str] = {}
        self._ext_str_buf: Optional[list] = None
        self._ext_str_epoch = 0
        self._ext_str_truncated = False
        self._ext_pull_next = 0.0
        self.bus: Optional[ntrip_bus.Bus] = None
        self._reader_thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._restarts = [0] * self.shards
        self._forked_at = [0.0] * self.shards
        #: idx -> Popen 对象（只有 exec 拉起的子进程才有）。留引用是为了在
        #: 我们自己 `waitpid` 之后手动写 `returncode`，否则 Popen 析构时会
        #: 再 wait 一次并打印 "subprocess still running" 噪音。
        self._procs: Dict[int, subprocess.Popen] = {}
        #: idx -> 允许重新拉起的最早时刻（崩溃退避）。**绝不在这里 sleep**：
        #: `poll()` 跑在 master 主循环里，一睡 10 秒，Web 存活检测、
        #: 信号处理、统计采集全都跟着停 10 秒。
        self._next_spawn: Dict[int, float] = {}

    # ---------------- 生命周期 ----------------

    def fork_children(self):
        """fork 出 N 个子进程（**父进程此刻必须没有任何线程**）。

        这个调用点只有一次机会：`main.py` 在 `check_environment()` 之后、
        任何线程/DB 连接之前调用它。之后的**重启**一律走 `_spawn_exec`，
        绝不在这条路上再 fork（见该方法的注释）。
        """
        if not ntrip_bus.bus_available():
            raise RuntimeError('当前平台不支持 unix dgram，无法分片')
        # 先绑好 master 端点再 fork：子进程一启动就会发 STATS，
        # 早于 master bind 的话前几秒的统计全落进 peer_missing。
        self.bus = ntrip_bus.Bus(ntrip_bus.MASTER_IDX, self.shards,
                                 self.namespace)
        try:
            self.bus.open()
        except OSError as exc:
            self.bus = None
            raise RuntimeError(
                f"总线主端点 {self.namespace}.m 被占用（{exc}）："
                f"同一个库/端口上已有实例在运行，请先停止它") from exc

        # 清孤儿：`ns.m` 已经归我们了，说明没有活着的 master，
        # 此时仍占着 `ns.<idx>` 的只能是上一个 master 被 SIGKILL 时
        # 没来得及收掉的 shard。不清掉，新 shard 绑总线必然 EADDRINUSE。
        busy = [i for i in ntrip_bus.probe_slots(self.namespace, self.shards)
                if i != ntrip_bus.MASTER_IDX]
        if busy:
            killed = ntrip_bus.reap_orphan_shards(self.namespace)
            log_warning(f"发现遗留 shard 占用总线地址 idx={busy}，"
                        f"已强制结束 pid={killed}")
            busy = [i for i in ntrip_bus.probe_slots(self.namespace, self.shards)
                    if i != ntrip_bus.MASTER_IDX]
            if busy:
                self.bus.close()
                self.bus = None
                raise RuntimeError(
                    f"总线地址仍被占用（idx={busy}，命名空间={self.namespace}）："
                    f"请手工 pkill -f --shard-worker 后重试")

        for idx in range(self.shards):
            self._spawn_fork(idx)
        log_system_event(
            f"多进程分片已启动：{self.shards} 个 shard，源站 pin={self.source_pin}，"
            f"总线命名空间={self.namespace}，master pid={os.getpid()}")

    def _spawn_fork(self, idx: int):
        """启动期（零线程）的 fork。**只能由 `fork_children` 调用。**"""
        sys.stdout.flush()
        sys.stderr.flush()
        pid = os.fork()
        if pid == 0:
            # ---- 子进程 ----
            code = 1
            try:
                # 父进程的 master 端点不能让子进程持有：那是**同一个**
                # 接收队列（fork 复制的是 fd 指向的 open file description），
                # 子进程留着只会让 master 的收包行为变得难以解释。
                if self.bus is not None:
                    try:
                        self.bus.close()
                    except Exception:
                        pass
                    self.bus = None
                code = shard_child_main(idx, self.shards, self.namespace,
                                        self.source_pin,
                                        expected_parent=os.getppid())
            except BaseException:
                import traceback
                traceback.print_exc()
            finally:
                # 必须 os._exit：子进程若走正常返回，会把父进程的 atexit /
                # 解释器收尾跑一遍（包括父进程注册的清理函数）
                os._exit(code or 0)
        self.children[idx] = pid
        self._forked_at[idx] = time.time()
        log_system_event(f"已 fork shard {idx}（pid={pid}）")

    def _spawn_exec(self, idx: int):
        """重启路径：exec 一个全新进程，**不从多线程 master fork**。

        启动期的 fork 是安全的（父进程零线程、零 DB 连接），但 `poll()` 里
        的重启不是——那时 master 已经有 Flask / socketio / 统计 / 总线读
        四条线程，fork 出来的子进程会继承：

        * **Web 监听 fd（5757）**：子进程活着，端口就一直被占着。下次 master
          重启时 `check_environment()` 的 bind 探测失败 → `sys.exit(1)` →
          systemd 重启循环。WSL 实测：父进程 listen 后 fork，子进程里
          `bind` 同端口直接 `EADDRINUSE`，Python 3.12 还会告警
          `multi-threaded, use of fork() may lead to deadlocks`。
        * SQLite 连接：两个进程共用同一个 fd 指向的 file description。
        * 其它线程持有的锁：子进程里没有那个线程，锁却还是"已被持有"。

        `subprocess` 默认 `close_fds=True`，exec 后的进程只留 0/1/2；
        再加上 `PR_SET_PDEATHSIG`（见 `shard_child_main`），孤儿也就没有了。
        代价只是重新 import 一次（~0.3s），对"崩了才走"的路径完全可接受。
        """
        main_py = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'main.py')
        argv = [sys.executable, main_py,
                '--shard-worker', str(idx),
                '--shard-count', str(self.shards),
                '--bus-namespace', self.namespace,
                '--master-pid', str(os.getpid())]
        try:
            proc = subprocess.Popen(argv, close_fds=True,
                                    stdin=subprocess.DEVNULL)
        except OSError as exc:
            log_error(f"拉起 shard {idx} 失败（{exc}），10s 后重试")
            self._next_spawn[idx] = time.time() + _RESTART_BACKOFF[-1]
            return
        self.children[idx] = proc.pid
        self._procs[idx] = proc
        self._forked_at[idx] = time.time()
        log_system_event(f"已重新拉起 shard {idx}（exec 全新进程，pid={proc.pid}）")

    def start_stats_reader(self):
        """master 起一个线程收 STATS（唯一允许在 master 里跑的 I/O 线程）。"""
        if self.bus is None:
            return
        # 明细视图必须在 fork 之后建：这个单例会被子进程继承，而子进程
        # 根本不需要它（它们没有 Web）。放在这里，fork 出去的 shard 就是干净的。
        from . import cluster_view
        from . import ntrip_bus as _bus
        self.mount_table = cluster_view.init_mount_table()
        # 在线连接表：`[io] user_sync_interval = 0` 时不建通道，
        # Web 的用户面板退化为只显示账号数（其余一切照常）。
        self.user_table = cluster_view.get_user_table()
        if not self._user_sync_interval():
            self.user_table = None
            log_warning('分片下在线用户明细已关闭（[io] user_sync_interval=0），'
                        'Web 只显示账号数')
        # Web 删除/重命名挂载点时，master 只能把"断开"下发到各 shard：
        # 源站的 socket 在某个 shard 的 reactor 里，master 这边没有连接可断。
        cluster_view.set_kick_hook(
            lambda mount, reason: self.bus.publish_control(
                _bus.KIND_MOUNT_KICK, mount, reason))
        # 踢账号同理：客户端 socket 在某个 shard 的 reactor 里，master 的
        # forwarder 是空的。不广播的话，Web 改了口令但旧会话照样收数据。
        # 返回值固定 0：这里只能报告"广播了几份"，冒充"踢掉几条连接"会让
        # 调用方（日志/接口）显示一个永远对不上的数字 —— 准确条数在下一个
        # 用户快照里自然出现。
        def _kick_user(username, reason='user_kicked'):
            self.bus.publish_control(_bus.KIND_USER_KICK, username, reason)
            return 0

        cluster_view.set_user_kick_hook(_kick_user)
        self._taps_active: set = set()
        self._taps_next = 0.0
        self._reader_thread = threading.Thread(
            target=self._stats_loop, name='shard-stats', daemon=True)
        self._reader_thread.start()

    def _stats_loop(self):
        bus = self.bus
        if bus is None:
            return
        import json
        from . import ntrip_bus as _bus
        from . import cluster_state as _cs

        cluster = _cs.get_cluster_state()
        apply_on = getattr(cluster, 'apply_mount_on', None)
        apply_off = getattr(cluster, 'apply_mount_off', None)
        apply_snap = getattr(cluster, 'apply_snap', None)

        while not self._stop.is_set():
            try:
                frames = bus.recv_batch(64)
            except Exception:
                time.sleep(0.2)
                continue
            # 没有自己的 socket 事件循环，只能轮询；100ms 的代价在
            # master 侧可以忽略（它不承担数据面）。注意 sleep 放在**循环末尾**：
            # `_sync_taps` / `_sync_users` 必须无条件每轮跑到。写在
            # `if not frames: continue` 之后的话，总线一安静（shard 全挂、
            # 刚启动还没起）这两条自愈路径就一起停摆 —— 而"总线安静"
            # 恰恰是最需要重新对齐的时刻。
            for kind, _shard, _seq, payload, _mount in frames:
                if kind == ntrip_bus.KIND_DATA:
                    # 只有被 tap 的挂载点才会走到这里（master 平时收不到 DATA）。
                    # 送进本进程的 forwarder：Web 的解析线程是通过
                    # `register_subscriber()` 挂在它上面的，这样解析器一行都不用改。
                    # `origin='bus'` 保证不会再往总线上发一遍（否则回声）。
                    if _mount:
                        try:
                            from . import forwarder as _fwd
                            _fwd.upload_data(_mount, bytes(payload), origin='bus')
                        except Exception as exc:
                            log_debug(f"解析数据写入转发器失败 [{_mount}]: {exc}")
                    continue
                if kind == ntrip_bus.KIND_STATS:
                    try:
                        stats = json.loads(bytes(payload).decode('utf-8'))
                    except Exception:
                        continue
                    idx = stats.get('idx')
                    if isinstance(idx, int):
                        self.stats.apply(idx, stats)
                        if self.mount_table is not None:
                            self.mount_table.apply_stats(idx, stats)
                elif kind == _bus.KIND_MOUNT_ON and apply_on is not None:
                    # master 也要维护挂载点视图：它没有内存表，视图是唯一来源
                    name, rest = _bus.split_name(payload)
                    if name:
                        apply_on(name.decode('utf-8', 'replace'),
                                 bytes(rest).decode('utf-8', 'replace'))
                elif kind == _bus.KIND_MOUNT_OFF and apply_off is not None:
                    name, _reason = _bus.split_name(payload)
                    if name:
                        apply_off(name.decode('utf-8', 'replace'))
                elif kind == _bus.KIND_SNAP and apply_snap is not None:
                    raw = bytes(payload)
                    apply_snap([n.decode('utf-8', 'replace')
                                for n in raw.split(b'\n') if n])
                elif kind == _bus.KIND_STR_REQ:
                    # 刚起的 shard 主动要表（exec 重启的进程一定错过广播）。
                    # 立刻回，不等 30s 兜底刷新：这段时间里连到它上面的客户端
                    # 只会拿到 CAS+NET，看起来就像"客户端软件拉不到 STR 表"。
                    self._sync_str(force=True)
                elif kind == _bus.KIND_STR_DATA:
                    self._apply_ext_str(_shard, bytes(payload))
                elif kind == _bus.KIND_USERS_REP and self.user_table is not None:
                    # 帧头的 shard 字段就是发送者下标（shard 发 REP 时没改 sender）
                    try:
                        doc = json.loads(bytes(payload).decode('utf-8'))
                    except Exception:
                        continue
                    if self.user_table.apply_reply(_shard, doc):
                        self._users_last = self.user_table.stats()

            self._sync_taps()
            self._sync_users()
            self._sync_str()
            if not frames:
                time.sleep(0.1)

    @staticmethod
    def _user_sync_interval() -> float:
        """在线连接快照的同步周期（秒）。0 = 关闭这条通道。"""
        try:
            value = float(getattr(config, 'IO_USER_SYNC_INTERVAL', 5.0))
        except (TypeError, ValueError):
            value = 5.0
        return max(0.0, value)

    def _sync_users(self) -> None:
        """每秒调一次：到点了就向各 shard 要一份在线连接快照。

        为什么是"轮询全量"而不是"连接事件增量"：总线是 `SOCK_DGRAM`，
        增量丢一帧就是"这条连接在 master 上永远在线"，还得再写一套补偿；
        全量丢一帧只是这一轮不更新，下一轮自动纠正。12,000 连接约
        340KB/s、master 侧 1~2% 单核，换掉一整套一致性逻辑是划算的。

        频率刻意压到 5 秒（不是 1 秒）：Web 的在线用户面板本身也是 3 秒一轮
        全量推送，再快没有观察者。
        """
        bus = self.bus
        if bus is None or self.user_table is None:
            return
        interval = self._user_sync_interval()
        if interval <= 0:
            return
        now = time.time()
        if now < self._users_next:
            return
        # 表还空着时用 1 秒的节奏：冷启动、刚打开面板、客户端刚连上这几种
        # 情况下，没人愿意等 5 秒才看到第一行。表非空后回到配置的周期。
        # 空表时一帧只有几十字节，1 Hz 的成本可以忽略；12,000 连接时表不空，
        # 不会走到这个分支。
        try:
            if self.user_table.count() == 0:
                interval = min(interval, 1.0)
        except Exception:
            pass
        self._users_next = now + interval
        self._users_req += 1
        bus.publish_users_req(self._users_req)

    def _apply_ext_str(self, shard: int, payload: bytes) -> None:
        """收下 pin 回传的外部 STR 分片，收齐后整体替换。"""
        if shard != self.source_pin:
            return
        import json
        try:
            doc = json.loads(payload.decode('utf-8'))
        except Exception:
            return
        rows = doc.get('rows') or []
        parts = int(doc.get('parts') or 1)
        part = int(doc.get('part') or 0)
        epoch = int(doc.get('epoch') or 0)
        truncated = bool(doc.get('truncated'))

        if parts <= 1:
            self._ext_str_buf = None
            self._install_ext_str(epoch, rows, truncated)
            return
        if part == 0 or self._ext_str_buf is None or self._ext_str_epoch != epoch:
            self._ext_str_buf = [None] * parts
            self._ext_str_epoch = epoch
        buf = self._ext_str_buf
        if part < len(buf):
            buf[part] = rows
        if not all(chunk is not None for chunk in buf):
            return
        merged = [row for chunk in buf for row in chunk]
        self._ext_str_buf = None
        self._install_ext_str(epoch, merged, truncated)

    def _install_ext_str(self, epoch: int, rows, truncated: bool) -> None:
        table = {}
        for row in rows:
            try:
                name, line = row[0], row[1]
            except (TypeError, IndexError):
                continue
            if name and line:
                table[str(name)] = str(line)
        self._ext_str = table
        self._ext_str_truncated = bool(truncated)
        if truncated:
            log_info(f"外部 STR 行数超过上报上限，SOURCETABLE 只带前 "
                     f"{len(table)} 条（epoch={epoch}）")
        else:
            log_debug(f"收到外部 STR {len(table)} 行（epoch={epoch}）")

    def _sync_str(self, force: bool = False) -> None:
        """把 master 汇总的 STR 行广播给各 shard（SOURCETABLE 用）。

        为什么必须发：`build_sourcetable_content()` 只看得见**本进程**的在线
        挂载点。分片下客户端按 SO_REUSEPORT 随机落 shard，只有持有源站的那个
        进程知道 STR 行，其余 N-1 个只能回 CAS+NET —— 现象是客户端"拉不到
        STR 表"，但填挂载点名又能正常收数据。

        按**内容**发而不是每秒发：STR 行只在源站 RTCM 消息类型/坐标变化时才
        改，稳态下恒定。外部挂载点上千条时整表 150KB，每秒广播一次纯属浪费；
        这里只在签名变化时发，另有 `STR_REFRESH_SECONDS` 的兜底刷新处理漏帧。
        """
        bus = self.bus
        table = self.mount_table
        if bus is None or table is None:
            return
        now = time.time()
        if not force and now < self._str_check:
            return
        self._str_check = now + 1.0

        # 外部 relay 的全量 STR 单独拉（不走 STATS 的 200 条采样）。
        # 启动第一轮立刻拉：否则 master 手里没有外部行，外部挂载点在整个
        # SOURCETABLE 里缺席（客户端查不到，但 Web 上还在线，很像"表坏了"）。
        if now >= self._ext_pull_next:
            self._ext_pull_next = now + ntrip_bus.STR_PULL_SECONDS
            try:
                bus.publish_str_pull(self.source_pin)
            except Exception as exc:
                log_debug(f"拉起外部 STR 失败: {exc}")

        try:
            local_map = table.str_map()
        except Exception as exc:
            log_debug(f"读取全站 STR 表失败: {exc}")
            return
        # 合并优先级：外部全量 → 集群视图（含本机行，本机永远覆盖外部同名）
        rows = {}
        for name, line in self._ext_str.items():
            rows[name] = line
        rows.update(local_map)
        joined = '\n'.join('%s=%s' % (name, rows[name]) for name in sorted(rows))
        sig = zlib.crc32(joined.encode('utf-8'))
        if not force and sig == self._str_sig and now < self._str_refresh:
            return
        self._str_sig = sig
        self._str_rows = len(rows)
        self._str_epoch += 1
        self._str_refresh = now + ntrip_bus.STR_REFRESH_SECONDS
        if not rows:
            # 空表也要广播一次：否则源站全下线后各 shard 的缓存永远留着旧行，
            # SOURCETABLE 会一直报已经不存在的挂载点（客户端连上就 404）。
            bus.publish_str_table(self._str_epoch, [])
            return
        frames = bus.publish_str_table(self._str_epoch, list(rows.items()))
        log_debug(f"已广播全站 STR 表 {len(rows)} 行（{frames} 帧，"
                  f"epoch={self._str_epoch}）")

    def _sync_taps(self) -> None:
        """把"master 本地谁在订阅解析"同步成各 shard 的 TAP 集合。

        触发源是 `forwarder.subscribers` —— Web 的解析线程通过
        `register_subscriber()` 挂在 master 的 forwarder 上。用 1 Hz 轮询
        而不是在 register/unregister 里打钩子，有两个理由：

        * 解析线程的生死有好几条路径（退订、TTL 超时、源站离线、重启），
          每条都挂钩子就有一处漏挂 → 那条挂载点永远在往 master 抄字节；
        * 轮询天然自愈：master 重启、控制帧丢一帧，1 秒后就重新对齐了。

        代价是"点开面板到出数据"多 1 秒，而解析线程自己还有 5 秒的统计
        预热期，这一点延迟看不出来。
        """
        bus = self.bus
        if bus is None:
            return
        now = time.time()
        if now < self._taps_next:
            return
        self._taps_next = now + 1.0

        from . import forwarder as _fwd
        from . import ntrip_bus as _bus
        from . import cluster_state as _cs

        try:
            fw = _fwd.get_forwarder()
            lock = getattr(fw, 'subscriber_lock', None)
            if lock is not None:
                with lock:
                    wanted = set(fw.subscribers.keys())
            else:
                wanted = set(fw.subscribers.keys())
        except Exception:
            wanted = set()

        # 只对真正在线的挂载点开 tap：源站已经下线时开 tap 没有任何数据，
        # 只会让 master 白留一个 RingBuffer。
        cluster = _cs.get_cluster_state()
        wanted = {m for m in wanted if cluster.mount_online(m)}

        if wanted != self._taps_active:
            log_info(f"解析回传集合变更：{sorted(self._taps_active)} -> "
                     f"{sorted(wanted)}（本地订阅者="
                     f"{sorted(_fwd.get_forwarder().subscribers.keys())}）")
        for mount in sorted(wanted - self._taps_active):
            bus.publish_control(_bus.KIND_TAP_ON, mount)
            log_info(f"开始回传 [{mount}] 的字节流（Web 实时解析）")
        for mount in sorted(self._taps_active - wanted):
            bus.publish_control(_bus.KIND_TAP_OFF, mount)
            try:
                _fwd.remove_mount_buffer(mount)
            except Exception:
                pass
            log_info(f"停止回传 [{mount}] 的字节流")
        self._taps_active = wanted

    def poll(self) -> None:
        """回收已死的子进程，并按退避时间把它们重新拉起来。

        由 master 主循环每秒调一次。**这个方法必须立刻返回**：它和 Web 存活
        检测、信号处理在同一条循环上，任何 `sleep` 都会让"Ctrl+C 十秒没反应"
        ——退避改成时间戳排程（`_next_spawn`），到点了下一轮自然拉起。
        """
        now = time.time()

        for idx, pid in list(self.children.items()):
            try:
                done, status = os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                # 已经被别人回收（或被 signal 处理抢先）：按已退出处理
                done, status = pid, 0
            if done == 0:
                continue
            del self.children[idx]
            # 该 shard 的明细/连接桶立刻作废：靠 STALE_AFTER 也能自愈，但
            # 那是 6s（明细）/20s（连接），这期间 Web 会显示一个已经死掉的
            # 进程的连接。重启后 idx 复用、新快照整桶覆盖，不会残留脏数据。
            for table in (self.mount_table, self.user_table):
                drop = getattr(table, 'drop_shard', None)
                if drop is not None:
                    try:
                        drop(idx)
                    except Exception:
                        pass
            if self._stop.is_set():
                continue
            alive_for = now - self._forked_at[idx]
            # `status` 为 0 是**正常退出**（exit code 0），不是"没拿到状态"。
            # 旧写法 `waitstatus_to_exitcode(status) if status else -1` 把
            # 每一次正常退出都记成 code=-1，日志里看着像被信号打死。
            try:
                code = os.waitstatus_to_exitcode(status)
            except AttributeError:      # Python < 3.9
                code = (status >> 8) if status & 0xFF00 else -(status & 0x7F)
            self._restarts[idx] += 1
            # 刚起来就死 = 配置/端口/依赖问题，疯狂重启只会把日志刷满。
            # 这里仍然重启（宁可多试），但退避到 10s 并明确报错。
            delay = _RESTART_BACKOFF[min(self._restarts[idx] - 1,
                                         len(_RESTART_BACKOFF) - 1)]
            if alive_for > 60:
                self._restarts[idx] = 1
                delay = _RESTART_BACKOFF[0]
            log_error(f"shard {idx} 退出（code={code}，存活 {alive_for:.0f}s），"
                      f"{delay}s 后重启（第 {self._restarts[idx]} 次）")
            # 已经 waitpid 过：把结果写回 Popen，避免它析构时再等一次
            proc = self._procs.pop(idx, None)
            if proc is not None:
                try:
                    proc.returncode = int(code)
                except Exception:
                    pass
            self._next_spawn[idx] = now + delay

        if self._stop.is_set():
            return
        for idx in sorted(self._next_spawn):
            if idx in self.children:
                del self._next_spawn[idx]
                continue
            if now >= self._next_spawn[idx]:
                del self._next_spawn[idx]
                # 重启一律 exec：此刻 master 是多线程的，fork 会继承
                # Web 监听 fd 与线程锁（详见 `_spawn_exec`）
                self._spawn_exec(idx)

    def signal_all(self, signum: int) -> None:
        for idx, pid in list(self.children.items()):
            try:
                os.kill(pid, signum)
                log_system_event(f"已向 shard {idx}（pid={pid}）发送信号 {signum}")
            except ProcessLookupError:
                pass
            except OSError as exc:
                log_warning(f"给 shard {idx} 发信号失败: {exc}")

    def shutdown(self, grace: float = 15.0) -> None:
        """优雅停机：SIGTERM → 等 → SIGKILL。"""
        if not self.children:
            self._close_bus()
            return
        self._stop.set()
        self.signal_all(signal.SIGTERM)
        deadline = time.time() + max(1.0, grace)
        while time.time() < deadline:
            alive = False
            for idx, pid in list(self.children.items()):
                try:
                    done, _status = os.waitpid(pid, os.WNOHANG)
                except ChildProcessError:
                    done = pid
                if done:
                    self.children.pop(idx, None)
                else:
                    alive = True
            if not alive:
                break
            time.sleep(0.2)

        for idx, pid in list(self.children.items()):
            log_warning(f"shard {idx}（pid={pid}）在 {grace}s 内未退出，强制结束")
            try:
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
            except (ProcessLookupError, OSError):
                pass
            self.children.pop(idx, None)
            proc = self._procs.pop(idx, None)
            if proc is not None:
                proc.returncode = -9
        self._procs.clear()
        self._close_bus()

    def _close_bus(self):
        th = self._reader_thread
        if th is not None and th.is_alive():
            th.join(timeout=1.0)
        self._reader_thread = None
        if self.bus is not None:
            try:
                self.bus.close()
            except Exception:
                pass
            self.bus = None

    def describe(self) -> dict:
        return {
            'shards': self.shards,
            'source_pin': self.source_pin,
            'namespace': self.namespace,
            'children': dict(self.children),
            'restarts': list(self._restarts),
            'users': dict(self._users_last),
            'user_sync_interval': self._user_sync_interval(),
            # STR 表广播口径：`rows`=0 而集群里有挂载点，说明明细还没到；
            # `epoch` 一直不涨说明内容真的没变（这是正常状态，不是故障）。
            'str_epoch': self._str_epoch,
            'str_rows': self._str_rows,
            'external_str_rows': len(self._ext_str),
            'external_str_truncated': self._ext_str_truncated,
        }
