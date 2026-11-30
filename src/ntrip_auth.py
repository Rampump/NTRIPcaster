"""NTRIP 认证：thread 与 epoll 两种数据面共用的**唯一**实现。

## 为什么要抽出来

认证是"两种 IO 模型必须给出同一结论"的地方。如果 epoll 侧另写一份
`verify_user`，两边的分支顺序、`protocol_type` 判定、`request_type`
默认值迟早会分叉——表现就是"同一个账号 thread 能连、epoll 连不上"，
而这种 bug 在压测里极难复现。所以这里只留一份实现：

* `NTRIPHandler.verify_user()` 变成薄包装（保留 `self.username/mount` 回填）；
* reactor 的注册器直接调用本模块。

## 保持不变的语义

* Digest 明确拒绝（库里只有 PBKDF2，算不出 HA1）；
* 0.8 / 1.0 请求行密码、`ntrip1_password` 走挂载点密码校验；
* 只做鉴权，**限流一律交给 `try_reserve_slot`**（检查 + 占位原子完成）；
* 任何异常都返回 `(False, "Authentication error")`，绝不把异常抛给 IO 循环。
"""

import base64
import time

from . import logger
from .logger import log_debug, log_error


class AuthResult:
    """认证结果。`username` 可能为空串（未通过或匿名）。"""

    __slots__ = ('ok', 'message', 'username')

    def __init__(self, ok: bool, message: str = '', username: str = ''):
        self.ok = ok
        self.message = message
        self.username = username

    def __bool__(self):
        return self.ok

    def __repr__(self):
        return f"AuthResult(ok={self.ok}, message={self.message!r}, username={self.username!r})"


class _DigestWarnThrottle:
    """Digest 拒绝日志的限流器（每 60s 最多 3 条）。

    单独实现而不复用 `ntrip.AntiSpamLogger`：`ntrip` 会 import 本模块，
    反向 import 会成环。逻辑与 AntiSpamLogger 保持一致即可。
    """

    def __init__(self, window=60.0, max_count=3):
        self.window = window
        self.max_count = max_count
        self._state = {}

    def should_log(self, key: str) -> bool:
        now = time.time()
        count, first = self._state.get(key, (0, now))
        if now - first > self.window:
            count, first = 0, now
        count += 1
        self._state[key] = (count, first)
        if len(self._state) > 512:  # 防止源 IP 极多时无界增长
            self._state.clear()
        return count <= self.max_count


_digest_throttle = _DigestWarnThrottle()


def verify_user(db_manager, protocol_type, mount, auth_header,
                request_type='upload', ntrip1_password='',
                client_address=None) -> AuthResult:
    """按 NTRIP 版本分支校验用户/挂载点。

    参数全部显式传入（不依赖调用方的实例状态），这样 reactor 不需要为了
    认证去构造一个带 socket 的 `NTRIPHandler`。
    """
    try:
        mount_name = (mount or '').lstrip('/')
        auth_header = auth_header or ''
        client_address = client_address or ('?', 0)

        if auth_header[:7].lower() == 'digest ':
            if _digest_throttle.should_log(f"digest_{client_address[0]}"):
                logger.log_warning(
                    f"客户端使用 Digest 认证，服务端仅支持 Basic: {client_address}"
                )
            return AuthResult(False, "Digest authentication is not supported, use Basic")

        if protocol_type == "ntrip1_0":
            if auth_header.startswith('Basic '):
                return _verify_basic(db_manager, protocol_type, mount_name,
                                     auth_header, request_type, client_address)
            if ntrip1_password:
                ok, msg = db_manager.verify_mount_and_user(
                    mount_name, username=None, password=None,
                    mount_password=ntrip1_password)
                if not ok:
                    return AuthResult(False, msg)
                return AuthResult(True, "Authentication successful", f"source_{mount_name}")
            return AuthResult(False, "Authentication required")

        if protocol_type == "ntrip1_0_http":
            if auth_header.startswith('Basic '):
                return _verify_basic(db_manager, protocol_type, mount_name,
                                     auth_header, request_type, client_address)
            if ntrip1_password:
                ok, msg = db_manager.verify_mount_and_user(
                    mount_name, username=None, password=None,
                    mount_password=ntrip1_password, protocol_version="1.0")
                if not ok:
                    return AuthResult(False, msg)
                return AuthResult(True, "Authentication successful", f"http_{mount_name}")
            return AuthResult(False, "Missing authorization")

        if protocol_type == "ntrip0_8":
            if ntrip1_password:
                ok, msg = db_manager.verify_mount_and_user(
                    mount_name, username=None, password=None,
                    mount_password=ntrip1_password, protocol_version="1.0")
                if not ok:
                    return AuthResult(False, msg)
                return AuthResult(True, "Authentication successful", f"ntrip08_{mount_name}")
            return AuthResult(False, "Authentication required")

        if protocol_type == "ntrip2_0":
            if auth_header.startswith('Basic '):
                return _verify_basic(db_manager, protocol_type, mount_name,
                                     auth_header, request_type, client_address)
            if not auth_header and ntrip1_password:
                ok, msg = db_manager.verify_mount_and_user(
                    mount_name, username=None, password=None,
                    mount_password=ntrip1_password, protocol_version="1.0")
                if not ok:
                    return AuthResult(False, msg)
                return AuthResult(True, "Authentication successful", f"ntrip20_{mount_name}")
            return AuthResult(False, "Invalid authorization format")

        if protocol_type == "rtsp":
            if auth_header.startswith('Basic '):
                return _verify_basic(db_manager, protocol_type, mount_name,
                                     auth_header, request_type, client_address)
            if not auth_header and ntrip1_password:
                ok, msg = db_manager.verify_mount_and_user(
                    mount_name, username=None, password=None,
                    mount_password=ntrip1_password, protocol_version="1.0")
                if not ok:
                    return AuthResult(False, msg)
                return AuthResult(True, "Authentication successful", f"rtsp_{mount_name}")
            return AuthResult(False, "Invalid authorization format")

        # 未知/HTTP 版本：只接受 Basic
        if not auth_header:
            return AuthResult(False, "Missing authorization")
        if not auth_header.startswith('Basic '):
            return AuthResult(False, "Invalid authorization format")

        decoded = _decode_basic(auth_header)
        if decoded is None:
            return AuthResult(False, "Invalid credentials format")
        username, password = decoded
        ok, msg = db_manager.verify_mount_and_user(
            mount_name, username, password, mount_password=password,
            protocol_version="1.0")
        if not ok:
            return AuthResult(False, msg)
        return AuthResult(True, "Authentication successful", username)

    except Exception as exc:  # 认证异常绝不冒泡到 IO 循环
        log_error(f"用户验证异常: {exc}", exc_info=True)
        return AuthResult(False, "Authentication error")


def _decode_basic(auth_header):
    """解出 (username, password)；格式非法返回 None。"""
    try:
        encoded = auth_header[6:]
        decoded = base64.b64decode(encoded).decode('utf-8')
    except (ValueError, UnicodeDecodeError, TypeError):
        return None
    if ':' not in decoded:
        return None
    return decoded.split(':', 1)


def _verify_basic(db_manager, protocol_type, mount_name, auth_header,
                  request_type, client_address) -> AuthResult:
    decoded = _decode_basic(auth_header)
    if decoded is None:
        log_debug(f"Basic认证解码失败 {client_address}", 'ntrip')
        return AuthResult(False, "Invalid credentials format")
    username, password = decoded

    if request_type == "download":
        ok, msg = db_manager.verify_download_user(mount_name, username, password)
    elif protocol_type == "ntrip2_0":
        ok, msg = db_manager.verify_mount_and_user(
            mount_name, username, password, mount_password=None,
            protocol_version="2.0")
    else:
        ok, msg = db_manager.verify_mount_and_user(
            mount_name, username, password, mount_password=password,
            protocol_version="1.0")

    if not ok:
        return AuthResult(False, msg, username)
    return AuthResult(True, "Authentication successful", username)
