#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""跨进程状态门面（S0：单进程 read-through 实现）

## 为什么先做这一层

多进程分片真正会失效的**不是代码写法**，而是四条"本进程内存即事实"的假设：

1. 挂载点在线状态 = `connection.is_mount_online()` 的内存表；
2. 用户 / IP 连接计数 = `connection.try_reserve_slot()` 的内存计数；
3. 挂载点订阅者 = `forwarder.clients[mount]`；
4. 全局连接上限 = `config.MAX_CONNECTIONS`（每个进程各判一次）。

把这四条的**唯一入口**收敛到本模块后，S1 换后端（共享内存 + 总线）时，
不需要再去 8 个文件里逐个找调用点——这是 S0 的全部价值，也是它必须
先于任何分片代码落地的原因。

## S0 契约（改动必须守住）

1. **零行为变化**：`shards=1` 时每个方法与直连 `connection` / `forwarder`
   完全等价（同参数、同返回值、同异常）；
2. **不缓存**：每次现查。单进程下缓存只会制造"副本与事实漂移"，
   而多进程后端才需要本地副本（由总线维护）；
3. **不在 reactor 热路径加锁/分配**：`mount_online()` 是一次函数调用 +
   一次 dict 查找；`on_subscriber_change()` 是空函数；
4. **延迟解析**：所有委托都在**调用时**做 `connection.is_mount_online(...)`，
   而不是在初始化时把函数对象绑死。这样测试对模块属性做 monkeypatch
   （`tests/test_read_side.py` 的 Harness 就是这样）依然生效。

## 调用方约束

- `reserve()` / `release()` **只允许在认证线程**（AuthWorkerPool）里调用。
  reactor 线程碰它们等于同时踩 SQLite 与（将来的）进程间锁——那是硬红线。
- reactor 只允许调 `mount_online()` / `admit()` / `mount_owner()` 这类
  纯内存判定。
"""

from typing import Any, Dict, Optional, Tuple
import threading

__all__ = [
    'ClusterState',
    'SingleProcessState',
    'ShardedState',
    'get_cluster_state',
    'init_cluster_state',
    'reset_cluster_state',
    'set_cluster_state',
    'plan_admit',
]


# 惰性模块引用：方法内写 `from . import connection` 每次都要走一遍 import
# 机制（实测 +0.64µs/次），而 `mount_online()` 是可能被每连接调一次的路径，
# 必须把这笔开销摊平。缓存的是**模块对象**而不是函数对象 —— 属性查找仍发生
# 在调用时，所以测试对 `connection.is_mount_online` 做 monkeypatch 照样生效。
_mods: Dict[str, Any] = {}


def _mod(name: str):
    m = _mods.get(name)
    if m is None:
        import importlib
        m = importlib.import_module('.' + name, __package__)
        _mods[name] = m
    return m


class ClusterState:
    """接口定义（不做实现，子类覆盖）。

    这里写死方法签名，是为了让"多进程实现"与"单进程实现"在类型层面
    可互换——S1 加 `SharedMemoryState` 时不应该改动任何调用方。
    """

    shards = 1

    # ---------- 挂载点 ----------
    def mount_online(self, mount: str) -> bool:
        raise NotImplementedError

    def mount_available(self, mount: str) -> bool:
        raise NotImplementedError

    def mount_owner(self, mount: str) -> int:
        """该挂载点的源站归属 shard（单进程恒 0）"""
        raise NotImplementedError

    def on_mount_online(self, mount: str, ip: str = '') -> None:
        """源站上线通知（多进程实现写共享表 + 广播 MOUNT_ON）"""
        raise NotImplementedError

    def on_mount_offline(self, mount: str, reason: str = '') -> None:
        raise NotImplementedError

    # ---------- 订阅者 ----------
    def subscriber_count(self, mount: str) -> int:
        raise NotImplementedError

    def on_subscriber_change(self, mount: str, delta: int) -> None:
        """订阅者增减通知（多进程实现维护 subs_mask 位）"""
        raise NotImplementedError

    # ---------- 限流 ----------
    def reserve(self, username: str, mount: str, ip_address: str,
                user_agent: str = '', protocol_version: str = '1.0',
                client_socket: Any = None, limit: Optional[int] = None,
                ip_limit: Optional[int] = None,
                connection_id: Optional[str] = None
                ) -> Tuple[bool, Optional[str], Optional[str]]:
        raise NotImplementedError

    def release(self, username: str, connection_id: Optional[str] = None,
                mount: Optional[str] = None) -> Any:
        raise NotImplementedError

    # ---------- 容量 ----------
    def connection_limit(self) -> int:
        """本进程允许的连接上限（多进程 = MAX_CONNECTIONS // shards）"""
        raise NotImplementedError

    def admit(self, active: int) -> bool:
        return active < self.connection_limit()

    # ---------- 诊断 ----------
    def describe(self) -> Dict[str, Any]:
        raise NotImplementedError


class SingleProcessState(ClusterState):
    """S0 唯一实现：把每个方法原样转给现有的全局单例。

    **故意不缓存任何东西**。任何一个 `self._cache` 都会让"内存副本与事实
    不一致"提前发生，而 S0 的目标恰恰是证明"调用点已经全部收口"，
    不是提前实现多进程语义。
    """

    backend = 'single-process'
    shards = 1

    def __init__(self, requested_shards: int = 1):
        self.requested_shards = max(1, int(requested_shards or 1))

    # ---------- 挂载点 ----------
    def mount_online(self, mount: str) -> bool:
        return bool(_mod('connection').is_mount_online(mount))

    def mount_available(self, mount: str) -> bool:
        return bool(_mod('connection').is_mount_available(mount))

    def mount_owner(self, mount: str) -> int:
        return 0

    def on_mount_online(self, mount: str, ip: str = '') -> None:
        return None

    def on_mount_offline(self, mount: str, reason: str = '') -> None:
        return None

    # ---------- 订阅者 ----------
    def subscriber_count(self, mount: str) -> int:
        try:
            fw = _mod('forwarder').get_forwarder()
        except Exception:
            return 0
        clients = getattr(fw, 'clients', None)
        if clients is None:
            return 0
        lock = getattr(fw, 'client_lock', None)
        if lock is None:
            return len(clients.get(mount) or ())
        with lock:
            return len(clients.get(mount) or ())

    def on_subscriber_change(self, mount: str, delta: int) -> None:
        # 单进程下真值就是 forwarder.clients，无需第二份计数。
        return None

    # ---------- 限流 ----------
    def reserve(self, username: str, mount: str, ip_address: str,
                user_agent: str = '', protocol_version: str = '1.0',
                client_socket: Any = None, limit: Optional[int] = None,
                ip_limit: Optional[int] = None,
                connection_id: Optional[str] = None):
        return _mod('connection').try_reserve_slot(
            username, mount, ip_address,
            user_agent=user_agent, protocol_version=protocol_version,
            client_socket=client_socket, limit=limit, ip_limit=ip_limit,
            connection_id=connection_id)

    def release(self, username: str, connection_id: Optional[str] = None,
                mount: Optional[str] = None):
        return _mod('connection').remove_user_connection(
            username, connection_id, mount)

    # ---------- 容量 ----------
    def connection_limit(self) -> int:
        return max(1, int(getattr(_mod('config'), 'MAX_CONNECTIONS', 5000))) // self.shards

    # ---------- 诊断 ----------
    def describe(self) -> Dict[str, Any]:
        cfg = _mod('config')
        return {
            'backend': self.backend,
            'shards': self.shards,
            'requested_shards': self.requested_shards,
            'connection_limit': self.connection_limit(),
            'max_connections': int(getattr(cfg, 'MAX_CONNECTIONS', 5000)),
            'multi_process_ready': False,
        }


_instance: Optional[ClusterState] = None


class ShardedState(ClusterState):
    """S1 多进程后端：**挂载点在线视图由总线维护**，其余仍在本进程。

    为什么 S1 不做共享内存（这是刻意的，不是省事）：

    * 共享表要解决的是"归属仲裁"（同一 mount 不能有两个 owner），那是 S2
      的跨进程接管才有的问题。S1 把源站钉在 shard 0，归属天然唯一。
    * 在线集合很小（工程上 <50 个挂载点），1 Hz 一条全量快照的代价可以忽略，
      而且**天然自愈**：丢一帧 CTL 最多错 1 秒，不需要 CAS 修复、不需要 epoch。
    * 增量 + 全量并存的意义：MOUNT_ON/OFF 让状态切换立刻可见（订阅不会因为
      等快照而 404），SNAP 让任何漏掉的增量在 1 秒内被纠正（防"误踢整个
      shard 的客户端"这类事故，见设计 §8 风险 2）。

    线程模型：`apply_*` 只在 reactor 线程（收总线）执行；`on_mount_*` 由认证
    线程在登记完成后调用（要发总线）。两边都会碰 `_mounts`，所以有一把
    极轻的锁——频率是"源站上下线"，不是每帧。
    """

    backend = 'sharded'

    def __init__(self, idx: int, shards: int, bus, source_pin: int = 0):
        self.idx = int(idx)
        self.shards = max(2, int(shards))
        self.bus = bus
        self.source_pin = int(source_pin)
        self._mounts = set()
        self._ip = {}
        self._lock = threading.Lock()
        self._snap_applied = 0

    # ---------- 挂载点 ----------
    def mount_online(self, mount: str) -> bool:
        with self._lock:
            if mount in self._mounts:
                return True
        # 本进程自己的源站（pin shard）：内存表就是权威，不等快照
        return bool(_mod('connection').is_mount_online(mount))

    def mount_available(self, mount: str) -> bool:
        if self.mount_online(mount):
            return True
        return bool(_mod('connection').is_mount_available(mount))

    def mount_owner(self, mount: str) -> int:
        return self.source_pin

    def on_mount_online(self, mount: str, ip: str = '') -> None:
        with self._lock:
            self._mounts.add(mount)
            if ip:
                self._ip[mount] = ip
        if self.bus is not None:
            self.bus.publish_mount_on(mount, ip)

    def on_mount_offline(self, mount: str, reason: str = '') -> None:
        with self._lock:
            self._mounts.discard(mount)
            self._ip.pop(mount, None)
        if self.bus is not None:
            self.bus.publish_mount_off(mount, reason)

    # ---------- 总线上收到的控制帧（reactor 线程调用） ----------
    def apply_mount_on(self, mount: str, ip: str = '') -> None:
        with self._lock:
            self._mounts.add(mount)
            if ip:
                self._ip[mount] = ip

    def apply_mount_off(self, mount: str) -> None:
        with self._lock:
            self._mounts.discard(mount)
            self._ip.pop(mount, None)

    def apply_snap(self, mounts) -> set:
        """全量替换。**必须替换而不是合并**：合并永远清不掉"已经下线"的挂载点，
        那会让本 shard 的客户端在源站死掉后一直不被 idle 超时踢掉（假在线）。

        返回**被移除**的挂载点集合：调用方（reactor）要靠它给这些挂载点
        排"下线收尾"（删本地缓冲区 + 踢本 shard 的订阅者）。只靠 MOUNT_OFF
        会漏——总线是 dgram，对端没起来/队列满的那一帧就是永久丢失，
        而漏一次的代价是客户端挂到 600 秒 idle 才被回收。
        """
        with self._lock:
            new = set(mounts)
            removed = self._mounts - new
            self._mounts = new
        self._snap_applied += 1
        return removed

    def mounts_view(self):
        with self._lock:
            return tuple(self._mounts)

    def publish_snapshot(self) -> None:
        if self.bus is None:
            return
        with self._lock:
            names = tuple(self._mounts)
        self.bus.publish_snap(names)

    # ---------- 订阅者 ----------
    def subscriber_count(self, mount: str) -> int:
        try:
            fw = _mod('forwarder').get_forwarder()
        except Exception:
            return 0
        clients = getattr(fw, 'clients', None)
        if clients is None:
            return 0
        lock = getattr(fw, 'client_lock', None)
        if lock is None:
            return len(clients.get(mount) or ())
        with lock:
            return len(clients.get(mount) or ())

    def on_subscriber_change(self, mount: str, delta: int) -> None:
        # subs_mask（owner 只向"有订阅者的 shard"广播）是 S2 的优化：
        # S1 全量广播 N-1 份，帧数 = f×(N-1)，与订阅者数量无关，先不做。
        return None

    # ---------- 限流 ----------
    # S1 仍是**进程内**名额（每 shard 各判一次，实际上限 ×N）。全局计数要
    # 一把进程间锁 + 共享哈希表，属 S3 控制面。压测用的 upload_only 匿名
    # 占位用户名本来就不受单用户上限约束，所以 S1 的闸门不受影响。
    def reserve(self, username: str, mount: str, ip_address: str,
                user_agent: str = '', protocol_version: str = '1.0',
                client_socket: Any = None, limit: Optional[int] = None,
                ip_limit: Optional[int] = None,
                connection_id: Optional[str] = None):
        return _mod('connection').try_reserve_slot(
            username, mount, ip_address,
            user_agent=user_agent, protocol_version=protocol_version,
            client_socket=client_socket, limit=limit, ip_limit=ip_limit,
            connection_id=connection_id)

    def release(self, username: str, connection_id: Optional[str] = None,
                mount: Optional[str] = None):
        return _mod('connection').remove_user_connection(
            username, connection_id, mount)

    # ---------- 容量 ----------
    def connection_limit(self) -> int:
        """本 shard 的连接上限 = 全局上限 / shards。

        向上取整：`MAX_CONNECTIONS=20000, shards=3` 时每 shard 6,667，
        三个加起来 20,001，多出来的 1 条比"总和少 2 条"更容易解释。
        """
        total = max(1, int(getattr(_mod('config'), 'MAX_CONNECTIONS', 5000)))
        return max(1, -(-total // self.shards))

    # ---------- 诊断 ----------
    def describe(self) -> Dict[str, Any]:
        with self._lock:
            view = len(self._mounts)
        info = {
            'backend': self.backend,
            'idx': self.idx,
            'shards': self.shards,
            # 与 SingleProcessState 的键保持一致：main.py 启动时按统一结构
            # 打一行日志，缺键会直接把 master 打成 KeyError 起不来。
            'requested_shards': self.shards,
            'source_pin': self.source_pin,
            'view_mounts': view,
            'snap_applied': self._snap_applied,
            'connection_limit': self.connection_limit(),
            'multi_process_ready': True,
        }
        if self.bus is not None:
            info['bus'] = self.bus.stats()
        return info


def init_cluster_state(shards: Optional[int] = None,
                       idx: int = 0,
                       bus=None) -> ClusterState:
    """初始化（幂等）。`main.py` 启动时调用一次；测试可反复调用。

    `shards > 1` 且 **拿到了 bus** 才走多进程后端。只有 `shards > 1` 而没有
    bus 时仍然告警并按 1 跑——半开的多进程状态（每进程一份独立视图）比
    单进程更糟，宁可明确退化。
    """
    global _instance
    if shards is None:
        try:
            from . import config
            shards = int(getattr(config, 'IO_SHARDS', 1) or 1)
        except Exception:
            shards = 1
    shards = max(1, int(shards or 1))

    if shards > 1 and bus is not None:
        if _instance is None:
            pin = 0
            try:
                from . import config
                pin = int(getattr(config, 'IO_SOURCE_PIN', 0) or 0)
                if pin < 0:
                    pin = 0
            except Exception:
                pin = 0
            _instance = ShardedState(idx=idx, shards=shards, bus=bus,
                                     source_pin=pin)
        return _instance

    if shards > 1:
        from .logger import log_warning
        log_warning(
            f"[io] shards={shards} 已配置，但没有可用的跨进程总线（未 fork 或"
            f"平台不支持 unix dgram），本次按 shards=1 单进程运行。")

    if _instance is None:
        _instance = SingleProcessState(requested_shards=shards)
    return _instance


def get_cluster_state() -> ClusterState:
    """取门面。未初始化时按配置懒初始化（测试与脚本直接调也安全）。"""
    if _instance is None:
        return init_cluster_state()
    return _instance


def reset_cluster_state() -> None:
    """仅测试用：清掉单例，便于替换替身。"""
    global _instance
    _instance = None


def set_cluster_state(state: Optional[ClusterState]) -> None:
    """仅测试用：注入替身（spy / 假后端）。

    生产代码**不允许**调用——它会让"同一个进程里两个门面"变成可能，
    而 S1 之后两个门面意味着两套视图。
    """
    global _instance
    _instance = state


def plan_admit(active: int, limit: int) -> bool:
    """纯函数版本（单测用，避免为了测一个比较去建整套状态）"""
    return active < max(1, int(limit))
