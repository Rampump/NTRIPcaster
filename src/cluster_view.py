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
* **不做权威判定**。`mount_online()` 仍归 `cluster_state`——它靠 1 Hz SNAP
  自愈，比这里的明细更及时；本模块只负责"展示得出来"。

## 在线连接表（S3 控制面）

`RemoteUserTable` 是另一条通道：shard 按 `[io] user_sync_interval`（默认 5s）
把**整份**在线连接快照回给 master，master 按 shard 分桶、收齐分帧才替换。

刻意不用 `conn_open`/`conn_close` 增量事件：总线是 `SOCK_DGRAM`，丢一帧
就是"这条连接在 master 上永远在线"（表永久漂移），而补偿逻辑的复杂度
并不比全量低。全量快照丢一帧只是这一轮不更新，5 秒后自动纠正。

连接数在 12,000 量级时这份通道约 340KB/s、master 侧约 1~2% 单核；
`user_sync_interval = 0` 可以彻底关掉（面板退化为只显示账号数）。
"""

import threading
import time
from typing import Any, Dict, List, Optional

from . import ntrip_bus

__all__ = [
    'RemoteMountTable', 'RemoteUserTable', 'ShardMountView',
    'get_mount_table', 'get_user_table', 'init_mount_table',
    'reset_mount_table', 'get_mount_view',
    'set_kick_hook', 'kick_mount', 'set_user_kick_hook', 'kick_user',
]

#: 某个 shard 超过这么久没上报，就不再采信它的明细。
#: 上报周期是 1s，给 6 倍余量：GC 抖动、CPU 抢占都不至于让整张表闪空。
STALE_AFTER = 6.0

#: 用户快照的过期阈值。比挂载点明细宽松：它的周期是 `user_sync_interval`
#: （默认 5s），用 6s 会把每次正常的间隔都判成过期，表会周期性闪空。
USER_STALE_AFTER = 20.0

#: 单个 shard 最多接收多少条连接快照。与 shard 侧共用同一个常量，
#: 避免"shard 认为没截断、master 却截了"这种只在极端量级下才暴露的错位。
USERS_MAX_ROWS = ntrip_bus.USERS_MAX_ROWS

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

    def str_map(self) -> Dict[str, str]:
        """全站 STR 行 `{mount: line}`，本地优先（发给各 shard 做 SOURCETABLE）。

        与 `split()` 的区别只是**合并成一个扁平表**：shard 侧不关心一行来自
        本机还是外部 relay，它要的是"这个名字对应这一行"。
        """
        parts = self.split()
        out = {n: l for n, l in parts['external'].items() if l}
        out.update({n: l for n, l in parts['local'].items() if l})
        return out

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


class RemoteUserTable:
    """master 侧：各 shard 报上来的在线连接快照（线程安全）。

    结构上与 `RemoteMountTable` 同构（按 shard 分桶、过期淘汰、分帧收齐），
    差别在**读侧的形状**：Web 要的是 `ConnectionManager.get_online_users()`
    那种 `{username: [conn_dict, ...]}`，而这里传过来的是紧凑数组（见
    `ntrip_bus.USER_ROW_FIELDS`）。

    索引在**写侧**建（每次快照替换时重建一次），不在读侧现算：
    `/api/users` 会对每个账号分别问一次连接数，读侧再 `O(总连接数 × 账号数)`
    就成了 1000 × 12000 的扫描；建索引则是每个快照周期 O(n) 一次。
    """

    def __init__(self):
        self._lock = threading.Lock()
        # idx -> {'ts': float, 'rows': list, 'index': {user: [dict]},
        #         '_buf': list|None, 'truncated': bool, 'total': int}
        self._shards: Dict[int, Dict[str, Any]] = {}
        self._version = 0

    # ------------------------------------------------------------------ 写
    def apply_reply(self, idx: int, doc: dict) -> bool:
        """收下某个 shard 的一帧快照。返回是否真的替换了该 shard 的整桶。

        分帧时**收齐才替换**：中途替换会让 Web 的账号连接数在几帧之内
        来回跳（比如 3000 → 1200 → 3000），看起来像客户端在批量掉线。
        """
        if not isinstance(idx, int) or not isinstance(doc, dict):
            return False
        rows = doc.get('rows')
        if not isinstance(rows, list):
            return False
        try:
            part = int(doc.get('part') or 0)
            parts = max(1, int(doc.get('parts') or 1))
        except (TypeError, ValueError):
            return False

        now = time.time()
        truncated = bool(doc.get('truncated'))
        try:
            req = int(doc.get('req') or 0)
        except (TypeError, ValueError):
            req = 0
        with self._lock:
            entry = self._shards.get(idx)
            if entry is None:
                entry = {'ts': now, 'rows': [], 'index': {}, 'total': 0,
                         '_buf': None, '_buf_req': 0, 'req': 0,
                         'truncated': False}
                self._shards[idx] = entry
            entry['ts'] = now
            # 迟到的上一轮应答必须丢：req=4 的尾帧与 req=5 的首帧交错到达时，
            # 没有这道校验就会把两轮的行拼成一张表（面板显示错乱的挂载点/IP，
            # 而条数还"看起来正常"，极难排查）。
            # 判定基准取"已收齐的 req"和"正在收的 req"的较大者：只比前者的话，
            # 新轮的首帧已经把 buf 换成 req=10 了，旧轮的尾帧还能把 buf 重置掉，
            # 结果两轮都不收齐（表停在上上轮，看起来像"面板不更新"）。
            latest = max(int(entry.get('req') or 0),
                         int(entry.get('_buf_req') or 0))
            if req and req < latest:
                return False

            if parts > 1:
                buf = entry.get('_buf')
                if part == 0 or buf is None or len(buf) != parts \
                        or int(entry.get('_buf_req') or 0) != req:
                    buf = [None] * parts
                    entry['_buf'] = buf
                    entry['_buf_req'] = req
                if part < len(buf):
                    buf[part] = rows
                if not all(chunk is not None for chunk in buf):
                    return False
                merged: List[Any] = []
                for chunk in buf:
                    merged.extend(chunk)
                entry['_buf'] = None
                entry['req'] = max(req, int(entry.get('req') or 0))
                return self._replace_locked(idx, entry, merged, truncated)

            entry['_buf'] = None
            entry['req'] = max(req, int(entry.get('req') or 0))
            return self._replace_locked(idx, entry, rows, truncated)

    def _replace_locked(self, idx: int, entry: dict, rows: List[Any],
                        truncated: bool = False) -> bool:
        """整体替换一个 shard 的桶并重建用户名索引（必须已持锁）。

        `truncated` 每轮直接覆盖而不是 `or` 累积：它是"这一份快照被截断过"
        的标记，shard 重启或恢复正常量级之后必须能清掉，否则自检字段永远
        显示 true。
        """
        index: Dict[str, list] = {}
        clean: List[Any] = []
        for row in rows[:USERS_MAX_ROWS]:
            conn = self._row_to_dict(row)
            if conn is None:
                continue
            clean.append(row)
            index.setdefault(conn['username'], []).append(conn)
        for conns in index.values():
            # 与 `ConnectionManager.list_user_connections` 一致：老的在前
            conns.sort(key=lambda c: c.get('connect_time') or 0)
        entry['rows'] = clean
        entry['index'] = index
        entry['total'] = len(clean)
        entry['truncated'] = bool(truncated)
        self._version += 1
        return True

    def drop_shard(self, idx: int) -> None:
        with self._lock:
            if self._shards.pop(idx, None) is not None:
                self._version += 1

    @staticmethod
    def _row_to_dict(row) -> Optional[dict]:
        """紧凑数组 → `ConnectionManager` 同形状的记录（不含 socket）。"""
        fields = ntrip_bus.USER_ROW_FIELDS
        if not isinstance(row, (list, tuple)) or len(row) != len(fields):
            # 长度不符说明收发两侧的协议版本不一致（或帧被截断）。
            # 宁可丢掉这一行，也不要按位置猜字段 —— 猜错就是把 IP 显示成挂载点名。
            return None
        try:
            (cid, user, mount, ip, ctime,
             cdt, last, sent, closed) = row
        except (TypeError, ValueError):
            return None
        if not user:
            return None
        return {
            'connection_id': cid or '',
            'username': str(user),
            'mount_name': mount or '',
            'ip_address': ip or '',
            # 这两项不进总线（每行省 30% 体积），但形状要与单进程一致：
            # 少了键，前端 `c.user_agent` 取到 undefined 会渲染成 "undefined"。
            'user_agent': '',
            'protocol_version': '',
            'connect_time': ctime or 0,
            'connect_datetime': cdt or '',
            'last_activity': last or 0,
            'bytes_sent': sent or 0,
            'closed': bool(closed),
        }

    # ------------------------------------------------------------------ 读
    def _alive_locked(self, now: Optional[float] = None) -> List[Dict[str, Any]]:
        now = time.time() if now is None else now
        return [e for e in self._shards.values()
                if now - e['ts'] <= USER_STALE_AFTER]

    def users(self) -> Dict[str, list]:
        """`{username: [conn, ...]}`，形状与 `ConnectionManager.get_online_users()` 一致。"""
        out: Dict[str, list] = {}
        with self._lock:
            for entry in self._alive_locked():
                for name, conns in entry['index'].items():
                    out.setdefault(name, []).extend(conns)
        for conns in out.values():
            conns.sort(key=lambda c: c.get('connect_time') or 0)
        return out

    def connections(self, username: str) -> list:
        """单个账号的连接明细；无索引命中时返回空列表（不是 None）。"""
        out: list = []
        with self._lock:
            for entry in self._alive_locked():
                out.extend(entry['index'].get(username) or ())
        out.sort(key=lambda c: c.get('connect_time') or 0)
        return out

    def count(self) -> int:
        with self._lock:
            return sum(int(e['total']) for e in self._alive_locked())

    def signature(self) -> tuple:
        """`(username, 连接数)` 元组。Web 的 0.5s 推送循环拿它判"有没有变"。"""
        users = self.users()
        return tuple(sorted((name, len(conns)) for name, conns in users.items()))

    def stats(self) -> dict:
        now = time.time()
        with self._lock:
            alive = self._alive_locked(now)
            return {
                'shards_reporting': len(alive),
                'shards_silent': len(self._shards) - len(alive),
                'users': len({n for e in alive for n in e['index']}),
                'connections': sum(int(e['total']) for e in alive),
                'truncated': any(e['truncated'] for e in alive),
                'version': self._version,
            }


class ShardMountView:
    """`ConnectionManager` 的只读同名子集（分片模式下交给 Web 用）。

    只实现**读**接口，且签名与 `ConnectionManager` 完全一致。任何写操作都
    不存在——路由里如果调了写方法会立刻 `AttributeError`，而不是静默成功
    让人以为生效了（分片下"删了挂载点但源站还在推"比报错难查得多）。
    """

    def __init__(self, table: RemoteMountTable,
                 users: Optional['RemoteUserTable'] = None):
        self.table = table
        #: `[io] user_sync_interval = 0` 时 supervisor 不会建这张表，
        #: 这里就退化为空表（面板显示账号数为 0，而不是抛异常）。
        self.users_table = users if users is not None else RemoteUserTable()

    # ---- 在线连接（S3 控制面）----
    def get_online_users(self) -> Dict[str, list]:
        """`{username: [conn, ...]}`，与 `ConnectionManager` 同名同形状。"""
        return self.users_table.users()

    def list_user_connections(self, username: str) -> list:
        """单账号的连接明细，**补上和 `ConnectionManager` 一样的派生字段**。

        `short_id` / `idle_seconds` 不是存储字段而是展示字段（排查幽灵连接
        时就是靠这两个看"哪条挂了多久"），远端表里只有原始数据，所以在这里
        补。少这两个字段前端不会报错，只会显示 undefined —— 那比不显示更糟。
        """
        now = time.time()
        out = []
        for conn in self.users_table.connections(username):
            item = dict(conn)
            item['short_id'] = (item.get('connection_id') or '')[-6:]
            item['idle_seconds'] = round(
                now - (item.get('last_activity') or now), 1)
            out.append(item)
        return out

    def get_user_connection_count(self, username: str, prune: bool = False) -> int:
        # `prune` 在分片下没有意义：master 没有 socket，清不了任何东西；
        # 每个 shard 自己会在 reconcile 里清。保留参数只为签名一致。
        return len(self.users_table.connections(username))

    def get_user_connect_time(self, username: str) -> Optional[str]:
        conns = self.users_table.connections(username)
        if not conns:
            return None
        latest = max(conns, key=lambda c: c.get('connect_time') or 0)
        return latest.get('connect_datetime') or None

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

        用户部分现在是**真实**的 `(账号, 连接数)` 元组（S3 之后 master 有了
        跨进程连接表）。它只随 `[io] user_sync_interval` 更新，所以上线/断开
        到推送出去最多一个同步周期 —— 与单进程的 3 秒推送延迟同一量级。
        """
        _ver, names, _subs = self.table.signature()
        return names, self.users_table.signature()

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

    def force_disconnect_user(self, username: str,
                              reason: str = 'user_kicked') -> int:
        """踢掉某账号的全部连接（分片下广播给各 shard）。

        对应单进程的 `forwarder.force_disconnect_user`。Web 在改口令/删用户
        时调它，语义是"让旧会话立刻失效"——不能只是改库，否则改了密码的
        设备照样用旧会话继续收数据，用户会以为改密码没生效。

        返回值固定 0（或 hook 的返回值）：master 只负责广播，真正踢掉几条
        要等下一份用户快照才知道。
        """
        hook = _user_kick_hook
        if hook is None:
            return 0
        try:
            return int(hook(username, reason) or 0)
        except Exception:
            return 0

    def get_statistics(self) -> dict:
        """与 `ConnectionManager.get_statistics()` 同形状的汇总。

        必须给全字段：`main.get_system_stats()` 把这里的结果当 `conn_stats`
        用，而首页「在线 RTK 基准站」列表读的是 `stats['mounts']`。
        只返回 `total_mounts` 时会出现**卡片显示 1 个在线挂载点、列表却是空**
        —— 计数来自另一个字段，所以看起来像"数字对、内容丢了"。
        """
        details = self.table.mounts()
        users = self.users_table.users()

        # 每个挂载点几条连接（与单进程一样逐连接计数，不是账号数）
        per_mount: Dict[str, int] = {}
        for conns in users.values():
            for conn in conns:
                name = conn.get('mount_name')
                if name:
                    per_mount[name] = per_mount.get(name, 0) + 1

        mounts: List[dict] = []
        for name, detail in details.items():
            mounts.append({
                'mount_name': name,
                'ip_address': detail.get('ip_address') or '',
                'uptime': detail.get('uptime') or 0,
                'data_count': detail.get('data_count') or 0,
                'total_bytes': detail.get('total_bytes') or 0,
                'total_messages': detail.get('total_messages') or 0,
                'data_rate': detail.get('data_rate') or 0,
                'user_count': per_mount.get(name, 0),
                'status': detail.get('status') or 'online',
                'source_type': 'local',
                'str_generated': bool(detail.get('final_str_generated')),
                'shard': detail.get('shard'),
            })

        external = 0
        for row in self.table.external_rows():
            name = row.get('mount')
            if not name or name in details:
                continue
            external += 1
            mounts.append({
                'mount_name': name,
                'ip_address': 'external:%s' % (row.get('source_name') or ''),
                'uptime': 0,
                'data_count': row.get('data_count') or 0,
                'total_bytes': row.get('total_bytes') or 0,
                'total_messages': 0,
                'data_rate': row.get('data_rate') or 0,
                'user_count': per_mount.get(name, 0),
                'status': 'external',
                'source_type': 'external',
                'source_name': row.get('source_name'),
                'str_generated': True,
            })

        total_users = len(users)
        total_connections = sum(len(c) for c in users.values())
        return {
            'total_mounts': len(details) + external,
            'local_online_mounts': len(details),
            'external_relay_mounts': external,
            'external_available_mounts': 0,
            'total_users': total_users,
            'total_connections': total_connections,
            'mounts': mounts,
            'users': [{'username': u, 'mount_name': c.get('mount_name'),
                       'ip_address': c.get('ip_address'),
                       'connect_time': c.get('connect_time'),
                       'bytes_sent': c.get('bytes_sent') or 0}
                      for u, conns in users.items() for c in conns],
            'source': 'sharded',
            'users_table': self.users_table.stats(),
        }


# ---------------------------------------------------------------- 模块单例
_table: Optional[RemoteMountTable] = None
_user_table: Optional[RemoteUserTable] = None
_view: Optional[ShardMountView] = None
#: `(mount, reason)` → 把"强制下线"下发到各 shard 的回调，由 supervisor 注入。
#: 用回调而不是让本模块直接持有 bus：`cluster_view` 要在被 fork 的子进程里
#: 保持无副作用，握着 socket 的单例一旦继承过去就是麻烦。
_kick_hook = None
#: `username` → 把"踢掉这个账号"下发到各 shard 的回调，同上。
_user_kick_hook = None
_instance_lock = threading.Lock()


def init_mount_table() -> RemoteMountTable:
    """master 启动时调一次（`shards > 1` 才有意义）。"""
    global _table, _user_table, _view
    with _instance_lock:
        if _table is None:
            _table = RemoteMountTable()
            _user_table = RemoteUserTable()
            _view = ShardMountView(_table, _user_table)
        return _table


def get_mount_table() -> Optional[RemoteMountTable]:
    return _table


def get_user_table() -> Optional[RemoteUserTable]:
    """master 侧在线连接表；`shards == 1` 或 `user_sync_interval = 0` 时是 None。"""
    return _user_table


def get_mount_view() -> Optional[ShardMountView]:
    """给 Web 用：返回 None 表示"不是分片模式，请用 ConnectionManager"。"""
    return _view


def set_kick_hook(hook) -> None:
    global _kick_hook
    _kick_hook = hook


def set_user_kick_hook(hook) -> None:
    global _user_kick_hook
    _user_kick_hook = hook


def kick_user(username: str, reason: str = 'user_kicked') -> bool:
    """把"踢掉该账号"下发到各 shard（没有注入 hook 时返回 False）。"""
    if _user_kick_hook is None:
        return False
    try:
        _user_kick_hook(username, reason)
        return True
    except Exception:
        return False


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
    global _table, _user_table, _view, _kick_hook, _user_kick_hook
    with _instance_lock:
        _table = None
        _user_table = None
        _view = None
        _kick_hook = None
        _user_kick_hook = None
