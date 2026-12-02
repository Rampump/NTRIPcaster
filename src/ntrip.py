#!/usr/bin/env python3
"""
ntrip.py - NTRIP Caster主程序模块
功能：监听NTRIP请求端口，接收上传和下载请求，验证用户和挂载点的有效性
"""

import errno
import re
import time
import socket
import threading
from threading import Thread
from concurrent.futures import ThreadPoolExecutor
from queue import Queue, Full, Empty
from collections import defaultdict

from . import forwarder
from . import config
from . import logger
from . import ntrip_auth
from . import ntrip_protocol
from . import ntrip_registrar
from . import ntrip_response
from .logger import log_debug, log_info, log_warning, log_error, log_system_event
from . import connection


DEBUG = config.DEBUG
VERSION = config.VERSION
# 注意：端口不在导入期缓存，统一在运行时读取 config.NTRIP_PORT，
# 否则 load_from_env() 的环境变量覆盖对监听端口不生效。
WEB_PORT = config.WEB_PORT
BUFFER_SIZE = config.BUFFER_SIZE

# 全局停止事件：worker 线程里的长驻循环（下载保活、上传接收）都监听它，
# 关闭时置位即可让线程尽快退出，避免 thread_pool.shutdown(wait=True) 永久阻塞。
SHUTDOWN_EVENT = threading.Event()

#: 自报用户名的字符白名单：只认 ASCII 字母数字 + 少量连接符。
#: 不是这些字符（中文 / emoji / 空格 / 控制字符 / 分隔符等）一律回落匿名占位名。
_DECLARED_USER_RE = re.compile(r'^[A-Za-z0-9_.@-]{1,50}$')


def declared_username(auth_header):
    """从 `Authorization` 头里取出**客户端自报**的用户名（不校验密码）。

    `upload_only` 下下载侧本来就不验证口令，但完全不记名字的话，所有订阅都
    落在占位用户名上：管理页永远显示"所有账号离线"，而首页明明有在线用户。
    这里只做 base64 解码 + 字符白名单，**不做任何 PBKDF2 / 数据库查询** ——
    它跑在每个客户端建连的热路径上，一次哈希校验就能把 12,000 连接打回
    5,000（历史回归见 `_prune_locked_unsafe` 的注释）。

    返回空串表示"客户端没带凭据/格式非法"，调用方回落到占位用户名。
    """
    if not auth_header or not isinstance(auth_header, str):
        return ''
    header = auth_header.strip()
    if not header.lower().startswith('basic '):
        return ''
    decoded = ntrip_auth._decode_basic(header)
    if not decoded:
        return ''
    candidate = (decoded[0] or '').strip()
    if not candidate or len(candidate) > 50:
        return ''
    # 白名单：只认 ASCII 字母数字 + 少数连接符。中文、emoji、空格、控制
    # 字符、URL 分隔符等一律回落匿名占位名，避免把奇怪字符带进日志、
    # Web 表格和 connection_id。
    if not _DECLARED_USER_RE.match(candidate):
        return ''
    return candidate


def resolve_download_auth(mount, auth_header, client_ip=""):
    """下载侧认证模式判定（thread / epoll 两种模式共用同一份逻辑）。

    返回 (need_verify: bool, username: str|None, reason: str)

    * full        → 必须校验用户名密码（旧行为，默认）
    * upload_only → 跳过用户密码校验，用占位用户名记账；
                    **挂载点校验、外部可用性、限流、记账、踢人全部保留**。
                    客户端带了 `Authorization` 时，把其中**自报**的用户名
                    作为连接归属（不校验密码），这样管理页的"在线状态"和
                    "在线连接"能对得上；没带凭据的仍记为占位用户名。
                    源站上传不受本函数影响，永远强制校验（安全底线）。

    注意：upload_only 下即使客户端带了**错误**的 Authorization 也放行（这是
    "关闭下载验证"的本意），只在日志里记 debug，不产生认证日志（省 CPU）。
    """
    if getattr(config, 'AUTH_MODE', 'full') != 'upload_only':
        return True, None, 'full'
    declared = declared_username(auth_header)
    if declared:
        return False, declared, 'upload_only_declared'
    return False, getattr(config, 'ANONYMOUS_DOWNLOAD_USERNAME', 'anonymous'), 'upload_only'


def download_reserve_policy():
    """下载侧限流策略：返回 (user_limit, ip_limit, reason)。

    upload_only 下所有匿名连接共用一个占位用户名，按用户限流会立刻误杀，
    因此 user_limit 强制为 0（不限），改由 MAX_CONNECTIONS_PER_IP 提供
    IP 维度的保护（默认 0 = 不限，与压测口径一致）。
    """
    if getattr(config, 'AUTH_MODE', 'full') != 'upload_only':
        return getattr(config, 'MAX_CONNECTIONS_PER_USER', 3), 0, 'full'
    return 0, getattr(config, 'MAX_CONNECTIONS_PER_IP', 0) or 0, 'upload_only'


def _write_socket(sock, data):
    """把已构造好的响应字节写出去。

    模块级函数而非方法：测试里常用 SimpleNamespace 冒充 handler，
    只提供 `client_socket` 就够了，不必再补一个方法桩。
    """
    if not data:
        return
    try:
        sock.sendall(data)
    except Exception as e:
        if SHUTDOWN_EVENT.is_set():
            logger.log_debug(f"关闭过程中发送响应中断: {e}", 'ntrip')
        else:
            logger.log_error(f"发送响应失败: {e}", exc_info=True)


class AntiSpamLogger:
    def __init__(self, time_window=60, max_count=5):
        self.time_window = time_window  
        self.max_count = max_count      
        self.message_counts = defaultdict(list)  
        self.suppressed_counts = defaultdict(int)  
        self.lock = threading.Lock()
    
    def should_log(self, message_key):
        """判断是否应该记录日志"""
        with self.lock:
            now = time.time()
           
            self.message_counts[message_key] = [
                timestamp for timestamp in self.message_counts[message_key]
                if now - timestamp < self.time_window
            ]
            
            if len(self.message_counts[message_key]) < self.max_count:
                self.message_counts[message_key].append(now)
                return True
            else:
                self.suppressed_counts[message_key] += 1
                return False
    
    def get_suppressed_count(self, message_key):
        """获取被抑制的消息数量"""
        with self.lock:
            count = self.suppressed_counts[message_key]
            self.suppressed_counts[message_key] = 0  
            return count

anti_spam_logger = AntiSpamLogger(time_window=60, max_count=3)
MAX_CONNECTIONS = config.MAX_CONNECTIONS
MAX_CONNECTIONS_PER_USER = config.MAX_CONNECTIONS_PER_USER
MAX_WORKERS = config.MAX_WORKERS
CONNECTION_QUEUE_SIZE = config.CONNECTION_QUEUE_SIZE

# 获取日志记录器

class NTRIPHandler:
    """NTRIP请求处理器"""
    
    # 挂载点名白名单：与 Web 端创建挂载点时的校验保持一致。
    # 挂载点名直接来自请求路径，若不校验会原样进入在线列表并渲染到管理页面。
    # 正则的唯一实现在 ntrip_registrar（reactor 的注册器也用它），这里只引用。
    MOUNT_NAME_RE = ntrip_registrar.MOUNT_NAME_RE
    
    def __init__(self, client_socket, client_address, db_manager):
        self.client_socket = client_socket
        self.client_address = client_address
        self.db_manager = db_manager
        self.ntrip_version = "1.0"
        self.protocol_type = "ntrip1_0"
        self.user_agent = ""
        self.mount = ""
        self.username = ""
        self.ntrip1_password = ""  
        
        self.client_socket.settimeout(config.SOCKET_TIMEOUT)

        self._configure_socket()
        self._configure_keepalive()

    def _configure_socket(self):
        """延迟与内核内存两个方向的 socket 选项（与 epoll 模式同口径）。

        `TCP_NODELAY`：RTK 是低频小包，Nagle 会攒到 MSS/ACK 才发，白加 40ms 级延迟。
        `SO_RCVBUF/SO_SNDBUF`：默认 tcp_rmem 中间值 128KB，12,000 连接就是 1.7GB
        内核态不可回收内存（进程 RSS 里看不到）。这里与 reactor 用同一组配置项，
        两种模式的资源画像才可比。
        """
        try:
            self.client_socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        for opt, value in ((socket.SO_RCVBUF, getattr(config, 'IO_SOCKET_RCVBUF', 0)),
                           (socket.SO_SNDBUF, getattr(config, 'IO_SOCKET_SNDBUF', 0))):
            if not value or value <= 0:
                continue
            try:
                self.client_socket.setsockopt(socket.SOL_SOCKET, opt, int(value))
            except OSError as e:
                logger.log_debug(f"设置 socket 缓冲失败({opt}={value}): {e}", 'ntrip')

    def _configure_keepalive(self):
        """配置TCP Keep-Alive（跨平台统一实现）"""
        try:
            if not config.TCP_KEEPALIVE['enabled']:
                return
                
            # 启用TCP Keep-Alive 
            self.client_socket.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            
            try:
                if hasattr(socket, 'TCP_KEEPIDLE'):
                    self.client_socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, config.TCP_KEEPALIVE['idle'])
                if hasattr(socket, 'TCP_KEEPINTVL'):
                    self.client_socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, config.TCP_KEEPALIVE['interval'])
                if hasattr(socket, 'TCP_KEEPCNT'):
                    self.client_socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, config.TCP_KEEPALIVE['count'])
                
                message_key = "tcp_keepalive_configured"
                if anti_spam_logger.should_log(message_key):
                    suppressed = anti_spam_logger.get_suppressed_count(message_key)
                    if suppressed > 0:
                        logger.log_debug(f"TCP Keep-Alive已配置: idle={config.TCP_KEEPALIVE['idle']}s (已抑制{suppressed}条相似消息)", 'ntrip')
                    else:
                        logger.log_debug(f"TCP Keep-Alive已配置: idle={config.TCP_KEEPALIVE['idle']}s", 'ntrip')
            except OSError:
               
                logger.log_debug("TCP Keep-Alive已启用（使用系统默认参数）", 'ntrip')
        except Exception as e:
            logger.log_debug(f"配置Keep-Alive失败: {e}", 'ntrip')
    
    def handle_request(self):
        """处理NTRIP请求，增强验证和错误处理"""
        try:
            # 改为debug级别，避免频繁日志
            log_debug(f"=== 开始处理请求 {self.client_address} ===")
           
            # 循环读取直到拿到完整请求头：原来只 recv 一次，
            # TCP 分段或客户端分两次写 "GET" + "Authorization" 时会解析失败返回 400
            raw_request_bytes = b''
            while b'\r\n\r\n' not in raw_request_bytes:
                chunk = self.client_socket.recv(min(BUFFER_SIZE, 8192))
                if not chunk:
                    break
                raw_request_bytes += chunk
                if len(raw_request_bytes) > 16384:  # 请求头上限，防止恶意客户端撑爆内存
                    log_debug(f"请求头超过 16KB，按非法请求处理: {self.client_address}")
                    break
            
            request_data = raw_request_bytes.decode('utf-8', errors='ignore')
            if not request_data:
                log_debug(f"客户端 {self.client_address} 发送空请求")
                return
            
            raw_request = request_data[:200]
            sanitized_request = self._sanitize_request_for_logging(raw_request)

            # 改为debug级别，避免频繁日志
            log_debug(f"检测到连接请求来自 {self.client_address}: {sanitized_request}")
            
            lines = request_data.strip().split('\r\n')
            if not lines or not lines[0].strip():
                self.send_error_response(400, "Bad Request: Empty request line")
                return
            
            request_line = lines[0]
            try:
                method, path, protocol = self._parse_request_line(request_line)
               
            except ValueError as e:
                log_debug(f"请求行解析失败 {self.client_address}: {e}")
                self.send_error_response(400, f"Bad Request: {str(e)}")
                return
            
            headers = self._parse_headers(lines[1:])
            
            if self._is_empty_request(method, path, headers):
                log_debug(f"检测到空请求 {self.client_address}")
                self.send_error_response(400, "Bad Request: Empty request")
                return
            
            self._determine_ntrip_version(headers, request_line)
            
            is_valid, error_msg = self._is_valid_request(method, path, headers)
            if not is_valid:
                # 验证失败保持info级别，这是重要信息
                log_info(f"请求验证失败 {self.client_address}: {error_msg}")
                self.send_error_response(400, f"Bad Request: {error_msg}")
                return
            
            self.user_agent = headers.get('user-agent', 'Unknown')
            
            # 改为debug级别，避免频繁日志
            log_debug(f"请求验证通过 {self.client_address}: {method} {path} (协议: {self.protocol_type})")

            if method.upper() in ['SOURCE', 'POST']:
                
                self.handle_upload(path, headers)
            elif method.upper() == 'GET':
               
                if self.protocol_type in ['ntrip1_0_http', 'ntrip2_0', 'ntrip1_0', 'ntrip0_8']:
                    self.handle_download(path, headers)
                else:
                   
                    self.handle_http_get(path, headers)

            elif method.upper() == 'OPTIONS':
                
                self.handle_options(headers)
            elif method.upper() in ['DESCRIBE', 'SETUP', 'PLAY', 'PAUSE', 'TEARDOWN', 'RECORD']:
               
                self.handle_rtsp_command(method, path, headers)
            else:
                self.send_error_response(405, f"Method Not Allowed: {method}")
        
        except socket.timeout:
            log_debug(f"客户端 {self.client_address} 连接超时")
            
            self._cleanup()
        except UnicodeDecodeError as e:
            log_debug(f"请求解码失败 {self.client_address}: {e}")
            self.send_error_response(400, "Bad Request: Invalid encoding")
           
            self._cleanup()
        except Exception as e:
            # 关闭过程中 socket 会被主动 shutdown/close，这里不再是真正的异常，避免刷错误日志
            if SHUTDOWN_EVENT.is_set():
                log_debug(f"关闭过程中中断连接 {self.client_address}: {e}")
                self._cleanup()
                return
            log_error(f"处理请求异常 {self.client_address}: {e}", exc_info=True)
            self.send_error_response(500, "Internal Server Error")
           
            self._cleanup()
    
    def _parse_request_line(self, request_line):
        """解析请求行（薄包装）。

        deprecated: 解析逻辑已迁到 `src/ntrip_protocol.parse_request_line`，
        这里只负责把协议层解析出的密码/源站地址回填到实例属性，保持调用点
        与旧行为完全一致。新代码请直接用 `ntrip_protocol`。
        """
        rl = ntrip_protocol.parse_request_line(request_line)
        if rl.password:
            self.ntrip1_password = rl.password
        return rl.as_tuple()

    def _parse_headers(self, header_lines):
        """解析请求头（薄包装）。deprecated: 见 `ntrip_protocol.parse_headers`。"""
        return ntrip_protocol.parse_headers(header_lines)

    def _determine_ntrip_version(self, headers, request_line):
        """判定协议版本（薄包装）。

        deprecated: 判定逻辑见 `ntrip_protocol.determine_ntrip_version`。
        这里负责把结果写回实例属性，并按原样输出 debug 日志。
        """
        res = ntrip_protocol.determine_ntrip_version(headers, request_line)
        self.ntrip_version = res.ntrip_version
        self.protocol_type = res.protocol_type
        if res.debug_note:
            log_debug(f"{res.debug_note}: {self.client_address}")

    def _is_valid_request(self, method, path, headers):
        """deprecated: 见 `ntrip_protocol.is_valid_request`。"""
        return ntrip_protocol.is_valid_request(method, path, headers,
                                              getattr(self, 'protocol_type', ''))

    def _is_empty_request(self, method, path, headers):
        """deprecated: 见 `ntrip_protocol.is_empty_request`。"""
        return ntrip_protocol.is_empty_request(method, path, headers)

    def _sanitize_request_for_logging(self, request_data):
        """deprecated: 见 `ntrip_protocol.sanitize_request_for_logging`。"""
        return ntrip_protocol.sanitize_request_for_logging(request_data)

    def verify_user(self, mount, auth_header, request_type="upload"):
        """验证用户与挂载点（薄包装）。

        实现已迁到 `src/ntrip_auth.py`，两套 IO 模型共用同一份判定逻辑；
        这里只负责把解析出的 `username` / `mount` 回填到实例，保持调用点不变。
        """
        result = ntrip_auth.verify_user(
            self.db_manager, self.protocol_type, mount, auth_header,
            request_type=request_type,
            ntrip1_password=getattr(self, 'ntrip1_password', ''),
            client_address=self.client_address)
        self.mount = (mount or '').lstrip('/')
        if result.username:
            self.username = result.username
        return result.ok, result.message

    def handle_options(self, headers):
        """处理OPTIONS请求（CORS预检等）"""
        try:
            logger.log_debug(f"OPTIONS请求 {self.client_address}")
            
            # CORS响应头 - 已移除，NTRIP协议不需要CORS
            # NTRIP客户端不是浏览器，不受CORS限制
            
            # 使用标准响应方法，确保包含Content-Length
            self._send_response(
                "HTTP/1.1 200 OK",
                content_type="text/plain",
                content=""
            )
            
            logger.log_debug(f"OPTIONS请求处理完成 {self.client_address}")
            
        except Exception as e:
            logger.log_error(f"OPTIONS请求处理异常 {self.client_address}: {e}", exc_info=True)
            self.send_error_response(500, "Internal Server Error")
    
    def handle_rtsp_command(self, method, path, headers):
        """处理RTSP协议命令"""
        try:
            # 提取挂载点名称
            if path.startswith('rtsp://'):
                # 从RTSP URL中提取挂载点
                from urllib.parse import urlparse
                parsed = urlparse(path)
                mount = parsed.path.lstrip('/')
            else:
                mount = path.lstrip('/')
            
            if not mount:
                self.send_error_response(400, "Missing mount point")
                return
            
            self.mount = mount
            
            # 验证用户（RTSP可能使用不同的认证机制）
            auth_header = headers.get('authorization', '')
            is_valid, message = self.verify_user(mount, auth_header)
            
            if not is_valid:
                self.send_auth_challenge(message)
                return
            
            # 根据RTSP命令类型处理
            if method.upper() == 'DESCRIBE':
                self._handle_rtsp_describe(mount, headers)
            elif method.upper() == 'SETUP':
                self._handle_rtsp_setup(mount, headers)
            elif method.upper() == 'PLAY':
                self._handle_rtsp_play(mount, headers)
            elif method.upper() == 'PAUSE':
                self._handle_rtsp_pause(mount, headers)
            elif method.upper() == 'TEARDOWN':
                self._handle_rtsp_teardown(mount, headers)
            elif method.upper() == 'RECORD':
                self._handle_rtsp_record(mount, headers)
            else:
                self.send_error_response(501, f"RTSP method not implemented: {method}")
                
        except Exception as e:
            logger.log_error(f"处理RTSP命令异常: {e}", exc_info=True)
            self.send_error_response(500, "Internal Server Error")
    
    def _handle_rtsp_describe(self, mount, headers):
        """处理RTSP DESCRIBE命令"""
        # 检查挂载点是否存在
        if not connection.check_mount_exists(mount):
            self.send_error_response(404, "Mount point not found")
            return
        
        # 生成SDP描述
        sdp_content = self._generate_sdp_description(mount)
        
        rtsp_headers = {
            'Content-Type': 'application/sdp',
            'Content-Length': str(len(sdp_content))
        }
        
        self._send_response('RTSP/1.0 200 OK', content_type='application/sdp', 
                          content=sdp_content, additional_headers=rtsp_headers)
    
    def _handle_rtsp_setup(self, mount, headers):
        """处理RTSP SETUP命令"""
        # 检查挂载点是否存在
        if not connection.check_mount_exists(mount):
            cseq = headers.get('cseq', '1')
            response_headers = {'CSeq': cseq}
            self._send_response("RTSP/1.0 404 Not Found", additional_headers=response_headers)
            return
        
        # 解析Transport头
        transport = headers.get('transport', 'RTP/AVP;unicast')
        client_port = '8000-8001'  # 默认端口
        
        # 提取客户端端口信息
        if 'client_port=' in transport:
            try:
                client_port = transport.split('client_port=')[1].split(';')[0]
            except:
                pass
        
        session_id = f"{mount}-{int(time.time())}"
        
        cseq = headers.get('cseq', '1')
        rtsp_headers = {
            'CSeq': cseq,
            'Transport': f'RTP/AVP;unicast;client_port={client_port};server_port=8002-8003',
            'Session': session_id,
            'Cache-Control': 'no-cache'
        }
        
        self._send_response('RTSP/1.0 200 OK', additional_headers=rtsp_headers)
    
    def _handle_rtsp_play(self, mount, headers):
        """处理RTSP PLAY命令"""
        cseq = headers.get('cseq', '1')
        session = headers.get('session', '')
        
        rtsp_headers = {
            'CSeq': cseq,
            'Session': session,
            'Range': 'npt=0.000-',
            'RTP-Info': f'url=rtsp://{config.HOST if config.HOST != "0.0.0.0" else "localhost"}:{config.NTRIP_PORT}/{mount};seq=1;rtptime=0'
        }
        
        self._send_response('RTSP/1.0 200 OK', additional_headers=rtsp_headers)
        # 开始数据流传输
        self.handle_download('/' + mount, headers)
    
    def _handle_rtsp_pause(self, mount, headers):
        """处理RTSP PAUSE命令"""
        cseq = headers.get('cseq', '1')
        session = headers.get('session', '')
        
        rtsp_headers = {
            'CSeq': cseq,
            'Session': session
        }
        
        self._send_response('RTSP/1.0 200 OK', additional_headers=rtsp_headers)
    
    def _handle_rtsp_teardown(self, mount, headers):
        """处理RTSP TEARDOWN命令"""
        cseq = headers.get('cseq', '1')
        session = headers.get('session', '')
        
        rtsp_headers = {
            'CSeq': cseq,
            'Session': session
        }
        
        self._send_response('RTSP/1.0 200 OK', additional_headers=rtsp_headers)
        # 清理连接
        self._cleanup()
    
    def _handle_rtsp_record(self, mount, headers):
        """处理RTSP RECORD命令"""
        cseq = headers.get('cseq', '1')
        session = headers.get('session', '')
        
        rtsp_headers = {
            'CSeq': cseq,
            'Session': session
        }
        
        self._send_response('RTSP/1.0 200 OK', additional_headers=rtsp_headers)
        
        self.handle_upload('/' + mount, headers)
    
    def _generate_sdp_description(self, mount):
        """生成SDP描述"""
        # 获取实际的IP地址用于SDP描述
        origin_ip = config.HOST if config.HOST != "0.0.0.0" else "127.0.0.1"
        sdp = f"""v=0
o=- 0 0 IN IP4 {origin_ip}
s=NTRIP Stream {mount}
c=IN IP4 0.0.0.0
t=0 0
m=application 0 RTP/AVP 96
a=rtpmap:96 rtcm/1000
a=control:*
"""
        return sdp
    
    def handle_upload(self, path, headers):
        """源站上传（thread 模式）：业务判定全部交给 SourceRegistrar。

        这里只剩下三件事：调注册器、发它算好的响应字节、进入读循环。
        判定顺序、回滚、日志与 epoll 模式完全一致（同一份代码）。
        """
        try:
            decision = ntrip_registrar.SourceRegistrar(self.db_manager).register(
                path, self.client_address[0], getattr(self, 'user_agent', 'Unknown'),
                getattr(self, 'ntrip_version', '1.0'),
                getattr(self, 'protocol_type', 'ntrip1_0'),
                headers.get('authorization', ''),
                ntrip1_password=getattr(self, 'ntrip1_password', ''),
                client_socket=self.client_socket)

            self.mount = decision.mount
            if decision.username:
                self.username = decision.username

            if not decision.ok:
                log_info(f"源站注册被拒 {self.client_address}: {decision.reason}")
                _write_socket(self.client_socket, decision.response)
                return

            self.mount_connection_established = True
            _write_socket(self.client_socket, decision.response)

            logger.log_info(f"=== 开始接收RTCM数据 ===: mount={self.mount}")
            self._receive_rtcm_data(self.mount)

        except Exception as e:
            logger.log_error(f"处理上传请求异常: {e}", exc_info=True)
            _write_socket(self.client_socket, ntrip_response.error_response(
                getattr(self, 'ntrip_version', '1.0'), 500,
                "Internal Server Error",
                protocol_type=getattr(self, 'protocol_type', 'ntrip1_0')))

    def handle_download(self, path, headers):
        """下载订阅（thread 模式）：业务判定全部交给 ClientRegistrar。

        200 响应由注册器作为 forwarder 的首包排进发送队列（`initial_data`），
        保证它一定先于任何 RTCM 数据写出，且不会与发送线程抢写同一 socket。
        """
        try:
            if path.strip().lower() in ntrip_registrar.SOURCETABLE_PATHS:
                self._send_mount_list()
                return

            auth_header = next((v for k, v in headers.items()
                                if k.lower() == 'authorization'), '')

            decision = ntrip_registrar.ClientRegistrar(self.db_manager).register(
                path, self.client_address[0],
                getattr(self, 'user_agent', 'Unknown'),
                getattr(self, 'ntrip_version', '1.0'),
                getattr(self, 'protocol_type', 'ntrip2_0'),
                auth_header, client_socket=self.client_socket)

            self.mount = decision.mount
            if decision.username:
                self.username = decision.username

            if not decision.ok:
                log_info(f"订阅被拒 {self.client_address}: mount={decision.mount} "
                         f"reason={decision.reason}")
                _write_socket(self.client_socket, decision.response)
                return

            self.connection_id = decision.connection_id
            self.client_info = decision.client_info
            self._ext_acquired = decision.ext_acquired

            if decision.is_external and config.EXTERNAL_GGA_FORWARD:
                self._start_gga_reader(decision.ext_holder)

            self._keep_connection_alive()

        except Exception as e:
            logger.log_error(f"处理下载请求异常: {e}", exc_info=True)
            self._release_external()
            _write_socket(self.client_socket, ntrip_response.error_response(
                getattr(self, 'ntrip_version', '1.0'), 500,
                "Internal Server Error",
                protocol_type=getattr(self, 'protocol_type', 'ntrip1_0')))

    def handle_http_get(self, path, headers):
        """处理普通HTTP GET请求"""
        try:
            if path == '/' or path == '':
                content = "<!DOCTYPE html><html><head><title>NTRIP Caster</title></head><body><h1>NTRIP Caster Server</h1><p>This is an NTRIP Caster server.</p></body></html>"
                self._send_response(
                    "HTTP/1.1 200 OK",
                    content_type="text/html",
                    content=content
                )
            else:
                self.send_error_response(404, "Not Found")
        except Exception as e:
            logger.log_error(f"处理HTTP GET请求异常: {e}", exc_info=True)
            self.send_error_response(500, "Internal Server Error")
    
    def _receive_rtcm_data(self, mount):
        """接收RTCM数据循环"""
        try:
            while not SHUTDOWN_EVENT.is_set():
                try:
                    data = self.client_socket.recv(BUFFER_SIZE)
                    if not data:
                        # 连接已关闭
                        logger.log_debug(f"挂载点 {mount} 连接已关闭", 'ntrip')
                        break
                    
                    forwarder.upload_data(mount, data)

                    # 字节/包统计已由 forwarder.upload_data() 内部调用
                    # connection.update_mount_data_stats() 完成，这里不能再记一次，
                    # 否则 total_bytes / data_rate 会整整翻倍。
                    
                except socket.timeout:
                    # socket.timeout 是 OSError 子类，必须放在前面，否则上游静默超时会被直接断开
                    logger.log_debug(f"挂载点 {mount} 数据接收超时", 'ntrip')
                    continue
                except OSError as e:
                    # winerror 是 Windows 专有属性，Linux 上访问会抛 AttributeError
                    if getattr(e, 'winerror', None) == 10038:  # 10038: socket 已被关闭
                        logger.log_debug(f"挂载点 {mount} socket已被关闭，停止接收数据", 'ntrip')
                    else:
                        logger.log_error(f"挂载点 {mount} socket错误: {e}", 'ntrip')
                    break
        
        except Exception as e:
            logger.log_error(f"接收RTCM数据异常: {e}", exc_info=True)
        finally:
            # 记住本次连接对应的缓冲区对象：1.5 秒延迟清理期间源站可能已经重连，
            # 若仍按名字直接 remove，就会把"新连接"的缓冲区和在线记录一起删掉
            # （表现为：源站重连后管理页显示离线、订阅端数据断流）。
            try:
                dead_buffer = forwarder.get_forwarder().mount_buffers.get(mount)
            except Exception:
                dead_buffer = None
            # 同上：接管判定要用"本次连接自己的 socket"做身份校验
            dead_socket = self.client_socket

            def delayed_cleanup():
                """延迟清理函数（只清理本次连接遗留的状态）"""
                try:
                    current = forwarder.get_forwarder().mount_buffers.get(mount)
                    if current is not None and current is dead_buffer:
                        forwarder.remove_mount_buffer(mount)
                    else:
                        log_debug(f"挂载点 {mount} 已被新连接接管，跳过缓冲区清理")
                except Exception as e:
                    logger.log_warning(f"清理转发器缓冲区失败: {e}", 'ntrip')

                try:
                    # 源站已重连时不能删掉新连接的在线记录：
                    # 按名判在线有窗口（记录刚被同 IP 重连接管），
                    # owner=本次连接的 socket 才是精确判据
                    connection.get_connection_manager().remove_mount_connection(
                        mount, '源站断开', owner=dead_socket)
                except Exception as e:
                    log_warning(f"清理挂载点连接失败: {e}")
                

                logger.log_mount_operation('disconnected', mount)
                # 改为debug级别，避免频繁日志
                log_debug(f"挂载点 {mount} 延迟清理完成")
            
            # 记录断开事件，改为warning级别以确保重要信息被记录
            log_warning(f"挂载点 {mount} 连接断开，将在1.5秒后清理数据")
            

            cleanup_timer = threading.Timer(1.5, delayed_cleanup)
            cleanup_timer.daemon = True  # 设置为守护线程
            cleanup_timer.start()
            

            self._cleanup()
    
    def _start_gga_reader(self, holder):
        """GGA 采集：独立读线程 + select，真 recv 消费字节。

        不能复用 _keep_connection_alive() 里的 MSG_PEEK —— 它只 peek 不消费，
        同一条 GGA 会被反复解析；也不能消费后不交给解析器。
        非 GGA 数据立即丢弃，不滞留缓冲、不影响连接存活。
        """
        import select
        from . import external_caster

        mgr = external_caster.get_manager()
        sock = self.client_socket
        mount = self.mount

        def reader():
            while not SHUTDOWN_EVENT.is_set():
                try:
                    readable, _, _ = select.select([sock], [], [], 1.0)
                    if not readable:
                        continue
                    data = sock.recv(4096)
                except (OSError, ValueError):
                    break
                if not data:
                    break
                mgr.feed_gga(mount, holder, data)

        t = threading.Thread(target=reader, name=f'ntrip-gga-{holder}', daemon=True)
        t.start()

    def _release_external(self):
        """幂等释放外部 relay 引用（正常断开、异常早退都要调用）"""
        if not getattr(self, '_ext_acquired', False):
            return
        self._ext_acquired = False
        try:
            from . import external_caster
            external_caster.get_manager().release(
                self.mount, f'ntrip:{self.connection_id}')
        except Exception as e:
            log_warning(f'释放外部 relay 失败: {e}', 'ntrip')

    def _keep_connection_alive(self):
        """保持下载连接活跃

        除了检查 SO_ERROR，还要用 MSG_PEEK 探测对端是否已关闭：
        客户端正常断开（FIN）不会触发 SO_ERROR，而 socket 在 add_client 里已设为
        非阻塞，此时 recv 会立刻返回 b''。没有这一步时，只要挂载点段时间没有数据
        下发，发送线程就不会发现连接已死，一条僵尸连接会一直占着一个工作线程。
        """
        try:
            # 用 Event.wait 代替 sleep：关闭时能被立即唤醒，不再白等 5 秒
            while not SHUTDOWN_EVENT.wait(5):
                
                if hasattr(self, 'client_info') and self.client_info:
                    
                    try:
                        
                        self.client_socket.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                    except (OSError, AttributeError):
                        break

                    # 非阻塞 peek：b'' 表示对端已关闭；BlockingIOError 表示暂无数据（正常）
                    try:
                        if self.client_socket.recv(1, socket.MSG_PEEK) == b'':
                            log_debug(f"下载连接已被对端关闭: {self.client_address}", 'ntrip')
                            break
                    except (BlockingIOError, InterruptedError):
                        pass
                    except (ConnectionResetError, ConnectionAbortedError, OSError):
                        break
                else:
                    break
        except:
            
            pass
        finally:
            self._release_external()
            if hasattr(self, 'client_info') and self.client_info:
                # remove_client 是幂等的，会返回本次是否真的移除了客户端。
                # forwarder.remove_client 内部也会写一条 disconnect 日志，
                # 这里只在"确实还在、由本次移除"时再记一条协议层日志会重复，
                # 所以只走 forwarder 那一条（规格书 §2.1：一次断开只记一条）。
                removed = forwarder.remove_client(self.client_info)
                if removed:
                    log_debug(f"下载连接已结束: 用户 {self.username} "
                              f"挂载点 {self.mount} 客户端 {self.client_address[0]}", 'ntrip')
    
    def _send_mount_list(self):
        """发送挂载点列表（字节构造见 ntrip_response.sourcetable）。"""
        try:
            content = ntrip_registrar.build_sourcetable_content()
            _write_socket(self.client_socket,
                ntrip_response.sourcetable(self.ntrip_version, content))
            log_debug(f"发送挂载点列表到 {self.client_address}")
        except Exception as e:
            log_error(f"发送挂载点列表异常: {e}", exc_info=True)

    def send_auth_challenge(self, message="Authentication required"):
        """发送认证挑战（只声明 Basic）。"""
        _write_socket(self.client_socket, ntrip_response.auth_challenge(
            self.ntrip_version, message,
            protocol_type=getattr(self, 'protocol_type', 'ntrip2_0'),
            session_id=id(self)))

    def send_error_response(self, code, message):
        """发送错误响应"""
        _write_socket(self.client_socket, ntrip_response.error_response(
            self.ntrip_version, code, message,
            protocol_type=getattr(self, 'protocol_type', 'ntrip2_0'),
            session_id=id(self)))

    def _send_response(self, status_line, content_type=None, content=None,
                       additional_headers=None):
        """发送标准化 HTTP/RTSP 响应（薄包装）。"""
        _write_socket(self.client_socket, ntrip_response.http_response(
            status_line, content_type=content_type, content=content,
            additional_headers=additional_headers,
            protocol_type=getattr(self, 'protocol_type', 'ntrip2_0'),
            ntrip_version=self.ntrip_version, session_id=id(self)))

    def _cleanup(self):
        """清理资源"""
        try:
            # print(f"\n>>> 连接清理开始 - IP: {self.client_address[0]}, 时间: {datetime.now().strftime('%H:%M:%S.%f')[:-3]}")

            if hasattr(self, 'username') and hasattr(self, 'mount'):
                if hasattr(self, 'client_info') and self.client_info:  # 下载连接
                    # 统一交给 forwarder 清理（幂等），内部按 connection_id 精确移除计数
                    forwarder.remove_client(self.client_info)
                    self.client_info = None
                else:  # 上传连接
                    # 只有真正成功建立的挂载点连接才在断开时移除
                    if hasattr(self, 'mount_connection_established') and self.mount_connection_established:
                        # print(f">>> 移除挂载点连接 - 挂载点: {self.mount}")
                        # owner：同 IP 重连时新会话的在线记录不能被本次清理摘掉
                        connection.remove_mount_connection(
                            self.mount, owner=self.client_socket)
                    else:
                        # print(f">>> 跳过移除挂载点连接 - 挂载点: {self.mount} (连接未成功建立)")
                        pass
            else:
                # print(f">>> 跳过连接移除 - username存在: {hasattr(self, 'username')}, mount存在: {hasattr(self, 'mount')}") 
                pass
            
            self.client_socket.close()
            # print(f">>> 连接清理完成 - IP: {self.client_address[0]}")
        except Exception as e:
            logger.log_error(f"清理资源时出错: {e}", exc_info=True)

class NTRIPCaster:
    """NTRIP Caster服务器 - 使用线程池处理高并发连接"""

    # 见 EpollNTRIPCaster.io_mode：实现自证，不信配置。
    io_mode = 'thread'

    def __init__(self, db_manager):
        self.server_socket = None
        self.running = False
        self.db_manager = db_manager

        self.thread_pool = None
        self.connection_queue = Queue(maxsize=CONNECTION_QUEUE_SIZE)
        self.active_connections = 0
        self.connection_lock = threading.Lock()
        # 正在处理中的客户端 socket 集合，关闭时用于强制打断阻塞的 recv/send
        self.active_sockets = set()
        self.active_sockets_lock = threading.Lock()

        self.total_connections = 0
        self.rejected_connections = 0
        # accept 层资源错误（EMFILE/ENFILE/ENOBUFS/ENOMEM）累计次数。
        # 与 rejected_connections 分开：后者是业务主动拒绝，前者是系统资源
        # 耗尽——两者运维动作完全不同（加限流 vs 调 nofile）。
        self.accept_errors = 0
    
    def start(self):
        """启动NTRIP服务器"""
        try:
            
            self._start_ntrip_server()
            
            log_system_event(f'NTRIP服务器已启动，监听端口: {config.NTRIP_PORT}')
            
            self._main_loop()
        
        except Exception as e:
            log_error(f"启动NTRIP服务器失败: {e}", exc_info=True)
            self.stop()
    
    def _start_ntrip_server(self):
        """启动NTRIP服务器"""
        SHUTDOWN_EVENT.clear()
        self.server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        # 监听地址跟随配置（NTRIP_HOST 来自 network.host），便于只在内网/本机暴露
        bind_host = getattr(config, 'NTRIP_HOST', '0.0.0.0') or '0.0.0.0'
        self.server_socket.bind((bind_host, config.NTRIP_PORT))
        self.server_socket.listen(MAX_CONNECTIONS)
        self.running = True
        
        self.thread_pool = ThreadPoolExecutor(
            max_workers=MAX_WORKERS,
            thread_name_prefix="NTRIP-Worker"
        )
        
        self._start_connection_handler()

        ntrip_urls = config.get_display_urls(config.NTRIP_PORT)
        if len(ntrip_urls) == 1:
            log_system_event(f'NTRIP服务器已启动，监听地址: {ntrip_urls[0]}')
        else:
            log_system_event('NTRIP服务器已启动，可通过以下地址访问:')
            for url in ntrip_urls:
                log_system_event(f'  - {url}')
        
        log_system_event(f'线程池大小: {MAX_WORKERS}, 连接队列大小: {CONNECTION_QUEUE_SIZE}')
    

    def _main_loop(self):
        """主循环，接受客户端连接"""
        while self.running:
            try:
                client_socket, client_address = self.server_socket.accept()
                
                # 检查连接数限制
                with self.connection_lock:
                    if self.active_connections >= MAX_CONNECTIONS:
                        log_warning(f"连接数已达上限 {MAX_CONNECTIONS}，拒绝连接 {client_address}")
                        client_socket.close()
                        self.rejected_connections += 1
                        continue

                try:
                    self.connection_queue.put((client_socket, client_address), timeout=1.0)
                    with self.connection_lock:
                        self.total_connections += 1
                    log_info(f"接受连接来自 {client_address}, 队列大小: {self.connection_queue.qsize()}, 活跃连接: {self.active_connections}")
                except Full:
                    log_warning(f"连接队列已满，拒绝连接 {client_address}")
                    client_socket.close()
                    self.rejected_connections += 1
            
            except socket.error as e:
                # EMFILE/ENFILE（fd 用尽）/ ENOBUFS / ENOMEM 属于**可恢复**的
                # 资源耗尽：绝对不能 break 掉 accept 循环，否则监听 socket 还
                # 在 ESTAB，进程却再也不 accept，表现就是「服务挂着但不接新连接」。
                # millipede 压测踩的就是这个坑（fd 1024 后静默超时）。这里退避
                # 后继续，并把错误计数暴露给监控。
                errno_ = getattr(e, 'errno', None)
                if errno_ in (errno.EMFILE, errno.ENFILE, errno.ENOBUFS, errno.ENOMEM):
                    self.accept_errors += 1
                    log_warning(f"接受连接资源耗尽(errno={errno_})，退避 0.5s 后重试: {e}")
                    time.sleep(0.5)
                    continue
                if self.running:
                    log_error(f"接受连接异常: {e}", exc_info=True)
                break
            except Exception as e:
                log_error(f"主循环异常: {e}", exc_info=True)
                break
    
    def _start_connection_handler(self):
        """启动连接处理器线程"""
        handler_thread = Thread(target=self._connection_handler, daemon=True)
        handler_thread.start()
        log_debug("连接处理器已启动")
    
    def _connection_handler(self):
        """连接处理器，从队列中取出连接并提交给线程池

        P0 假死修复（W0.4）：原实现里 `submit` 失败会把异常一路抛给外层
        `except Exception`，那一步既不关 socket、不计拒绝、也不退避，于是
        下一轮立刻从队列取到下一个连接再次失败，形成无 sleep 的纯自旋——
        表现就是「CPU 100%、新连接全部无响应、fd 只增不减」。线程池撞到
        OS 线程上限（`can't start new thread`）时必然复现。

        现在分三层兜住：①提交前用 active_connections 做工作线程余量预判，
        超了直接干净拒绝；②提交失败必须关 socket + 计拒绝；③失败后指数
        退避，彻底消除自旋。真正的根治仍是 epoll（每连接不再占一个线程）。
        """
        submit_backoff = 0.0
        while self.running:
            try:

                client_socket, client_address = self.connection_queue.get(timeout=1.0)

                # ① 工作线程余量预判：一个活跃连接固定占一个 worker，
                # 所以 active_connections 就是线程占用量。等于上限时再提交
                # 只会排队或抛 can't start new thread，不如提前干净拒绝。
                with self.connection_lock:
                    at_worker_limit = self.active_connections >= MAX_WORKERS
                    if not at_worker_limit:
                        # 先计数再提交：原来 submit 之后才 +=1，短连接可能在线程池里
                        # 已经跑完并执行了 -=1，计数器就永久漂到负数（在线数越跑越少）
                        self.active_connections += 1
                    else:
                        self.rejected_connections += 1

                if at_worker_limit:
                    log_warning(
                        f"工作线程已达上限 {MAX_WORKERS}，拒绝连接 {client_address}"
                        f"（活跃 {self.active_connections}）"
                    )
                    try:
                        client_socket.close()
                    except OSError:
                        pass
                    continue

                # ② 提交失败必须回收 socket 和计数，否则 fd/连接数双泄漏
                try:
                    self.thread_pool.submit(self._handle_client_connection, client_socket, client_address)
                except Exception as e:
                    with self.connection_lock:
                        self.active_connections -= 1
                        self.rejected_connections += 1
                    try:
                        client_socket.close()
                    except OSError:
                        pass
                    log_error(f"提交连接 {client_address} 到线程池失败，已拒绝: {e}")
                    # ③ 指数退避（20ms → 1s 封顶），避免线程创建失败时空转
                    submit_backoff = min(1.0, (submit_backoff or 0.02) * 2)
                    time.sleep(submit_backoff)
                    continue

                submit_backoff = 0.0
                log_info(f"连接 {client_address} 已提交给线程池处理")

            except Empty:

                submit_backoff = 0.0
                continue
            except Exception as e:
                log_error(f"连接处理器异常: {e}", exc_info=True)
                # 未知异常也不能裸转，否则同样会打满 CPU
                time.sleep(0.1)
    
    def _handle_client_connection(self, client_socket, client_address):
        """处理单个客户端连接"""
        with self.active_sockets_lock:
            self.active_sockets.add(client_socket)
        try:
            
            handler = NTRIPHandler(client_socket, client_address, self.db_manager)
            handler.handle_request()
        except Exception as e:
            log_error(f"处理客户端连接 {client_address} 时发生异常: {e}", exc_info=True)
        finally:
           
            with self.active_sockets_lock:
                self.active_sockets.discard(client_socket)
            
            with self.connection_lock:
                self.active_connections -= 1
            
            try:
                client_socket.close()
            except:
                pass
            
            log_info(f"客户端连接 {client_address} 处理完成，活跃连接: {self.active_connections}")
    
    def get_performance_stats(self):
        """获取性能统计信息"""
        with self.connection_lock:
            return {
                'active_connections': self.active_connections,
                'total_connections': self.total_connections,
                'rejected_connections': self.rejected_connections,
                'accept_errors': self.accept_errors,
                'queue_size': self.connection_queue.qsize(),
                'max_connections': MAX_CONNECTIONS,
                'max_workers': MAX_WORKERS,
                'connection_queue_size': CONNECTION_QUEUE_SIZE
            }
    
    def stop(self):
        """停止NTRIP服务器"""
        log_system_event('正在关闭NTRIP服务器')
        
        self.running = False
        # 置位全局停止事件：让下载保活循环、上传接收循环立即退出
        SHUTDOWN_EVENT.set()
        
        if self.server_socket:
            try:
                self.server_socket.close()
            except:
                pass
        
        # 先关闭已建立的客户端/源站 socket，否则 worker 会阻塞在 recv/send 上，
        # 后续 shutdown 必然等不到线程退出（原实现在这里永久卡死）
        try:
            forwarder.stop_forwarder()
        except Exception as e:
            log_error(f'停止数据转发器时出错: {e}')
        
        # 强制打断仍在 recv 的 worker（例如请求头还没发完的客户端）
        with self.active_sockets_lock:
            pending_sockets = list(self.active_sockets)
        for sock in pending_sockets:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
        
        if self.thread_pool:
            logger.log_system_event("正在关闭线程池...")
            
            self.thread_pool.shutdown(wait=False)
            
            # 带超时的兜底等待，避免任何残留线程把进程卡死
            timeout = float(getattr(config, 'SHUTDOWN_TIMEOUT', 10))
            deadline = time.time() + timeout
            while time.time() < deadline:
                alive = [t for t in list(getattr(self.thread_pool, '_threads', []))
                         if t is not None and t.is_alive()]
                if not alive:
                    break
                time.sleep(0.2)
            else:
                log_warning(f"线程池仍有 {timeout:.0f}s 内未退出的线程，强制继续关闭")
            log_system_event("线程池已关闭")
        
        while not self.connection_queue.empty():
            try:
                client_socket, client_address = self.connection_queue.get_nowait()
                client_socket.close()
                log_debug(f"清理队列中的连接: {client_address}")
            except Empty:
                break
            except Exception as e:
                log_error(f"清理连接队列时发生异常: {e}", exc_info=True)
        
        
        log_system_event(f'NTRIP服务器已停止 - 总连接数: {self.total_connections}, 拒绝连接数: {self.rejected_connections}')
        log_system_event('NTRIP服务器已关闭')

