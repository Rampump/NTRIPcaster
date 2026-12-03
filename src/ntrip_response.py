"""NTRIP 响应构造：把"要发什么字节"与"怎么写 socket"彻底分开。

## 为什么要有这一层

thread 模式是"构造完直接 `sendall`"，epoll 模式是"构造完塞进写缓冲，
由 EPOLLOUT 事件驱动发出"。如果两边各写一份字符串拼接：

* 头顺序、`Content-Length` 是字符数还是字节数、1.0 的 `SOURCETABLE` 还是
  `ERROR`，任何一处走样都会让 W6 的"双模式字节哈希一致"（G1 硬门禁）失败；
* 现场问题会变成"某个客户端在 epoll 下连不上"，极难定位。

所以字节拼接只在本模块出现一次，两个数据面都只调用这里的函数。

## 兼容性约束

本模块的输出与改造前 `NTRIPHandler._send_response` 系列**逐字节一致**，
包括看起来不太优雅的地方（如 RTSP 响应里 `Content-Type` 出现两次）。
原因同上：G1 门禁比对的是字节，不是"我觉得更合理的样子"。
"""

import html
from datetime import datetime, timezone

from . import config


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime('%a, %d %b %Y %H:%M:%S GMT')


def standard_headers(protocol_type='ntrip2_0', ntrip_version='2.0',
                     additional_headers=None, session_id=None) -> str:
    """标准响应头块（与旧 `_generate_standard_headers` 一致）。"""
    headers = []

    if protocol_type == "ntrip2_0":
        headers.append("Ntrip-Version: NTRIP/2.0")
        headers.append("Cache-Control: no-cache, no-store, must-revalidate")
        headers.append("Pragma: no-cache")
        headers.append("Expires: 0")
    elif protocol_type == "rtsp":
        headers.append("CSeq: 1")
        headers.append(f"Session: {session_id if session_id is not None else 0}")
    elif ntrip_version == "2.0":
        headers.append("Ntrip-Version: NTRIP/2.0")

    headers.append(f"Date: {_utc_now()}")
    headers.append(f"Server: {config.APP_NAME}/{config.VERSION}")

    headers.append("X-Content-Type-Options: nosniff")
    headers.append("X-Frame-Options: DENY")

    if additional_headers:
        headers.extend(additional_headers)

    return "\r\n".join(headers) + "\r\n"


def http_response(status_line, content_type=None, content=None,
                  additional_headers=None, protocol_type='ntrip2_0',
                  ntrip_version='2.0', session_id=None) -> bytes:
    """通用 HTTP/RTSP 响应（与旧 `_send_response` 一致）。"""
    response = status_line + "\r\n"

    headers = []
    if content_type:
        headers.append(f"Content-Type: {content_type}")
    if content:
        # Content-Length 必须是**字节数**：中文按字符数算会让客户端提前截断
        body_bytes = content.encode('utf-8')
        headers.append(f"Content-Length: {len(body_bytes)}")

    response += standard_headers(protocol_type, ntrip_version,
                                headers + (additional_headers or []),
                                session_id=session_id)
    response += "\r\n"
    if content:
        response += content
    return response.encode('utf-8')


def upload_success(ntrip_version) -> bytes:
    """源站上传成功响应。"""
    if ntrip_version == "2.0":
        return http_response("HTTP/1.1 200 OK",
                             additional_headers=["Connection: keep-alive"],
                             protocol_type='ntrip2_0', ntrip_version='2.0')
    return b"ICY 200 OK\r\n\r\n"


def download_success(ntrip_version, protocol_type='ntrip2_0', session_id=None) -> bytes:
    """下载成功响应（2.0 为裸字节流，绝不做 chunked）。"""
    if ntrip_version == "2.0":
        return http_response(
            "HTTP/1.1 200 OK",
            content_type="application/octet-stream",
            additional_headers=["Connection: keep-alive", "Cache-Control: no-store"],
            protocol_type=protocol_type, ntrip_version='2.0',
            session_id=session_id)
    return b"ICY 200 OK\r\nConnection: keep-alive\r\n\r\n"


def auth_challenge(ntrip_version, message="Authentication required",
                   protocol_type='ntrip2_0', session_id=None) -> bytes:
    """401 认证挑战（只声明 Basic）。"""
    realm = "NTRIP"
    auth_headers = [f'WWW-Authenticate: Basic realm="{realm}"']

    if ntrip_version == "2.0":
        return http_response("HTTP/1.1 401 Unauthorized",
                             content_type="text/plain", content=message,
                             additional_headers=auth_headers,
                             protocol_type=protocol_type, ntrip_version='2.0',
                             session_id=session_id)

    # NTRIP 1.0：把理由放进 `X-Reason`，客户端能看到"为什么被拒"
    reason = ' '.join((message or 'Authentication required').split())
    response = "SOURCETABLE 401 Unauthorized\r\n"
    if reason.lower() != 'authentication required':
        response += f"X-Reason: {reason}\r\n"
    for header in auth_headers:
        response += f"{header}\r\n"
    response += "Content-Type: text/plain\r\n"
    response += "\r\n"
    response += reason + "\r\n"
    return response.encode('utf-8')


_STATUS_TEXT = {
    400: "Bad Request",
    401: "Unauthorized",
    404: "Not Found",
    405: "Method Not Allowed",
    408: "Request Timeout",
    409: "Conflict",
    500: "Internal Server Error",
    501: "Not Implemented",
    503: "Service Unavailable",
}


def error_response(ntrip_version, code, message,
                   protocol_type='ntrip2_0', session_id=None) -> bytes:
    """错误响应。"""
    if ntrip_version == "2.0":
        status_text = _STATUS_TEXT.get(code, "Error")
        return http_response(f"HTTP/1.1 {code} {status_text}",
                             content_type="text/plain", content=message,
                             protocol_type=protocol_type, ntrip_version='2.0',
                             session_id=session_id)
    return f"ERROR {code} {message}\r\n\r\n".encode('utf-8')


def sourcetable(ntrip_version, content_str) -> bytes:
    """挂载点列表（1.0 用 SOURCETABLE，2.0 用标准 HTTP）。

    头部顺序与旧 `_send_mount_list` 完全一致：这里没有复用
    `standard_headers`，因为旧实现在这条路径上用的是另一套头。
    ENDSOURCETABLE 必须属于 body 并计入 Content-Length；否则 HTTP
    客户端按 Content-Length 读取时会丢掉尾部标记。
    """
    body = content_str
    if not body.endswith('\r\n'):
        body += '\r\n'
    body += 'ENDSOURCETABLE\r\n'
    body_len = len(body.encode('utf-8'))
    now = _utc_now()

    if ntrip_version == "2.0":
        lines = [
            "HTTP/1.1 200 OK",
            f"Server: NTRIP 2RTK caster {config.APP_VERSION}",
            f"Date: {now}",
            "Ntrip-Version: Ntrip/2.0",
            f"Content-Length: {body_len}",
            "Content-Type: text/plain",
            "Connection: close",
            "",
            body,
        ]
        return '\r\n'.join(lines).encode('utf-8')

    lines = [
        "SOURCETABLE 200 OK",
        f"Server: NTRIP 2RTK caster {config.APP_VERSION}",
        f"Date: {now}",
        "Ntrip-Version: Ntrip/1.0",
        f"Content-Length: {body_len}",
        "Content-Type: text/plain",
        "Connection: close",
        "",
        body,
    ]
    return '\r\n'.join(lines).encode('utf-8')


def sourcetable_html(content_str) -> bytes:
    """浏览器访问源表时的 HTML 视图（`<pre>` 包裹，与 rtk2go 的做法一致）。

    ## 为什么单独有这个函数

    浏览器发的是 `GET / HTTP/1.1`，既没有 `Ntrip-Version` 头、UA 也不含
    `NTRIP`，协议判定会落到 `protocol_type='http'`。这类请求如果直接回
    `text/plain` 也能看，但一屏上千行没有标题、长行被折成一团；包一层
    `<pre>` 保留原始等宽排版，可读性差得很远。

    NTRIP 客户端永远走不到这里：它们的 UA 不含 `Mozilla`，调用方按 UA
    分流到 `sourcetable()`（纯文本）。

    ## 为什么不做表格化

    STR 行的字段数随 NTRIP 版本变化（1.0 是 15 个、2.0 是 19 个），按位置
    切列一旦遇到异常行就会整体错位。保留原始排版不会误读。

    ## 状态行固定 HTTP/1.1

    触发条件就是"浏览器"，而浏览器只认 HTTP；沿用 `sourcetable()` 的 1.0
    分支会发出 `SOURCETABLE 200 OK`，浏览器直接判协议错误、一个字都不显示
    ——这正是本函数要解决的原始问题。
    """
    body_text = content_str
    if not body_text.endswith('\r\n'):
        body_text += '\r\n'
    body_text += 'ENDSOURCETABLE\r\n'

    # 挂载点名允许出现 `&`、`<` 等字符，必须转义后再放进 `<pre>`
    page = (
        '<!DOCTYPE html>\n'
        '<html><head><meta charset="utf-8">\n'
        '<title>NTRIP Caster Table</title>\n'
        '<style>'
        "body{font-family:system-ui,-apple-system,'Segoe UI',sans-serif;"
        'margin:24px;color:#1a1a1a;background:#fff;}'
        'h1{font-size:18px;margin:0 0 6px;}'
        '.note{color:#666;font-size:13px;margin:0 0 14px;}'
        'pre{background:#f6f8fa;border:1px solid #d8dee4;border-radius:6px;'
        'padding:12px;overflow-x:auto;font-size:12px;line-height:1.5;}'
        '</style></head><body>\n'
        '<h1>NTRIP Caster Table</h1>\n'
        '<p class="note">浏览器视图。NTRIP 客户端向同一地址请求会得到纯文本源表'
        '（<code>Content-Type: text/plain</code>）。</p>\n'
        '<pre>' + html.escape(body_text) + '</pre>\n'
        '</body></html>\n'
    )

    lines = [
        "HTTP/1.1 200 OK",
        f"Server: NTRIP 2RTK caster {config.APP_VERSION}",
        f"Date: {_utc_now()}",
        "Ntrip-Version: Ntrip/2.0",
        f"Content-Length: {len(page.encode('utf-8'))}",
        "Content-Type: text/html; charset=utf-8",
        "Connection: close",
        "",
        page,
    ]
    return '\r\n'.join(lines).encode('utf-8')


def is_browser_request(protocol_type, user_agent) -> bool:
    """是否按"浏览器看源表"处理（返回 HTML 而不是纯文本）。

    两个条件同时成立才算：协议被判成普通 `http`（说明既没有
    `Ntrip-Version` 头、UA 也不含 NTRIP），且 UA 是浏览器。
    NTRIP 客户端即便 UA 里带 `Mozilla` 也不会满足第一条。
    """
    return (protocol_type or '') == 'http' and \
        'mozilla' in (user_agent or '').lower()


def sdp_description(mount) -> str:
    """RTSP DESCRIBE 的 SDP（与旧实现一致）。"""
    origin_ip = config.HOST if config.HOST != "0.0.0.0" else "127.0.0.1"
    return f"""v=0
o=- 0 0 IN IP4 {origin_ip}
s=NTRIP Stream {mount}
c=IN IP4 0.0.0.0
t=0 0
m=application 0 RTP/AVP 96
a=rtpmap:96 rtcm/1000
a=control:*
"""
