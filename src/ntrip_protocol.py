"""NTRIP 协议解析纯函数层。

## 为什么存在这个模块

改造前，握手解析逻辑全部内联在 `NTRIPHandler` 的方法里，而这些方法又
通过 `self.client_address` / `self.ntrip_version` / `logger` 与 socket、
日志、实例状态缠在一起。结果是：想给 epoll 单 reactor 复用同一套解析，
只能把 `NTRIPHandler` 整个塞进 reactor——那就等于把"每连接一个对象 +
大量 socket 方法"带进去，改造白做。

所以这里把**与 IO 无关**的判定全部抽出来，成为纯函数：

* 不接收 socket、不发送字节；
* 不写日志（需要告警时返回 `debug_note`，由调用方决定是否记录）；
* 不读取也不修改任何实例状态（协议版本、密码、源站 host/port 都放进返回值）；
* 不改全局配置。

`thread` 模式与 `epoll` 模式必须调用**同一份**这些函数——这是"双模式字节级
一致"（设计 §11 G1）的结构性保证，而不是靠两套实现互相追赶。

## 返回约定

`parse_handshake()` 是读侧唯一入口，返回 `HandshakeResult`。字段语义：

* `complete` —— 是否已收到完整请求头（`\\r\\n\\r\\n`）。reactor 读侧靠它判断
  能不能进入下一步；thread 模式一次性读完后恒为 True。
* `ok` —— 协议是否合法。False 时用 `error_code/error_message` 直接回错误。
* `debug_note` —— 原本散落在解析里的"检测到 NTRIP 2.0"这类日志文案，
  统一由调用方按级别输出，解析层保持无副作用。
"""

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple, Union
from urllib.parse import urlparse

# 请求头上限：超过即判定为恶意/异常，和改造前 `ntrip.py` 里的 16384 一致。
MAX_HEADER_BYTES = 16384

# 各协议分支下允许的方法集合。
_SUPPORTED_METHODS = ('GET', 'POST', 'SOURCE', 'ADMIN', 'OPTIONS')
_RTSP_METHODS = ('DESCRIBE', 'SETUP', 'PLAY', 'PAUSE', 'TEARDOWN', 'RECORD')

# 判定"老客户端"的关键字（用于协议降级与 2.0 推断）。
_NTRIP_UA_KEYWORDS = ('ntrip', 'rtk', 'gnss', 'gps')
_OLD_CLIENT_KEYWORDS = ('ntrip', 'rtk', 'gnss', 'leica', 'trimble')
_DOWNGRADE_UA_KEYWORDS = ('ntrip', 'rtk', 'gnss')

HEADER_TERMINATOR = b'\r\n\r\n'


# ==================== 结果类型 ====================

@dataclass
class RequestLineResult:
    """请求行解析结果（对应旧 `_parse_request_line` 的三元组 + 附带信息）。"""
    method: str
    path: str
    protocol: str
    # NTRIP 0.8/1.0 把密码放在请求行里（`SOURCE <password> <mount>`），
    # 抽出来后由认证层使用，绝不再从原始请求行二次截取。
    password: Optional[str] = None
    # SOURCE URL 格式（`http://host:port/mount`）里解析出的源站地址。
    host: Optional[str] = None
    port: Optional[int] = None

    def as_tuple(self) -> Tuple[str, str, str]:
        return self.method, self.path, self.protocol


@dataclass
class VersionResult:
    """协议版本判定结果。"""
    ntrip_version: str          # "0.8" | "1.0" | "2.0"
    protocol_type: str          # ntrip0_8 | ntrip1_0 | ntrip1_0_http | ntrip2_0 | http | rtsp
    debug_note: str = ''        # 供调用方按 debug 级别输出的说明


@dataclass
class HandshakeResult:
    """握手解析总结果 —— reactor 读侧唯一入口的返回值。"""
    complete: bool = False              # 是否已收到 \r\n\r\n
    ok: bool = False                    # 协议是否合法
    method: str = ''
    path: str = ''
    protocol: str = ''
    headers: Dict[str, str] = field(default_factory=dict)
    request_line: str = ''
    mount: str = ''                     # 去掉前导 / 的挂载点名
    user_agent: str = ''
    ntrip_version: str = '1.0'
    protocol_type: str = 'ntrip1_0'
    password: Optional[str] = None      # NTRIP 0.8/1.0 请求行里的密码
    host: Optional[str] = None          # SOURCE URL 里的源站 host
    port: Optional[int] = None          # SOURCE URL 里的源站 port
    error_code: int = 0
    error_message: str = ''
    debug_note: str = ''
    # 剩余字节：请求头之后可能已经跟着数据（源站推流常把首帧和头一起发），
    # reactor 必须把这段交给后续数据通道，不能丢。
    trailing: bytes = b''


# ==================== 基础切分 ====================

def find_header_end(buf: bytes) -> int:
    """返回 `\\r\\n\\r\\n` 结束位置（含结束符的下标后一位），未找到返回 -1。

    reactor 增量读用它判断握手是否完整；等价于旧代码里的
    `while b'\\r\\n\\r\\n' not in raw_request_bytes` 判断。
    """
    if not buf:
        return -1
    idx = buf.find(HEADER_TERMINATOR)
    return -1 if idx < 0 else idx + len(HEADER_TERMINATOR)


def split_header_block(raw: Union[bytes, str]) -> Tuple[List[str], bytes]:
    """把请求头块切成行列表，并返回头之后的剩余字节。

    兼容只发 `\\n` 的客户端：先按 `\\r\\n` 切，若只有一行且含 `\\n`，
    再按 `\\n` 切——这样不会把整个头当成一行导致解析失败。
    """
    if isinstance(raw, bytes):
        head, sep, trailing = raw.partition(HEADER_TERMINATOR)
        text = head.decode('utf-8', errors='ignore')
        trailing_bytes = trailing if sep else b''
    else:
        text = raw
        trailing_bytes = b''

    text = text.strip()
    if not text:
        return [], trailing_bytes

    lines = text.split('\r\n')
    if len(lines) == 1 and '\n' in lines[0]:
        lines = text.split('\n')
    return lines, trailing_bytes


# ==================== 请求头 ====================

def parse_headers(header_lines: Sequence[str]) -> Dict[str, str]:
    """解析请求头为小写 key 的字典。

    与旧实现一致：只认第一个冒号，key 去空白转小写，value 去首尾空白。
    重复 header 后者覆盖前者（NTRIP 场景不存在需要保留多值的头）。
    """
    headers: Dict[str, str] = {}
    for line in header_lines:
        if not line:
            continue
        if ':' in line:
            key, value = line.split(':', 1)
            headers[key.strip().lower()] = value.strip()
    return headers


# ==================== 请求行 ====================

def _parse_source_url(url: str, password: Optional[str] = None) -> RequestLineResult:
    """解析 SOURCE 里的 URL 形式：`http://user:pass@host:port/mount`。

    旧实现把结果写进 `self.ntrip1_password / self.parsed_host /
    self.parsed_port`，这里改为全部放进返回值。
    """
    if url.startswith(('http://', 'https://')):
        parsed = urlparse(url)
        mountpoint = parsed.path
        if not mountpoint or mountpoint == '/':
            raise ValueError(f"Invalid mountpoint in URL: {url}")
        if not mountpoint.startswith('/'):
            mountpoint = '/' + mountpoint

        pwd = parsed.password if (parsed.username and parsed.password) else password
        return RequestLineResult(
            method='SOURCE',
            path=mountpoint,
            protocol='NTRIP/0.8',
            password=pwd,
            host=parsed.hostname or None,
            port=parsed.port or None,
        )

    if url.startswith('rtsp://'):
        parsed = urlparse(url)
        mountpoint = parsed.path
        if not mountpoint or mountpoint == '/':
            raise ValueError(f"Invalid mountpoint in RTSP URL: {url}")
        if not mountpoint.startswith('/'):
            mountpoint = '/' + mountpoint

        pwd = parsed.password if (parsed.username and parsed.password) else password
        return RequestLineResult(
            method='SOURCE',
            path=mountpoint,
            protocol='NTRIP/0.8',
            password=pwd,
            host=parsed.hostname or None,
            port=parsed.port or None,
        )

    if url.startswith('/'):
        return RequestLineResult('SOURCE', url, 'NTRIP/0.8', password=password)

    mountpoint = url if url.startswith('/') else '/' + url
    return RequestLineResult('SOURCE', mountpoint, 'NTRIP/0.8', password=password)


def parse_request_line(request_line: str) -> RequestLineResult:
    """解析请求行，覆盖 NTRIP 0.8/1.0/2.0 与 RTSP 的全部形态。

    非法格式抛 `ValueError`（与旧实现一致，调用方据此回 400）。
    """
    parts = request_line.split()
    if not parts:
        raise ValueError("Empty request line")

    method = parts[0].upper()

    if method == 'SOURCE':
        if len(parts) < 2:
            raise ValueError(f"Invalid SOURCE request format: {request_line}")

        if len(parts) == 2:
            # "SOURCE <url>" 或 "SOURCE /mount"（无密码，后续走 401）
            url_or_path = parts[1]
            if url_or_path.startswith('/') and not url_or_path.startswith(
                    ('http://', 'https://', 'rtsp://')):
                return RequestLineResult('SOURCE', url_or_path, 'NTRIP/1.0')
            return _parse_source_url(url_or_path)

        # "SOURCE /mount HTTP/1.0"：HTTP 风格的请求行，**没有密码字段**。
        # 不能按 "SOURCE <password> <mount>" 解析，否则 mount 会变成 "HTTP/1.0"，
        # 表现是源站一律被 400 "Invalid mount point name" 拒掉。
        if parts[2].upper().startswith(('HTTP/', 'NTRIP/')):
            path = parts[1]
            if not path.startswith('/'):
                path = '/' + path
            return RequestLineResult('SOURCE', path, parts[2])

        # "SOURCE <password> <mount>"
        password = parts[1]
        mountpoint_or_url = parts[2]
        if mountpoint_or_url.startswith(('http://', 'https://', 'rtsp://')):
            return _parse_source_url(mountpoint_or_url, password)

        mountpoint = (mountpoint_or_url if mountpoint_or_url.startswith('/')
                      else '/' + mountpoint_or_url)
        return RequestLineResult('SOURCE', mountpoint, 'NTRIP/1.0', password=password)

    if method == 'ADMIN' and len(parts) >= 3:
        password = parts[1]
        path = parts[2]
        if not path.startswith('/'):
            path = '/' + path
        return RequestLineResult('ADMIN', path, 'NTRIP/1.0', password=password)

    if len(parts) == 3:
        method, path, protocol = parts
        # RTSP 的 URL 保持原样（可以是 rtsp://...），HTTP 一律补前导 /
        if protocol.startswith('RTSP/'):
            return RequestLineResult(method, path, protocol)
        if not path.startswith('/'):
            path = '/' + path
        return RequestLineResult(method, path, protocol)

    raise ValueError(f"Invalid request line format: {request_line}")


# ==================== 协议版本判定 ====================

def should_downgrade_protocol(headers: Dict[str, str]) -> bool:
    """HTTP 请求但缺 Ntrip-Version 时，判断是否降级到 NTRIP 1.0。

    老客户端（leica/trimble 等）发的是 HTTP 但不会带 Connection/Host 头，
    按 2.0 处理会因缺 Host 被判非法，所以必须降级。
    """
    user_agent = headers.get('user-agent', '').lower()
    for client in _OLD_CLIENT_KEYWORDS:
        if client in user_agent and '2.0' not in user_agent:
            return True

    required_headers = ('connection', 'host')
    return any(h not in headers for h in required_headers)


def determine_ntrip_version(headers: Dict[str, str], request_line: str) -> VersionResult:
    """判定 NTRIP 版本与协议类型。

    逐分支与改造前的 `NTRIPHandler._determine_ntrip_version` 等价，
    差别只在于：不再写 `self.ntrip_version/self.protocol_type`，
    也不再直接打日志，而是把说明放进 `debug_note`。
    """
    parts = request_line.split()
    path = parts[1] if len(parts) >= 2 else '/'

    # ---- SOURCE / ADMIN：只有 0.8 与 1.0 两种 ----
    if request_line.startswith(('SOURCE ', 'ADMIN ')):
        if len(parts) >= 2:
            second = parts[1] if len(parts) == 2 else (parts[2] if len(parts) >= 3 else '')
            if (second.startswith(('http://', 'https://', 'rtsp://'))
                    or (len(parts) == 2
                        and (second.startswith('/') or not second.startswith('http')))):
                return VersionResult('0.8', 'ntrip0_8', '检测到 NTRIP 0.8 请求')
        return VersionResult('1.0', 'ntrip1_0', '检测到 NTRIP 1.0 请求')

    # ---- 先看协议标识 ----
    if 'HTTP/' in request_line:
        protocol_type = 'http'
    elif 'RTSP/' in request_line:
        return VersionResult('1.0', 'rtsp', '检测到 RTSP 协议')
    else:
        protocol_type = 'unknown'

    # ---- GET/POST + HTTP：靠 User-Agent 与头部特征区分 1.0/2.0 ----
    if request_line.startswith(('POST ', 'GET ')) and 'HTTP/' in request_line:
        user_agent = headers.get('user-agent', '').lower()

        if any(ua in user_agent for ua in _NTRIP_UA_KEYWORDS):
            if '2.0' in user_agent or 'HTTP/1.1' in request_line:
                return VersionResult('2.0', 'ntrip2_0', '检测到 NTRIP 2.0 HTTP 格式')
            return VersionResult('1.0', 'ntrip1_0_http', '检测到 NTRIP 1.0 HTTP 格式')

        if 'authorization' in headers:
            if 'HTTP/1.1' in request_line:
                return VersionResult('2.0', 'ntrip2_0', '检测到 NTRIP 2.0 HTTP 认证格式')
            return VersionResult('1.0', 'ntrip1_0_http', '检测到 NTRIP 1.0 HTTP 认证格式')

        if protocol_type == 'http' and 'ntrip' in user_agent and path not in ('/', ''):
            return VersionResult('2.0', 'ntrip2_0', '基于路径检测 NTRIP 2.0')

    # ---- Ntrip-Version 头（2.0 特有）----
    if 'NTRIP/2.0' in headers.get('ntrip-version', ''):
        return VersionResult('2.0', 'ntrip2_0', '检测到 NTRIP 2.0 协议')

    if protocol_type == 'http':
        if should_downgrade_protocol(headers):
            return VersionResult('1.0', 'ntrip1_0', '协议降级到 NTRIP 1.0')

        user_agent = headers.get('user-agent', '').lower()
        if any(k in user_agent for k in _DOWNGRADE_UA_KEYWORDS):
            return VersionResult('2.0', 'ntrip2_0', '基于 User-Agent 检测 NTRIP 2.0')
        return VersionResult('2.0', 'http', '使用 HTTP 协议')

    return VersionResult('1.0', 'ntrip1_0', '默认使用 NTRIP 1.0')


# ==================== 合法性校验 ====================

def is_empty_request(method: str, path: str, headers: Dict[str, str]) -> bool:
    """三项全空视为空请求。"""
    return not method and not path and not headers


def is_valid_request(method: str, path: str, headers: Dict[str, str],
                     protocol_type: str) -> Tuple[bool, str]:
    """校验请求合法性，返回 (是否合法, 原因)。"""
    if not method:
        return False, "Missing request method"
    if not path:
        return False, "Invalid path format"

    if protocol_type == 'rtsp':
        if not (path.startswith('/') or path.startswith('rtsp://')):
            return False, "Invalid RTSP path format"
    else:
        if not path.startswith('/'):
            return False, "Invalid path format"

    if protocol_type in ('http', 'ntrip2_0'):
        if 'host' not in headers:
            return False, "Missing Host header"

    supported = list(_SUPPORTED_METHODS)
    if protocol_type == 'rtsp':
        supported.extend(_RTSP_METHODS)

    if method.upper() not in supported:
        return False, f"Unsupported method: {method}"

    return True, "Valid request"


# ==================== 日志脱敏 ====================

def sanitize_request_for_logging(request_data: str) -> str:
    """过滤请求里的密码与 Authorization，避免凭据进日志。

    NTRIP 的怪癖：密码可能出现在请求行（`SOURCE <password> <mount>`、
    `GET <mount> <password>`），也可能在 Authorization 头里。两处都要盖掉。
    """
    try:
        lines = request_data.replace('\r\n', '\n').replace('\r', '\n').split('\n')
        sanitized: List[str] = []

        if lines:
            first_line = lines[0].strip()
            parts = first_line.split()
            # NTRIP 1.0：SOURCE 密码在第 2 段，GET 密码在第 3 段
            if ((first_line.startswith('SOURCE ') and len(parts) >= 3)
                    or (first_line.startswith('GET ') and len(parts) >= 3)):
                method = parts[0]
                if method == 'SOURCE':
                    mount = parts[2]
                    rest = ' '.join(parts[3:])
                    sanitized.append(
                        f'{method} [PASSWORD_REDACTED] {mount} {rest}'.strip())
                elif method == 'GET':
                    mount = parts[1]
                    sanitized.append(f'{method} {mount} [PASSWORD_REDACTED]')
                else:
                    sanitized.append(first_line)
            else:
                sanitized.append(first_line)

        for line in lines[1:]:
            line_lower = line.lower()
            if 'authorization:' in line_lower:
                if 'basic' in line_lower:
                    sanitized.append('Authorization: Basic [REDACTED]')
                elif 'digest' in line_lower:
                    sanitized.append('Authorization: Digest [REDACTED]')
                else:
                    sanitized.append('Authorization: [REDACTED]')
            else:
                sanitized.append(line)

        return '\n'.join(sanitized).replace('\r', '').strip()
    except Exception:
        return '[REQUEST DATA - SANITIZATION FAILED]'


# ==================== 读侧唯一入口 ====================

def parse_handshake(raw: Union[bytes, str],
                    max_header_bytes: int = MAX_HEADER_BYTES) -> HandshakeResult:
    """解析一次完整（或部分）请求，返回 `HandshakeResult`。

    reactor 读侧拿到新字节后反复调用它：
    * `complete=False` → 继续读；
    * `complete=True, ok=False` → 按 `error_code` 回错误并关闭；
    * `complete=True, ok=True` → 用 `trailing` 作为数据通道首包。

    thread 模式在 `handle_request` 里调用同一函数，保证两条路径解析结果一致。
    """
    result = HandshakeResult()

    if isinstance(raw, str):
        raw_bytes = raw.encode('utf-8', errors='ignore')
    else:
        raw_bytes = raw

    if not raw_bytes:
        result.error_code = 400
        result.error_message = "Bad Request: Empty request"
        return result

    end = find_header_end(raw_bytes)
    if end < 0:
        # 头还没收全：超限就判非法，否则让调用方继续读
        if len(raw_bytes) > max_header_bytes:
            result.error_code = 400
            result.error_message = "Bad Request: request header too large"
            result.complete = True
            return result
        return result

    result.complete = True

    header_block = raw_bytes[:end]
    result.trailing = raw_bytes[end:]

    if len(header_block) > max_header_bytes:
        result.error_code = 400
        result.error_message = "Bad Request: request header too large"
        return result

    lines, _ = split_header_block(header_block)
    if not lines or not lines[0].strip():
        result.error_code = 400
        result.error_message = "Bad Request: Empty request line"
        return result

    result.request_line = lines[0]
    try:
        rl = parse_request_line(result.request_line)
    except ValueError as exc:
        result.error_code = 400
        result.error_message = f"Bad Request: {exc}"
        return result

    result.method = rl.method
    result.path = rl.path
    result.protocol = rl.protocol
    result.password = rl.password
    result.host = rl.host
    result.port = rl.port

    result.headers = parse_headers(lines[1:])

    if is_empty_request(result.method, result.path, result.headers):
        result.error_code = 400
        result.error_message = "Bad Request: Empty request"
        return result

    version = determine_ntrip_version(result.headers, result.request_line)
    result.ntrip_version = version.ntrip_version
    result.protocol_type = version.protocol_type
    result.debug_note = version.debug_note

    valid, reason = is_valid_request(result.method, result.path,
                                     result.headers, result.protocol_type)
    if not valid:
        result.error_code = 400
        result.error_message = f"Bad Request: {reason}"
        return result

    result.user_agent = result.headers.get('user-agent', '')
    result.mount = result.path.lstrip('/')
    result.ok = True
    return result
