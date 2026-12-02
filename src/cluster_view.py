#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""分片模式下 master 的挂载点明细视图。

## 为什么需要它

`shards > 1` 时 master 只有 Web + 监督，没有数据面：它的
`connection.get_connection_manager()` 是一张永远空的表（源站在 shard 里）。
于是 Web 上的 STR 表、挂载点明细、速率/字节、在线订阅数全都空白，而顶部
"在线连接"却是真实数字 —— 同一个页面上两套口径。

`ShardedState` 只同步了"哪些挂载点在线"。本模块把**展示层要的其余部分**
补上：

    shard 每秒 STATS ──► RemoteMountTable ──► ShardMountView ──► Web

`ShardMountView` 刻意做成 `ConnectionManager` 的**同名只读子集**：路由里不
用写 `if 分片`，只把"取实例"换一个函数（`web._cm()`），单进程与分片走同一
段代码路径。少一处分支，就少一处"只在某个模式下才炸"的地方。

## 边界（刻意不做）

* **不提供写方法**。`remove_mount_connection` 之类在 master 上是 no-op：
  源站的 socket 在 shard 的 reactor 里，只有那边能真断。Web 的删除/改名
  通过总线控制帧下发（见 `ntrip_bus.KIND_MOUNT_KICK`）。
* **不提供 `get_online_users()` 明细**。每条连接的用户名/IP 要有跨进程共享
  表才有意义，那是控制面的事。分片下 Web 只显示账号数汇总。
* **不做权威判定**。`mount_online()` 仍归 `cluster_state`——它靠 1 Hz SNAP
  自愈，比这里的明细更及时；本模块只负责"展示得出来"。
"""

import threading
import time
from typing import Any, Dict, List, Optional

__all__ = [
    'RemoteMountTable', 'ShardMountView',
    'get_mount_table', 'init_mount_table', 'reset_mount_table',
    'get_mount_view', 'set_kick_hook', 'kick_mount',
]

#: 某个 shard 超过这么久没上报，就不再采信它的明细。
#: 上报周期是 1s，给 6 倍余量：GC 抖动、CPU 抢占都不至于让整张表闪空。
STALE_AFTER = 6.0

#: 单帧明细最多带多少个挂载点。unix dgram 单包受 SO_SNDBUF 限制
#: （默认 212992，单包实用上限约 100KB），一条明细约 700B，16 条 ≈ 11KB，
#: 在 200 个挂载点时也只需要 13 帧，不会踩到上限。
DETAIL_CHUNK = 16

#: 外部挂载点明细一帧最多带多少条（它们是 relay 缓存里的行，可能上千条）
EXTERNAL_LIMIT = 200


class RemoteMountTable:
    """master 侧：各 shard 上报的挂载点明细（线程安全）。

    按 shard 分桶而不是按挂载点合并，原因有两个：

    1. **归属可见**。同一个挂载点在 S1 只会有一个 owner（源站钉在 pin），
       但接管/重连的瞬间可能两个 shard 都有一段旧快照；分桶后可以按上报
       时间挑最新的，而不是让旧数据覆盖新数据。
    2. **清理干脆**。某个 shard 挂了，直接丢掉它那一桶就行，不需要在合并
       后的表里反查"这些条目是谁给的"。
    """

    def __init__(self):
        self._lock = threading.Lock()
        # idx -> {'ts': float, 'detail': {mount: dict}, 'subs': {mount: int},
        #         'external': list, 'relays': dict, '_buf': list|None}
        self._shards: Dict[int, Dict[str, Any]] = {}
        #: 每次明细替换自增。Web 的 0.5s 推送循环拿它做"有没有变"的签名，
        #: 比逐条比较字典便宜得多。
        self._version = 0

    # ------------------------------------------------------------------ 写
    def apply_stats(self, idx: int, stats: dict) -> bool:
        """收下某个 shard 的一条 STATS。返回是否真的改动了明细。

        明细分批（`detail_part` / `detail_parts`）时必须**收齐才替换**：
        中途替换会让 Web 上的 STR 表在 1 秒里闪过一个不完整的版本。
        """
        if not isinstance(idx, int):
            return False
        now = time.time()
        changed = False
        with self._lock:
            entry = self._shards.get(idx)
            if entry is None:
                entry = {'ts': now, 'detail': {}, 'subs': {},
                         'external': [], 'relays': {}, '_buf': None}
                self._shards[idx] = entry
            entry['ts'] = now

            subs = stats.get('subs')
            if isinstance(subs, dict):
                entry['subs'] = {str(k): int(v or 0) for k, v in subs.items()
                                 if v}

            parts = stats.get('detail_parts')
            if isinstance(parts, int) and parts > 1:
                part = int(stats.get('detail_part') or 0)
                if part == 0 or entry.get('_buf') is None:
                    entry['_buf'] = [None] * parts
                buf = entry['_buf']
                if part < len(buf):
                    buf[part] = stats.get('mount_detail') or []
                if all(chunk is not None for chunk in buf):
                    merged = {}
                    for chunk in buf:
                        for item in chunk:
                            name = (item or {}).get('mount_name')
                            if name:
                                merged[name] = item
                    entry['detail'] = merged
                    entry['_buf'] = None
                    self._version += 1
                    changed = True
            elif 'mount_detail' in stats:
                merged = {}
                for item in (stats.get('mount_detail') or []):
                    name = (item or {}).get('mount_name')
                    if name:
                        merged[name] = item
                entry['detail'] = merged
                entry['_buf'] = None
                self._version += 1
                changed = True

            ext = stats.get('external_rows')
            if isinstance(ext, list):
                entry['external'] = ext[:EXTERNAL_LIMIT]
                self._version += 1
                changed = True
            relays = stats.get('relays')
            if isinstance(relays, dict):
                entry['relays'] = relays
        return changed

    def drop_shard(self, idx: int) -> None:
        with self._lock:
            if self._shards.pop(idx, None) is not None:
                self._version += 1

    # ------------------------------------------------------------------ 读
    def _alive_locked(self, now: Optional[float] = None) -> List[Dict[str, Any]]:
        now = time.time() if now is None else now
        return [e for e in self._shards.values()
                if now - e['ts'] <= STALE_AFTER]

    def _subs_locked(self, mount: str) -> int:
        return sum(int(e['subs'].get(mount, 0)) for e in self._alive_locked())

    def mounts(self) -> Dict[str, dict]:
        """合并后的在线挂载点明细：`{mount: mount_info_dict}`。

        `subscribers` 是**跨 shard 求和**的：订阅者散落在每个 shard 上，
        只看 owner 那一桶会永远显示 0。
        """
        out: Dict[str, dict] = {}
        now = time.time()
        with self._lock:
            alive = self._alive_locked(now)
            # 同一挂载点多个 shard 都报了（接管瞬间）：取上报时间最新的那份
            best: Dict[str, tuple] = {}
            for entry in alive:
                for name, detail in entry['detail'].items():
                    ts = float(detail.get('_ts') or entry['ts'])
                    if name not in best or ts >= best[name][0]:
                        best[name] = (ts, detail)
            for name, (_ts, detail) in best.items():
                merged = dict(detail)
                merged.pop('_ts', None)
                merged['subscribers'] = self._subs_locked(name)
                out[name] = merged
        return out

    def mount(self, name: str) -> Optional[dict]:
        return self.mounts().get(name)

    def str_rows(self) -> Dict[str, str]:
        """本地挂载点的 STR 行（空的不给，前端按"有没有 STR"分组）"""
        out = {}
        for name, detail in self.mounts().items():
            line = detail.get('str_data')
            if line:
                out[name] = line
        return out

    def external_rows(self) -> List[dict]:
        """外部 relay 的融合行（只有 pin shard 会上报）"""
        now = time.time()
        with self._lock:
            for entry in self._alive_locked(now):
                if entry['external']:
                    return list(entry['external'])
        return []

    def relays(self) -> Dict[str, dict]:
        now = time.time()
        with self._lock:
            for entry in self._alive_locked(now):
                if entry['relays']:
                    return dict(entry['relays'])
        return {}

    def split(self) -> Dict[str, Dict[str, str]]:
        """按来源分组：本机 / 外部（外部不覆盖同名本机，与单进程一致）"""
        local = self.str_rows()
        external: Dict[str, str] = {}
        for row in self.external_rows():
            name = row.get('mount')
            if not name or name in local or name in external:
                continue
            external[name] = row.get('str_line') or ''
        return {'local': local, 'external': external}

    def statistics(self, name: str) -> Optional[dict]:
        """挂载点统计（字段与 `ConnectionManager.get_mount_statistics` 对齐）"""
        detail = self.mount(name)
        if detail is not None:
            return {
                'mount_name': name,
                'status': detail.get('status') or 'online',
                'source_type': 'local',
                'uptime': detail.get('uptime') or 0,
                'total_bytes': detail.get('total_bytes') or 0,
                'data_rate': detail.get('data_rate') or 0,
                'data_count': detail.get('data_count') or 0,
                'connection_count': detail.get('subscribers') or 0,
                'shard': detail.get('shard'),
            }
        for row in self.external_rows():
            if row.get('mount') == name:
                return {
                    'mount_name': name,
                    'status': 'external',
                    'source_type': 'external',
                    'uptime': 0,
                    'total_bytes': row.get('total_bytes') or 0,
                    'data_rate': row.get('data_rate') or 0,
                    'data_count': row.get('data_count') or 0,
                    'connection_count': 0,
                    'str_generated': True,
                }
        return None

    def connection_count(self, name: str) -> int:
        with self._lock:
            return self._subs_locked(name)

    def signature(self) -> tuple:
        """轻量签名：明细版本 + 在线名字 + 订阅总数。

        Web 的推送循环每 0.5 秒比一次，变了才推；不构造 to_dict()，
        挂载点上千时也不会把这里变成热点。
        """
        now = time.time()
        with self._lock:
            alive = self._alive_locked(now)
            names = set()
            subs = 0
            for entry in alive:
                names.update(entry['detail'].keys())
                subs += sum(entry['subs'].values())
            return (self._version, tuple(sorted(names)), subs)

    def stats(self) -> dict:
        now = time.time()
        with self._lock:
            alive = self._alive_locked(now)
            return {
                'shards_reporting': len(alive),
                'shards_silent': len(self._shards) - len(alive),
                'mounts': len({n for e in alive for n in e['detail']}),
                'version': self._version,
            }


class ShardMountView:
    """`ConnectionManager` 的只读同名子集（分片模式下交给 Web 用）。

    只实现**读**接口，且签名与 `ConnectionManager` 完全一致。任何写操作都
    不存在——路由里如果调了写方法会立刻 `AttributeError`，而不是静默成功
    让人以为生效了（分片下"删了挂载点但源站还在推"比报错难查得多）。
    """

    def __init__(self, table: RemoteMountTable):
        self.table = table

    # ---- 在线挂载点 ----
    def get_online_mounts(self) -> Dict[str, dict]:
        return self.table.mounts()

    def get_mount_info(self, mount_name: str) -> Optional[dict]:
        return self.table.mount(mount_name)

    def get_mount_connection_count(self, mount_name: str) -> int:
        return self.table.connection_count(mount_name)

    def get_mount_statistics(self, mount_name: str) -> Optional[dict]:
        return self.table.statistics(mount_name)

    def is_mount_online(self, mount_name: str) -> bool:
        return mount_name in self.table.mounts()

    def is_mount_available(self, mount_name: str) -> bool:
        from . import cluster_state
        if cluster_state.get_cluster_state().mount_online(mount_name):
            return True
        return any(row.get('mount') == mount_name
                   for row in self.table.external_rows())

    # ---- STR ----
    def get_mount_str_data(self, mount_name: str) -> Optional[str]:
        return self.table.str_rows().get(mount_name)

    def get_all_str_data(self) -> Dict[str, str]:
        merged = dict(self.table.split()['external'])
        merged.update(self.table.split()['local'])
        return merged

    def get_all_str_data_split(self) -> Dict[str, Dict[str, str]]:
        return self.table.split()

    def generate_mount_list(self) -> List[str]:
        """STR 行列表（缺 STR 的挂载点按默认模板补一条，与单进程一致）"""
        from .connection import build_default_str
        out = []
        for name, detail in self.table.mounts().items():
            line = detail.get('str_data')
            if line:
                out.append(line)
            else:
                out.append(build_default_str(name, detail))
        for line in self.table.split()['external'].values():
            if line:
                out.append(line)
        return out

    # ---- 签名 / 汇总 ----
    def get_online_signature(self):
        """`(挂载点名字元组, 用户签名)`。

        用户部分只有总数（分片下 master 没有逐连接的用户名），但足够让
        推送循环发现"有人连上/断开"，把延迟从 3 秒压到 0.5 秒。
        """
        _ver, names, subs = self.table.signature()
        return names, (('_total', subs),)

    def get_external_rows(self) -> List[dict]:
        """外部挂载点的融合行（Web 用来补齐 external_mounts 面板）"""
        return self.table.external_rows()

    def get_relay_status(self) -> Dict[str, dict]:
        return self.table.relays()

    # ---- 写操作的"等价物"：下发到持有数据面的 shard ----
    def remove_mount_connection(self, mount_name: str, reason: str = '') -> None:
        """分片下不是本地删除，而是**广播一条强制下线指令**。

        源站的 socket 在某个 shard 的 reactor 里，master 这边没有连接可断。
        路由里这行代码在两种模式下都成立：单进程真断，分片下发。
        没有这条的话，Web 上删掉/重命名挂载点后，源站会继续往一个注册表里
        已经不存在的名字推流（客户端订阅新名字却是 404）。
        """
        hook = _kick_hook
        if hook is None:
            return
        try:
            hook(mount_name, reason or 'kicked_by_admin')
        except Exception:
            pass

    def prune_stale_connections(self, reason_tag: str = '') -> int:
        """master 没有连接表，没有"幽灵连接"可清（每个 shard 自己会清）。"""
        return 0

    def add_mount_connection(self, *args, **kwargs):
        """分片下不成立：master 的本地表不参与任何判定，写进去只会误导排障。"""
        from .logger import log_warning
        log_warning('分片模式下 master 不接受本地挂载点登记（数据面在 shard 内）')
        return None

    # ---- 明确不支持（分片下没有数据面）----
    def get_online_users(self) -> Dict[str, list]:
        """分片下没有逐连接明细：返回空表，Web 只显示计数。

        别改成"返回一个假条目"——在线用户面板会显示一条没有用户名、
        没有 IP 的幽灵记录，比空白更难判断。
        """
        return {}

    def get_statistics(self) -> dict:
        return {'total_mounts': len(self.table.mounts()),
                'source': 'sharded'}


# ---------------------------------------------------------------- 模块单例
_table: Optional[RemoteMountTable] = None
_view: Optional[ShardMountView] = None
#: `(mount, reason)` → 把"强制下线"下发到各 shard 的回调，由 supervisor 注入。
#: 用回调而不是让本模块直接持有 bus：`cluster_view` 要在被 fork 的子进程里
#: 保持无副作用，握着 socket 的单例一旦继承过去就是麻烦。
_kick_hook = None
_instance_lock = threading.Lock()


def init_mount_table() -> RemoteMountTable:
    """master 启动时调一次（`shards > 1` 才有意义）。"""
    global _table, _view
    with _instance_lock:
        if _table is None:
            _table = RemoteMountTable()
            _view = ShardMountView(_table)
        return _table


def get_mount_table() -> Optional[RemoteMountTable]:
    return _table


def get_mount_view() -> Optional[ShardMountView]:
    """给 Web 用：返回 None 表示"不是分片模式，请用 ConnectionManager"。"""
    return _view


def set_kick_hook(hook) -> None:
    global _kick_hook
    _kick_hook = hook


def kick_mount(mount_name: str, reason: str = 'kicked_by_admin') -> bool:
    """把"强制下线"下发到各 shard（没有注入 hook 时返回 False）。"""
    if _kick_hook is None:
        return False
    try:
        _kick_hook(mount_name, reason)
        return True
    except Exception:
        return False


def reset_mount_table() -> None:
    """fork 出来的子进程必须清掉父进程继承的单例（与 cluster_state 同理）。"""
    global _table, _view, _kick_hook
    with _instance_lock:
        _table = None
        _view = None
        _kick_hook = None
