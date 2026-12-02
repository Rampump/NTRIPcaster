#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""跨进程 RTCM 帧总线（S1）。

## 它解决什么

分片后源站在 shard 0、订阅者在 shard 1..N-1。RTCM 帧必须跨进程送过去。
本模块只做这一件事，并且刻意只搬**源站帧**，不搬客户端连接：

    owner shard：源站 recv → forwarder.upload_data（本地 buffer + 本地扇出）
                             → bus.publish_data（给其余 N-1 个 shard 各一份）
    其余 shard：bus recv  → forwarder.upload_data(origin='bus')（本地 buffer + 本地扇出）

所以跨进程开销 = `帧率 × (N-1)` 次 `sendto`，**与订阅者数量无关**；
1 万订阅者全在远端 shard 时，总线也还是 1 帧/秒。这是选 C3 而不是
"master accept + fd 转交客户端"的根本原因。

## 为什么是 Unix SOCK_DGRAM 而不是共享内存 ring

dgram 由内核保证"消息边界 + 同发送者有序 + 无部分读"，代码量约为
shm ring（seqlock + 回绕 + 通知）的 1/5，在 S1 的量级（≤ 数千帧/秒）完全够。
帧率超过 5,000/s 时再换 per-mount shm ring，`publish_*` 接口不变。

## 帧格式（16 字节头 + payload）

    magic  u32  b'NCB1'
    kind   u8   见 KIND_*
    shard  u8   发送者下标（排障 / 帧序号缺口归因）
    slot   u16  保留（S2 的 mount 表槽位；S1 恒 0xFFFF = 名字在 payload 里）
    seq    u32  每 (shard, mount) 单调递增 —— 用来证明"总线没丢帧"
    length u32  payload 长度

payload 布局（名字一律 utf-8 + `\\0` 结尾，挂载点名不含 `\\0`）：

    DATA       name\\0 + 原始 RTCM 字节（一条 DATA 帧 = 一段源站读到的字节，
               不重新切帧，因此接收侧行为与本地路径完全一致）
    MOUNT_ON   name\\0 + ip
    MOUNT_OFF  name\\0 + reason
    SNAP       name\\nname\\n...（**全量**在线集合，1 Hz 自愈用；空 payload = 空集）
    STATS      JSON（每 shard 每秒一条，发给 master）
    SHUTDOWN   空
    TAP_ON     name\0（master → 各 shard：把这个挂载点的字节流回传一份）
    TAP_OFF    name\0（master → 各 shard：停止回传）
    MOUNT_KICK name\0reason（master → 各 shard：强制断开该挂载点）
    USERS_REQ  req（master → 各 shard：回一份在线连接快照，req 是十进制序号）
    USERS_REP  JSON（shard → master：{req, part, parts, rows[, truncated]}）
    USER_KICK  name\0reason（master → 各 shard：踢掉该账号的全部连接）
    STR        JSON（master → 各 shard：{epoch, part, parts, rows: [[name,line]]}）
    STR_REQ    空（shard → master：请求当前 STR 表，重启后立刻补齐）

## 为什么 STR 表必须走总线

`build_sourcetable_content()` 读的是**本进程**的在线挂载点表。分片下客户端
按 SO_REUSEPORT 随机落 shard，只有持有源站的那个进程知道 STR 行，其余
N-1 个只能回 CAS+NET —— 现象是"客户端能连上、也能拉流，但 SOURCETABLE
里一个 STR 都没有"，而 Web 上挂载点明明在线（那条信息走的是集群视图）。

## 为什么用户明细是"按需全量快照"而不是"连接事件流"

连接表也可以用 `conn_open`/`conn_close` 增量同步，稳态更省，但总线是
`SOCK_DGRAM`：**丢一帧 = 表永久漂移**（这条连接在 master 上永远在线），
而"补一次全量"这套自愈逻辑带来的复杂度不比全量本身低。这里选全量：

* shard 每 `[io] user_sync_interval`（默认 5s）回一次整份快照，master
  **整体替换**该 shard 的桶，丢帧下一轮自动纠正，没有任何补偿代码；
* 12,000 连接 = 约 1.7MB / 5s ≈ 340KB/s，master 侧 JSON 解码约 1~2% 单核；
* 分帧用 `part`/`parts`，**收齐才替换**，不会让 Web 闪一版半张表。

`[io] user_sync_interval = 0` 关掉这条通道（大连接站点想省这点 CPU 时用），
代价是分片下面板只显示账号数。

## 两条纪律

1. **接收侧绝不回发**。否则 N 个 shard 会互相转发成 N² 放大。
2. **发送遇 EAGAIN 就丢这一帧并计数**（`bus_peer_stall`），绝不阻塞 reactor。
   丢一帧 = 丢一个历元，所以这个计数必须能在 `/api` 上看到，不能静默。
"""

import errno
import json
import os
import signal
import socket
import struct
import threading
import time
from typing import Dict, Iterable, List, Optional, Tuple

__all__ = [
    'KIND_DATA', 'KIND_MOUNT_ON', 'KIND_MOUNT_OFF', 'KIND_SNAP',
    'KIND_STATS', 'KIND_SHUTDOWN', 'KIND_TAP_ON', 'KIND_TAP_OFF',
    'KIND_MOUNT_KICK', 'KIND_USERS_REQ', 'KIND_USERS_REP', 'KIND_USER_KICK',
    'KIND_STR', 'KIND_STR_REQ', 'KIND_STR_PULL', 'KIND_STR_DATA', 'KIND_NAMES',
    'USER_ROW_FIELDS', 'USERS_FRAME_BYTES', 'USERS_MAX_ROWS',
    'STR_FRAME_BYTES', 'STR_REFRESH_SECONDS', 'STR_PULL_SECONDS', 'EXT_STR_MAX',
    'Bus', 'encode_frame', 'decode_frame', 'split_name',
    'bus_available', 'bus_namespace',
    'probe_slots', 'reap_orphan_shards',
]

MAGIC = b'NCB1'
_HEADER = struct.Struct('<4sBBHII')
HEADER_SIZE = _HEADER.size          # 16
MAX_DGRAM = 65536
# 名字在 payload 里的占位符（S2 换成 mount 表槽位后才有真实值）
SLOT_INLINE = 0xFFFF

KIND_DATA = 0
KIND_MOUNT_ON = 1
KIND_MOUNT_OFF = 2
KIND_SNAP = 3
KIND_STATS = 4
KIND_SHUTDOWN = 5
#: master -> shard：请把这个挂载点的源站字节流回传一份给我（Web 实时解析用）
KIND_TAP_ON = 6
#: master -> shard：不用回传了
KIND_TAP_OFF = 7
#: master -> shard：强制断开该挂载点的源站与全部订阅（Web 删除/改挂载点配置）
KIND_MOUNT_KICK = 8
#: master -> shard：把当前在线连接明细回一份给 master（Web 用户/连接面板用）
KIND_USERS_REQ = 9
#: shard -> master：上面那条请求的应答（分帧）
KIND_USERS_REP = 10
#: master -> shard：踢掉某个账号的全部连接（Web 改口令/删用户后让旧会话失效）
KIND_USER_KICK = 11
#: master -> shard：全站 STR 行（分帧 JSON，shard 缓存后用于 SOURCETABLE）
KIND_STR = 12
#: shard -> master：我刚起来，请把当前的 STR 表给我一份
KIND_STR_REQ = 13
#: master -> pin：把外部 relay 的**全部** STR 行给我（不受 STATS 的 200 条上限）
KIND_STR_PULL = 14
#: pin -> master：上一条的应答（分帧 JSON）
KIND_STR_DATA = 15

KIND_NAMES = {
    KIND_DATA: 'data',
    KIND_MOUNT_ON: 'mount_on',
    KIND_MOUNT_OFF: 'mount_off',
    KIND_SNAP: 'snap',
    KIND_STATS: 'stats',
    KIND_SHUTDOWN: 'shutdown',
    KIND_TAP_ON: 'tap_on',
    KIND_TAP_OFF: 'tap_off',
    KIND_MOUNT_KICK: 'mount_kick',
    KIND_USERS_REQ: 'users_req',
    KIND_USERS_REP: 'users_rep',
    KIND_USER_KICK: 'user_kick',
    KIND_STR: 'str',
    KIND_STR_REQ: 'str_req',
    KIND_STR_PULL: 'str_pull',
    KIND_STR_DATA: 'str_data',
}

#: master 进程在总线上的逻辑下标（子进程是 0..shards-1）
MASTER_IDX = 0xFF

#: 用户快照里一行的字段顺序（紧凑数组，见 `publish_users_rep`）。
#: 这是收发两侧共用的**协议契约**：改这里就必须同时改 `RemoteUserTable._to_dict`。
USER_ROW_FIELDS = (
    'connection_id', 'username', 'mount_name', 'ip_address',
    'connect_time', 'connect_datetime', 'last_activity', 'bytes_sent', 'closed',
)

#: 单帧用户快照的目标字节上限。必须远小于 `MAX_DGRAM`：`recv()` 读超长
#: dgram 会被**静默截断**，`decode_frame` 判长度不符后整帧丢弃，
#: 现象是"面板随机少一批连接"，比整张表空更难查。
USERS_FRAME_BYTES = 44 * 1024

#: 单个 shard 一次快照最多带多少条连接。12,000 × 4 shard 也用不到这个数；
#: 设上限是为了让"某个进程突然报 200 万条"变成一个可观测的 `truncated`
#: 标记，而不是把 master 的内存吃光。收发两侧共用。
USERS_MAX_ROWS = 50000

#: 单帧 STR 表的目标字节上限（理由同 `USERS_FRAME_BYTES`：超长 dgram 会被
#: `recv()` 静默截断，整帧丢弃后才表现为"SOURCETABLE 少了一批挂载点"）。
STR_FRAME_BYTES = 44 * 1024

#: STR 表在 master 侧的重发周期。只在内容变化时发，这个值只是"万一漏帧"的
#: 兜底刷新；shard 重启时另有 `KIND_STR_REQ` 立即拉取，不必等它。
STR_REFRESH_SECONDS = 30.0

#: master 向 pin 拉"外部 relay 全量 STR"的周期。不进每秒 STATS 是刻意的：
#: 外部挂载点上千条时整表 150KB+，1 Hz 拉一次纯属浪费，而外部 STR 表本身
#: 只在 relay 刷新上游 SOURCETABLE 时变（上游周期通常 6h）。
STR_PULL_SECONDS = 20.0

#: 外部 STR 最多带多少条。上游公共 caster 有上万条 STR，全量塞进 SOURCETABLE
#: 既没用（客户端只查自己那一个）又把每条连接的首包撑到几百 KB。超限时置
#: `truncated` 让日志能看见，绝不静默。
EXT_STR_MAX = 5000


def bus_available() -> bool:
    """Unix 抽象命名空间 dgram 是否可用（Windows 上不可用）。

    分片本来就依赖 `os.fork`，Windows 一律走 `shards=1`，这里只是让
    调用方在错误平台上得到一个明确的 False 而不是一个奇怪的 OSError。
    """
    if os.name == 'nt':
        return False
    return hasattr(socket, 'AF_UNIX') and hasattr(socket, 'SCM_RIGHTS')


def bus_namespace(port: int, db_path: str = '') -> str:
    """总线命名空间：同一台机器上跑多个实例（或压测双开）时必须隔离。

    只用 `port` 不够（压测常在同一个端口上反复重启用不同的临时库），
    所以把库路径的 crc32 也带上。**不能用 `hash()`**：Python 的字符串
    哈希每个进程随机化，父子进程算出来不一样，总线会永久互相找不到。
    """
    import zlib
    tag = zlib.crc32((db_path or '').encode('utf-8', 'replace')) & 0xFFFF
    return f'ntripcaster.{port}.{tag:04x}'


def encode_frame(kind: int, shard: int, payload: bytes,
                 seq: int = 0, slot: int = SLOT_INLINE) -> bytes:
    """组一帧（纯函数，单测直接用它）。"""
    if len(payload) > MAX_DGRAM:
        raise ValueError(f'payload 过大: {len(payload)}')
    return _HEADER.pack(MAGIC, kind & 0xFF, shard & 0xFF, slot & 0xFFFF,
                        seq & 0xFFFFFFFF, len(payload)) + payload


def decode_frame(buf) -> Optional[Tuple[int, int, int, int, int, memoryview]]:
    """拆一帧，返回 `(kind, shard, slot, seq, length, payload)`。

    长度不一致（截断）或 magic 不符返回 None —— 调用方计数后丢弃。
    返回 memoryview 而不是 bytes：DATA 帧在热路径上，多一次拷贝就是
    每帧几百字节 × 帧率 × shard 数的白给开销。
    """
    mv = memoryview(buf)
    if len(mv) < HEADER_SIZE:
        return None
    magic, kind, shard, slot, seq, length = _HEADER.unpack_from(mv, 0)
    if magic != MAGIC:
        return None
    end = HEADER_SIZE + length
    if end > len(mv):
        return None
    return kind, shard, slot, seq, length, mv[HEADER_SIZE:end]


def split_name(payload: memoryview) -> Tuple[bytes, memoryview]:
    """把 `name\\0 + rest` 拆开，返回 `(name, rest)`。

    先只拷前 256 字节找 NUL：热路径上 DATA 帧的 payload 是几百字节到几 KB，
    整段 `tobytes()` 只为找一个分隔符等于每帧白拷一次。挂载点名超过 256
    字节（现实中不会发生）时回退到全扫，保证不会解析错。
    """
    head_len = min(256, len(payload))
    head = bytes(payload[:head_len])
    idx = head.find(b'\x00')
    if idx < 0 and head_len < len(payload):
        idx = bytes(payload).find(b'\x00')
        head = None
    if idx < 0:
        return b'', payload[:0]
    name = head[:idx] if head is not None else bytes(payload[:idx])
    return name, payload[idx + 1:]


def probe_slots(namespace: str, shards: int,
                master_idx: int = MASTER_IDX) -> list:
    """探测总线地址被谁占着：返回**被占用**的逻辑下标列表（空 = 干净）。

    unix 抽象命名空间的地址在持有它的 socket 关闭时自动释放，所以"bind 失败"
    只可能意味着**真的还有进程活着**。master 启动时靠它做两件事：

    * `ns.m` 被占 → 另一个 master 实例在跑，直接拒绝启动（双开会把 2101 用
      `SO_REUSEPORT` 分给两套进程，客户端随机落到视图过期的那一半）；
    * `ns.<idx>` 被占但 `ns.m` 空着 → 上一个 master 被 SIGKILL 留下的孤儿
      shard，必须清掉，否则新 shard 永远 bind 不上（无限重启）。
    """
    busy = []
    for idx in list(range(max(1, int(shards)))) + [master_idx]:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        try:
            s.bind(_sockaddr(namespace, idx, master_idx))
        except OSError:
            busy.append(idx)
        finally:
            try:
                s.close()
            except OSError:
                pass
    return busy


def reap_orphan_shards(namespace: str, grace: float = 3.0) -> list:
    """清掉上一个 master 留下的 shard 孤儿进程（按命令行精确匹配命名空间）。

    为什么敢杀：调用它之前 `ns.m` 已经被本进程 bind 成功，说明**没有活着的
    master**——这些进程不可能是别人的数据面。匹配条件同时要求
    `--shard-worker` 与我们的 `--bus-namespace`，所以不会误杀同机另一个实例。

    master 被 SIGKILL 时 PDEATHSIG 来不及生效（或被禁用）才会有孤儿；没有
    这一步的话，新 shard 绑总线会 EADDRINUSE，而 systemd 的
    `Restart=always` 会把它变成一个永不停止的重启循环。
    """
    token = namespace.encode('utf-8', 'replace')
    me = os.getpid()
    victims = []
    try:
        pids = [int(x) for x in os.listdir('/proc') if x.isdigit()]
    except OSError:
        return victims
    for pid in pids:
        if pid == me:
            continue
        try:
            with open(f'/proc/{pid}/cmdline', 'rb') as f:
                cmd = f.read()
        except OSError:
            continue
        if b'--shard-worker' not in cmd or token not in cmd:
            continue
        victims.append(pid)
    if not victims:
        return victims

    for pid in victims:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    deadline = time.time() + max(0.5, grace)
    while time.time() < deadline:
        alive = [p for p in victims if _pid_alive(p)]
        if not alive:
            return victims
        time.sleep(0.1)
    for pid in victims:
        if _pid_alive(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
    return victims


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return True


def _sockaddr(namespace: str, idx: int, master_idx: int = MASTER_IDX) -> bytes:
    """抽象命名空间地址（`\0` 开头，不落文件系统）。"""
    suffix = 'm' if idx == master_idx else str(idx)
    return ('\0' + namespace + '.' + suffix).encode('utf-8')


class Bus:
    """一个 shard 进程的总线端点（读 + 写两个 socket）。

    读 socket 绑定在抽象地址 `\\0<ns>.<idx>` 上并注册进 reactor 的 selector；
    写 socket 不绑定（内核分配匿名地址），只用来 `sendto` 各个对端。
    两者分开的理由：接收侧要非阻塞轮询，发送侧不需要被 select，
    混用一个 socket 会让 `recv_batch` 收到自己发的帧。
    """

    def __init__(self, idx: int, shards: int, namespace: str,
                 rcvbuf: int = 4 * 1024 * 1024,
                 sndbuf: int = 2 * 1024 * 1024,
                 master_idx: int = MASTER_IDX):
        self.idx = int(idx)
        self.shards = max(2, int(shards))
        self.namespace = namespace
        self.master_idx = master_idx
        self._rcvbuf = int(rcvbuf)
        self._sndbuf = int(sndbuf)

        self._rx: Optional[socket.socket] = None
        self._tx: Optional[socket.socket] = None
        # 发送侧只允许一个线程在跑：`_seq` 的读改写、`_addrs` 的遍历、
        # `sent_frames` 的累加都不是原子的。总线上确实有两个写者——
        # reactor（源站帧）与外部 relay 线程（`upload_data(origin='local')`）。
        # 不加锁的后果不是崩溃，而是 **seq 重号/乱序**：接收侧把它算成
        # `seq_gap`，于是"总线丢了历元"这个最关键的证据变成假报警。
        self._send_lock = threading.Lock()
        self._addrs: Dict[int, bytes] = {}
        self._seq: Dict[str, int] = {}
        self._last_seq: Dict[Tuple[int, str], int] = {}

        # 计数：全部是"必须能在监控上看到"的量，不是调试残留
        self.sent_frames = 0
        self.sent_bytes = 0
        self.recv_frames = 0
        self.recv_bytes = 0
        self.bus_drop = 0          # 接收侧被内核丢掉/截断（队列满）
        self.bus_peer_stall = 0    # 发送侧 EAGAIN（对端卡死）
        self.peer_missing = 0      # 对端还没起来（启动期正常，稳态应为 0）
        self.seq_gap = 0           # 收到的帧序号不连续 = 真的丢了
        self.bad_frames = 0

    # ---------------- 生命周期 ----------------

    def open(self):
        """建 socket 并绑定读地址。**必须在 reactor 线程启动前调用**。"""
        if self._rx is not None:
            return self

        addr = self._addr(self.idx)
        rx = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        try:
            rx.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, self._rcvbuf)
        except OSError:
            pass
        rx.setblocking(False)
        rx.bind(addr)
        self._rx = rx

        tx = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        try:
            tx.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, self._sndbuf)
        except OSError:
            pass
        tx.setblocking(False)
        self._tx = tx

        for i in range(self.shards):
            if i != self.idx:
                self._addrs[i] = self._addr(i)
        self._addrs[self.master_idx] = self._addr(self.master_idx)
        return self

    def _addr(self, idx: int) -> bytes:
        return _sockaddr(self.namespace, idx, self.master_idx)

    @property
    def fd(self) -> int:
        return self._rx.fileno() if self._rx is not None else -1

    def reader(self) -> Optional[socket.socket]:
        """读端 socket 对象本身，供 reactor 注册 selector。

        **不转移所有权**：调用方不得 close 它，生命周期仍归 `Bus`。
        不返回裸 fd 也不让调用方用 `socket.socket(fileno=...)` 包一层——
        那样两个 Python 对象共用一个 fd，任一方 close 都会让另一方拿到
        一个被回收的 fd 号（selector 里留下悬空登记）。
        """
        return self._rx

    def close(self):
        for s in (self._rx, self._tx):
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass
        self._rx = None
        self._tx = None

    # ---------------- 发送 ----------------

    def _send_to(self, target: int, frame: bytes) -> bool:
        sock = self._tx
        if sock is None:
            return False
        addr = self._addrs.get(target)
        if addr is None:
            return False
        try:
            sock.sendto(frame, addr)
            return True
        except (BlockingIOError, InterruptedError):
            self.bus_peer_stall += 1
            return False
        except OSError as exc:
            if exc.errno in (errno.ENOENT, errno.ECONNREFUSED):
                # 对端还没 bind（子进程按序号起，先起的会看到后起的缺失）
                self.peer_missing += 1
                return False
            self.bus_peer_stall += 1
            return False

    def _publish(self, kind: int, payload: bytes, seq: int = 0,
                 broadcast: bool = True, to_master: bool = False,
                 seq_for: Optional[str] = None,
                 sender: Optional[int] = None,
                 target: Optional[int] = None) -> int:
        """发给其余 shard（广播）或只发 master。返回成功份数。

        `to_master` 只给挂载点控制帧用：master 没有数据面，但 Web 的
        "在线挂载点"要靠它维护视图。DATA 帧绝不能发给 master（那是纯拷贝
        浪费，master 收了也只能丢）。
        """
        if self._tx is None:
            return 0
        with self._send_lock:
            # seq 必须在锁内分配：两个线程各自"先取号再发送"时，号会
            # 交错到达对端，接收侧看到 5,7,6 就会记一次假的 seq_gap。
            if seq_for is not None:
                seq = self._next_seq(seq_for)
            # `sender` 只给"master 专用流"用：帧头的 shard 字段同时是接收侧
            # 的序号分桶键。回传给 master 的字节流与广播给 shard 的流共用
            # 一个 seq 计数器的话，master 那边看到的就是跳号 —— 它会把
            # "总线丢了历元"这个最关键的证据统计成假报警。填 MASTER_IDX
            # 让两条流各走各的桶，谁都不污染谁。
            frame = encode_frame(kind, self.idx if sender is None else sender,
                                 payload, seq)
            if target is not None:
                ok = 1 if self._send_to(target, frame) else 0
                if ok:
                    self.sent_frames += ok
                    self.sent_bytes += len(frame) * ok
                return ok
            if broadcast:
                targets = [i for i in range(self.shards) if i != self.idx]
                if to_master and self.idx != self.master_idx \
                        and self.master_idx not in targets:
                    targets.append(self.master_idx)
            else:
                targets = [self.master_idx]
            ok = 0
            for t in targets:
                if self._send_to(t, frame):
                    ok += 1
            if ok:
                self.sent_frames += ok
                self.sent_bytes += len(frame) * ok
            return ok

    def _next_seq(self, mount: str) -> int:
        seq = self._seq.get(mount, 0) + 1
        self._seq[mount] = seq
        return seq

    def publish_data(self, mount: str, data) -> int:
        """发布一段源站数据。热路径：一次 dict 查询 + 一次拼接 + N-1 次 sendto。

        `data` 允许是 memoryview（接收侧从 dgram 里切出来就是它），
        拼接时一次性拷贝成连续字节 —— dgram 必须连续，这一步省不掉。
        """
        name = mount.encode('utf-8', 'replace') if isinstance(mount, str) else mount
        payload = b''.join((name, b'\x00', data))
        return self._publish(KIND_DATA, payload, seq_for=mount)

    def publish_mount_on(self, mount: str, ip: str = '') -> int:
        payload = mount.encode('utf-8', 'replace') + b'\x00' + ip.encode('utf-8', 'replace')
        return self._publish(KIND_MOUNT_ON, payload, to_master=True)

    def publish_mount_off(self, mount: str, reason: str = '') -> int:
        payload = (mount.encode('utf-8', 'replace') + b'\x00'
                   + reason.encode('utf-8', 'replace'))
        return self._publish(KIND_MOUNT_OFF, payload, to_master=True)

    def publish_snap(self, mounts: Iterable[str]) -> int:
        """全量在线集合（1 Hz）。接收侧**整体替换**本地视图，不用增量合并。"""
        payload = b'\n'.join(m.encode('utf-8', 'replace') for m in mounts)
        if len(payload) > MAX_DGRAM - HEADER_SIZE:
            # 挂载点到这个量级说明 mount_slots 该扩档了；截断也比不发好
            payload = payload[:MAX_DGRAM - HEADER_SIZE]
        return self._publish(KIND_SNAP, payload, to_master=True)

    def publish_stats(self, stats: dict) -> int:
        """只发 master（不进 shard 间的广播，否则 N² 条完全相同的统计）。"""
        payload = json.dumps(stats, separators=(',', ':')).encode('utf-8')
        return self._publish(KIND_STATS, payload, broadcast=False)

    def publish_control(self, kind: int, mount: str, extra: str = '',) -> int:
        """master → 所有 shard 的控制帧（TAP_ON / TAP_OFF / MOUNT_KICK）。

        为什么广播而不是只发 pin：S2 的源站接管会把 owner 挪到别的 shard，
        master 不可能知道当前 owner 是谁（它只有 1 Hz 视图）。广播给全部
        shard 的代价是 N-1 次 sendto，而控制帧是"用户点了按钮"级别的频率。
        """
        payload = (mount.encode('utf-8', 'replace') + b'\x00'
                   + extra.encode('utf-8', 'replace'))
        return self._publish(kind, payload, broadcast=True)

    def publish_tap_data(self, mount: str, data) -> int:
        """把一个挂载点的源站字节流回传给 master（只给 master，不广播）。

        seq 走独立桶、帧头 sender 填 MASTER_IDX —— 见 `_publish` 里的说明。
        """
        name = mount.encode('utf-8', 'replace') if isinstance(mount, str) else mount
        payload = b''.join((name, b'\x00', data))
        return self._publish(KIND_DATA, payload,
                             seq_for=('tap', mount),
                             broadcast=False,
                             sender=MASTER_IDX)

    # ---------------- 在线连接快照（S3 控制面） ----------------

    def publish_users_req(self, req: int) -> int:
        """master → 所有 shard：回一份在线连接快照。

        广播给全部 shard 而不是只发 pin：客户端按四元组哈希散在所有 shard 上，
        "谁有连接"与"谁有源站"是两回事。控制帧频率（默认 5s 一次），
        N-1 次 sendto 的代价可以忽略。
        """
        return self._publish(KIND_USERS_REQ, str(int(req)).encode('ascii'),
                             broadcast=True)

    def publish_users_rep(self, req: int, part: int, parts: int, rows,
                          truncated: bool = False) -> int:
        """shard → master：在线连接快照的一个分片。

        `rows` 是**紧凑数组**而不是字典（每行省掉 9 个键名，12,000 行少
        约 1MB）：`[cid, user, mount, ip, connect_time, connect_datetime,
        last_activity, bytes_sent, closed]`。字段含义由
        `cluster_view.RemoteUserTable` 负责还原，总线只管搬。

        只发 master（`broadcast=False`）：别的 shard 不关心别人有几个连接。
        """
        doc = {'req': int(req), 'part': int(part), 'parts': int(parts),
               'rows': rows}
        if truncated:
            doc['truncated'] = 1
        payload = json.dumps(doc, separators=(',', ':')).encode('utf-8')
        return self._publish(KIND_USERS_REP, payload, broadcast=False)

    # ---------------- STR 表（SOURCETABLE） ----------------

    def publish_str_req(self) -> int:
        """shard → master：我刚起来，把当前 STR 表给我一份。

        只发 master。没有这条的话，exec 重启的 shard 要么等 30s 兜底刷新，
        要么一直用它启动前的旧缓存 —— 期间连到它上面的客户端拿到的
        SOURCETABLE 是过期/空表，典型现象就是"重连一次挂载点就查不到了"。
        """
        return self._publish(KIND_STR_REQ, b'', broadcast=False)

    def publish_str_table(self, epoch: int, rows) -> int:
        """master → 所有 shard：全站 STR 行，按字节自动分帧。

        `rows` 是 `[[name, str_line], ...]`。分帧是必须的：外部挂载点上千条时
        整表 150KB+，超过 `MAX_DGRAM` 会被接收端**静默截断**（`recv()` 不报错，
        `decode_frame` 判长度不符后整帧丢弃），现象是"SOURCETABLE 随机少一批
        挂载点"，比整表空更难查。

        返回实际发出的帧数（0 表示没有行可发，但仍会广播一帧空表：
        shard 侧必须能把缓存清空，否则源站全下线后 SOURCETABLE 还留着旧行）。
        """
        rows = [(str(n), str(l)) for n, l in (rows or []) if n and l]
        if not rows:
            doc = {'epoch': int(epoch), 'part': 0, 'parts': 1, 'rows': []}
            payload = json.dumps(doc, separators=(',', ':')).encode('utf-8')
            return self._publish(KIND_STR, payload, broadcast=True)
        chunks: List[List[List[str]]] = [[]]
        size = 0
        for row in rows:
            # +3 是 JSON 的逗号/括号估计，宁可多算一点
            weight = len(row[0].encode('utf-8')) + len(row[1].encode('utf-8')) + 8
            if chunks[-1] and size + weight > STR_FRAME_BYTES:
                chunks.append([])
                size = 0
            chunks[-1].append(row)
            size += weight

        parts = len(chunks)
        sent = 0
        for i, chunk in enumerate(chunks):
            doc = {'epoch': int(epoch), 'part': i, 'parts': parts,
                   'rows': chunk}
            payload = json.dumps(doc, separators=(',', ':')).encode('utf-8')
            if len(payload) > MAX_DGRAM - HEADER_SIZE:
                # 单行本身就超限（异常长的 STR 行）：截断这一帧反而会把行
                # 切成半条，宁可丢掉整行并留日志——半个 STR 行会让客户端
                # 解析出错误的挂载点字段。
                continue
            sent += self._publish(KIND_STR, payload, broadcast=True)
        return sent

    def publish_str_pull(self, target: int) -> int:
        """master → pin shard：把外部 relay 的**全量** STR 行给我。

        为什么不走每秒的 STATS：`_EXTERNAL_ROW_LIMIT`（200）是给 Web 面板看的
        采样上限，而 SOURCETABLE 必须**全量**——否则分片下外部挂载点只出现在
        前 200 个之后的部分全丢，表现为"单进程能查到、分片查不到"。
        定向发给 pin（`target`）而不是广播：只有它跑 relay。
        """
        return self._publish(KIND_STR_PULL, b'', target=int(target))

    def publish_ext_str(self, epoch: int, part: int, parts: int, rows,
                        truncated: bool = False) -> int:
        """pin → master：外部 STR 表的一个分片（`rows` 是 `[[name, line]]`）。"""
        doc = {'epoch': int(epoch), 'part': int(part), 'parts': int(parts),
               'rows': rows}
        if truncated:
            doc['truncated'] = 1
        payload = json.dumps(doc, separators=(',', ':')).encode('utf-8')
        if len(payload) > MAX_DGRAM - HEADER_SIZE:
            return 0
        return self._publish(KIND_STR_DATA, payload, broadcast=False)

    def publish_shutdown(self) -> int:
        # master 也要收到：它自己不看总线的停机帧，但多一条无害，
        # 而漏发给 shard 的代价是子进程不退出。
        return self._publish(KIND_SHUTDOWN, b'', to_master=True)

    # ---------------- 接收 ----------------

    def recv_batch(self, max_frames: int = 64
                   ) -> List[Tuple[int, int, int, memoryview, Optional[str]]]:
        """把 socket 抽干，返回 `[(kind, shard, seq, payload, mount), ...]`。

        * DATA 帧：`payload` 是**名字之后**的原始源站字节，`mount` 是解析出的
          挂载点名（已 decode）。名字在这里一次性拆掉，是因为拆它需要扫一遍
          找 `\\0`，而上面已经在算 seq；让调用方再拆一遍等于每帧白扫一次。
        * 控制帧：`payload` 是完整 payload，`mount` 为 None。

        一次最多 `max_frames` 帧，避免单轮把 reactor 卡在一个已经很忙的总线上
        （剩下的留在内核队列里，下一轮 EPOLLIN 继续）。队列满导致的丢弃由
        内核 `RcvbufErrors` 体现，这里的 `bus_drop` 统计的是"读到坏帧"。
        """
        sock = self._rx
        if sock is None:
            return []
        out = []
        for _ in range(max_frames):
            try:
                buf = sock.recv(MAX_DGRAM)
            except (BlockingIOError, InterruptedError):
                break
            except OSError as exc:
                self.bus_drop += 1
                if exc.errno not in (errno.EAGAIN, errno.EWOULDBLOCK):
                    break
                break
            self.recv_bytes += len(buf)
            decoded = decode_frame(buf)
            if decoded is None:
                self.bad_frames += 1
                continue
            kind, shard, _slot, seq, _length, payload = decoded
            self.recv_frames += 1
            if kind == KIND_DATA:
                name, rest = split_name(payload)
                if not name:
                    self.bad_frames += 1
                    continue
                mount = name.decode('utf-8', 'replace')
                key = (shard, mount)
                last = self._last_seq.get(key)
                if last is not None and seq != last + 1:
                    # 序号不连续 = 中间那一帧真的没了（丢历元）
                    self.seq_gap += seq - last - 1 if seq > last else 1
                self._last_seq[key] = seq
                out.append((kind, shard, seq, rest, mount))
            else:
                out.append((kind, shard, seq, payload, None))
        return out

    # ---------------- 诊断 ----------------

    def stats(self) -> dict:
        return {
            'idx': self.idx,
            'shards': self.shards,
            'sent_frames': self.sent_frames,
            'sent_bytes': self.sent_bytes,
            'recv_frames': self.recv_frames,
            'recv_bytes': self.recv_bytes,
            'bus_drop': self.bus_drop,
            'bus_peer_stall': self.bus_peer_stall,
            'peer_missing': self.peer_missing,
            'seq_gap': self.seq_gap,
            'bad_frames': self.bad_frames,
        }


def now_ms() -> int:
    return int(time.time() * 1000)
