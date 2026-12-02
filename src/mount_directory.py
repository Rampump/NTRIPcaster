"""分片模式下各 shard 的 STR 行目录（master 推送，shard 只读）。

为什么需要它：`SOURCETABLE` 是**客户端随机落到某个 shard** 才被处理的
（`SO_REUSEPORT` 分流，没有任何亲和性），而 `build_sourcetable_content()`
原来只读本进程 `ConnectionManager.online_mounts`。源站只连在 pin shard 上，
于是其余 shard 回给客户端的是**只有 CAS + NET 两行**的空源表 —— 第三方
NTRIP 软件（RTKLIB / SNIP / 手机 APP）拉到空表就认为这个 Caster 没有挂载点，
比"连不上"更难排查。

口径：
* 本 shard 本地在线挂载点永远优先（它手上的 STR 是最新的，握手时刚生成）；
* master 推来的快照只补本地没有的（外部 relay、以及其它 shard 持有的源站）；
* 单进程模式下 `set_remote()` 从没被调用过，`merge()` 等价于原样返回，
  所以 thread/epoll 单进程路径的行为一个字节都不会变。

本模块刻意不做任何 I/O：master 侧负责生成与分帧，shard 侧只做"收下/合并"。
"""

import threading
from typing import Iterable, List

__all__ = ['set_remote', 'remote_lines', 'clear', 'merge', 'version']

_lock = threading.Lock()
_lines: List[str] = []
_version = 0
#: 分帧缓冲：收到 `parts` 帧才算一轮完整快照。中途不替换旧内容——
#: 只换一半的表比旧表更糟（会出现"某个挂载点凭空消失"）。
_buf: List[List[str]] = []
_buf_parts = 0


def set_remote(lines: Iterable[str]) -> int:
    """整体替换远端快照（master 推来的全量）。返回新版本号。"""
    global _lines, _version
    clean = [ln for ln in (lines or []) if isinstance(ln, str) and ln]
    with _lock:
        _lines = clean
        _version += 1
        return _version


def apply_part(part: int, parts: int, lines: Iterable[str]) -> bool:
    """收一帧分片快照。收齐返回 True（此时才真正替换）。"""
    global _buf, _buf_parts
    try:
        part = int(part)
        parts = int(parts)
    except (TypeError, ValueError):
        return False
    if parts <= 0 or not (0 <= part < parts):
        return False
    chunk = [ln for ln in (lines or []) if isinstance(ln, str) and ln]

    if parts == 1:
        set_remote(chunk)
        return True

    with _lock:
        if _buf_parts != parts or len(_buf) != parts:
            _buf = [None] * parts
            _buf_parts = parts
        _buf[part] = chunk
        if any(b is None for b in _buf):
            return False
        merged = [ln for chunk_lines in _buf for ln in (chunk_lines or [])]
        _buf = []
    set_remote(merged)
    return True


def remote_lines() -> List[str]:
    with _lock:
        return list(_lines)


def version() -> int:
    with _lock:
        return _version


def clear() -> None:
    """fork 出来的子进程要清掉父进程继承的内容（与其它单例同理）。"""
    global _lines, _buf, _buf_parts, _version
    with _lock:
        _lines = []
        _buf = []
        _buf_parts = 0
        _version = 0


def merge(local_lines: Iterable[str]) -> List[str]:
    """本地行 + 远端快照里本地没有的行（同名以本地为准）。

    STR 行格式：`STR;<mount>;...`，第二段就是挂载点名。段数不足的行原样保留
    ——它可能来自外部 relay 的自定义行，丢掉反而会让该挂载点从表里消失。
    """
    local = [ln for ln in (local_lines or []) if ln]
    seen = set()
    for line in local:
        parts = line.split(';')
        if len(parts) > 1 and parts[1].strip():
            seen.add(parts[1].strip())

    with _lock:
        remote = list(_lines)

    out = list(local)
    for line in remote:
        parts = line.split(';')
        name = parts[1].strip() if len(parts) > 1 else ''
        if name and name in seen:
            continue
        if name:
            seen.add(name)
        out.append(line)
    return out
