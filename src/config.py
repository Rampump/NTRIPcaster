#!/usr/bin/env python3
"""
config.py - 配置文件
从config.ini文件读取NTRIP Caster的所有配置参数
"""

import os
import sys
import socket
import secrets
import configparser
from pathlib import Path
from typing import List, Tuple

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

CONFIG_FILE = os.environ.get('NTRIP_CONFIG_FILE', os.path.join(_PROJECT_ROOT, 'config.ini'))
EXAMPLE_CONFIG_FILE = os.path.join(_PROJECT_ROOT, 'config.ini.example')

config = configparser.ConfigParser()

if os.path.exists(CONFIG_FILE):
    print(f"加载配置文件: {CONFIG_FILE}")
    config.read(CONFIG_FILE, encoding='utf-8')
elif os.path.exists(EXAMPLE_CONFIG_FILE):
    # config.ini 属于本地部署配置（含密钥/数据库路径），不再纳入版本库；
    # 缺失时回退到 config.ini.example，保证首次运行可用。
    print(f"未找到 {CONFIG_FILE}，回退使用示例配置 {EXAMPLE_CONFIG_FILE}（请复制为 config.ini 后按需修改）")
    CONFIG_FILE = EXAMPLE_CONFIG_FILE
    config.read(CONFIG_FILE, encoding='utf-8')
else:
    raise FileNotFoundError(f"配置文件 {CONFIG_FILE} 不存在")

def get_config_value(section, key, fallback=None, value_type=str):
    """获取配置值并转换类型"""
    try:
        if value_type == bool:
            return config.getboolean(section, key, fallback=fallback)
        elif value_type == int:
            return config.getint(section, key, fallback=fallback)
        elif value_type == float:
            return config.getfloat(section, key, fallback=fallback)
        elif value_type == list:
            value = config.get(section, key, fallback='')
            return [item.strip() for item in value.split(',') if item.strip()] if value else fallback or []
        else:
            return config.get(section, key, fallback=fallback)
    except (configparser.NoSectionError, configparser.NoOptionError):
        return fallback

def _env_flag(name):
    """环境变量布尔开关：1/true/yes/on 视为开启；未设置或其它值视为未开启。"""
    return os.environ.get(name, '').strip().lower() in ('1', 'true', 'yes', 'on')


def _env_flag_or_none(name):
    """三态环境变量开关：未设置返回 None，显式 true/false 返回 bool。

    现有 DEMO_MODE/PUBLIC_ACCESS 用 `_env_flag() or ini值`，环境变量设为 false
    时无法关闭 ini 里的 true —— 测试服务器「后端开启、前端隐藏」的场景做不到，
    所以外部 caster 开关必须用这个三态版本。
    """
    raw = os.environ.get(name, '').strip().lower()
    return None if not raw else (raw in ('1', 'true', 'yes', 'on'))


def _bool_setting(env_name, section, key, default):
    v = _env_flag_or_none(env_name)
    return v if v is not None else get_config_value(section, key, default, bool)


def _env_float(name):
    raw = os.environ.get(name, '').strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _env_str(name):
    raw = os.environ.get(name, '').strip()
    return raw or None


def _env_int(name):
    """环境变量整数；未设置或非法值返回 None，由调用方回退到配置文件/默认值。"""
    raw = os.environ.get(name, '').strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


# ==================== 版本号：全项目唯一事实源 ====================
# 版本号只在根目录的 VERSION 文件里维护（单行，如 "2.3.1"）。
# 代码、示例配置、compose、Dockerfile、部署脚本、文档里的版本号都是派生副本，
# 由 scripts/sync_version.py 自动刷新：改完 VERSION 后执行
#     python3 scripts/sync_version.py
# 全项目即自动对齐，不需要再去各处手改。
#
# 运行期取值优先级：VERSION 文件 > 环境变量 APP_VERSION > config.ini [app] version
#   - 以 VERSION 为准：config.ini 里的 version 只是老部署的兼容兜底，
#     不允许反向覆盖真实版本，否则升级后会出现「配置说旧版、代码是新版」的错位。
VERSION_FILE = os.path.join(_PROJECT_ROOT, 'VERSION')


def _read_version() -> str:
    """读取版本号：VERSION 文件 → 环境变量 → config.ini → 兜底。"""
    try:
        with open(VERSION_FILE, encoding='utf-8') as f:
            for line in f:
                v = line.strip()
                if v and not v.startswith('#'):
                    return v
    except OSError:
        pass

    env_version = os.environ.get('APP_VERSION', '').strip()
    if env_version:
        return env_version

    return get_config_value('app', 'version', '0.0.0')


# ==================== 基本配置 ====================

# 基本应用信息
APP_NAME = get_config_value('app', 'name', '2RTK Ntrip Caster')
APP_VERSION = _read_version()
APP_DESCRIPTION = get_config_value('app', 'description', 'Ntrip Caster')
APP_AUTHOR = get_config_value('app', 'author', '2rtk')
APP_CONTACT = get_config_value('app', 'contact', 'i@jia.im')
APP_WEBSITE = get_config_value('app', 'website', 'https://2rtk.com')


VERSION = APP_VERSION


DEBUG = get_config_value('development', 'debug_mode', False, bool)

# ==================== CASTER配置 ====================

# NTRIP Caster地理位置信息
CASTER_COUNTRY = get_config_value('caster', 'country', 'CHN')
CASTER_LATITUDE = get_config_value('caster', 'latitude', 25.20341154, float)
CASTER_LONGITUDE = get_config_value('caster', 'longitude', 110.277492, float)

# ==================== 网络配置 ====================

def get_private_ips() -> List[Tuple[str, str]]:
    """获取所有内网IP地址（仅检测实际可用的IP，不强制添加回环地址）"""
    private_ips = []
    
    try:
       
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            primary_ip = s.getsockname()[0]
            private_ips.append(("Primary", primary_ip))
    except Exception:
        pass
    
    
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None):
            family, socktype, proto, canonname, sockaddr = info
            if family == socket.AF_INET:
                ip = sockaddr[0]
                if (ip.startswith('192.168.') or 
                    ip.startswith('10.') or 
                    ip.startswith('172.') or 
                    ip == '127.0.0.1'):
                    if ip not in [addr[1] for addr in private_ips]:
                        interface_name = f"Interface-{len(private_ips)+1}"
                        if ip == '127.0.0.1':
                            interface_name = "Loopback"
                        elif ip.startswith('192.168.'):
                            interface_name = "LAN"
                        private_ips.append((interface_name, ip))
    except Exception:
        pass
    
    return private_ips

def get_display_urls(port: int) -> List[str]:
    """获取用于显示的所有可访问URL"""
    urls = []
    
    listen_host = get_config_value('network', 'host', '0.0.0.0')
    
    if listen_host == '0.0.0.0':
        
        for interface_name, ip in get_private_ips():
            urls.append(f"http://{ip}:{port}")
    else:
        
        urls.append(f"http://{listen_host}:{port}")
    
    return urls

# 网络配置
# 监听地址以 config.ini [network] host 为准；环境变量 NTRIP_HOST / WEB_HOST 可分别覆盖，
# 容器部署或多网卡机器上不必再去改挂载进去的配置文件（.env.example 里承诺的就是这个行为）。
_CFG_HOST = get_config_value('network', 'host', '0.0.0.0')
_ENV_NTRIP_HOST = (os.environ.get('NTRIP_HOST') or '').strip()
_ENV_WEB_HOST = (os.environ.get('WEB_HOST') or '').strip()

HOST = _ENV_NTRIP_HOST or _CFG_HOST


NTRIP_HOST = _ENV_NTRIP_HOST or _CFG_HOST
NTRIP_PORT = get_config_value('ntrip', 'port', 2101, int)  # NTRIP服务端口

WEB_HOST = _ENV_WEB_HOST or _CFG_HOST  # Web服务监听地址
WEB_PORT = get_config_value('web', 'port', 5757, int)      # Web服务端口
# Web 管理界面总开关。纯转发部署（边缘节点 / 压测环境）可置 false：
# 进程不再导入 Flask/SocketIO/psutil 的 Web 栈，空载内存与启动时间都会下降。
# 不影响 NTRIP 数据面与数据库。
WEB_ENABLED = _bool_setting('WEB_ENABLED', 'web', 'enabled', True)

# 最大连接数
MAX_CONNECTIONS = get_config_value('network', 'max_connections', 20000, int)

# 单 IP 并发连接上限（0 = 不限制）。
# 用途：auth_mode=upload_only 时下载端所有连接共用一个匿名占位用户名，
# "按用户限流"失去意义，此时用本项做 IP 维度的保护。
# full 模式下本项不生效（仍按用户限流）。
_ENV_MAX_CONN_PER_IP = _env_int('NTRIP_MAX_CONNECTIONS_PER_IP')
MAX_CONNECTIONS_PER_IP = (
    _ENV_MAX_CONN_PER_IP if _ENV_MAX_CONN_PER_IP is not None
    else get_config_value('network', 'max_connections_per_ip', 0, int)
)

# 缓冲区大小
BUFFER_SIZE = get_config_value('network', 'buffer_size', 81920, int)      # 80KB
MAX_BUFFER_SIZE = get_config_value('network', 'max_buffer_size', 655360, int) # 640KB

# ==================== 数据库配置 ====================

# 环境变量优先于配置文件：容器部署时数据/日志必须落在持久卷内
DATABASE_PATH = os.environ.get('DATABASE_PATH') or get_config_value('database', 'path', '2rtk.db')
DB_POOL_SIZE = get_config_value('database', 'pool_size', 10, int)
DB_TIMEOUT = get_config_value('database', 'timeout', 30, int)

# ==================== 日志配置 ====================

LOG_DIR = os.environ.get('LOG_DIR') or get_config_value('logging', 'log_dir', 'logs')
LOG_FILES = {
    'main': get_config_value('logging', 'main_log_file', 'main.log'),
    'ntrip': get_config_value('logging', 'ntrip_log_file', 'ntrip.log'), 
    'errors': get_config_value('logging', 'error_log_file', 'errors.log')
}

# 日志级别：环境变量 LOG_LEVEL 优先（容器 / systemd 里改级别不用动配置文件）
LOG_LEVEL = (
    (os.environ.get('LOG_LEVEL') or '').strip().upper()
    or get_config_value('logging', 'log_level', "WARNING")
)

LOG_FORMAT = get_config_value('logging', 'log_format', '%(asctime)s - %(name)s - %(levelname)s - %(message)s')

LOG_MAX_SIZE = get_config_value('logging', 'max_log_size', 10 * 1024 * 1024, int)  # 10MB

LOG_BACKUP_COUNT = get_config_value('logging', 'backup_count', 5, int)  # 保留5个备份文件

LOG_FREQUENT_STATUS = get_config_value('logging', 'log_frequent_status', False, bool)

# Flask密钥（生产环境请通过 config.ini / SECRET_KEY 环境变量提供；
# 若仍是仓库里的示例值，则自动生成随机密钥并存盘，避免所有人都用同一把会话密钥）
_INSECURE_SECRET_KEYS = {
    '',
    'your-secret-key-change-this',
    'your-secret-key-change-this-in-production',
    '8f4a9c2e7d1b6f3a5e8d7c9b2a4f6e3d5c8b7a9f2e4d6c8b3a5f7e9d1c2b4a6',
}

# 密钥是否可跨重启保持稳定。外部 caster 的账号/上游密码用 Fernet 加密，
# 密钥若因 DATA_DIR 不可写而每次启动随机生成，存库密文将永远解不开 ——
# 外部功能启用时会在 external_caster 初始化阶段 fail-fast。
SECRET_KEY_PERSISTENT = True


def _load_or_create_secret_key(configured_key):
    """载入持久化的随机会话密钥；不存在则生成"""
    global SECRET_KEY_PERSISTENT
    if configured_key and configured_key not in _INSECURE_SECRET_KEYS:
        return configured_key

    key_dir = os.environ.get('DATA_DIR') or os.path.join(_PROJECT_ROOT, 'data')
    key_file = Path(key_dir) / '.secret_key'
    try:
        if key_file.exists():
            existing = key_file.read_text(encoding='utf-8').strip()
            if existing and existing not in _INSECURE_SECRET_KEYS:
                return existing
        new_key = secrets.token_hex(32)
        key_file.parent.mkdir(parents=True, exist_ok=True)
        key_file.write_text(new_key, encoding='utf-8')
        try:
            os.chmod(key_file, 0o600)
        except OSError:
            pass
        print(f"已自动生成会话密钥并保存到 {key_file}（建议在 config.ini 中显式配置 secret_key）")
        return new_key
    except Exception as exc:
        # 落盘失败时退化为进程内随机密钥：重启后会话失效，但不会使用弱密钥。
        # 标记不稳定，供外部 caster 的密文存储做 fail-fast。
        SECRET_KEY_PERSISTENT = False
        print(f"警告: 无法保存会话密钥({exc})，将使用进程内随机密钥，重启后需重新登录")
        return secrets.token_hex(32)


SECRET_KEY = _load_or_create_secret_key(
    os.environ.get('SECRET_KEY') or get_config_value('security', 'secret_key', '')
)
FLASK_SECRET_KEY = SECRET_KEY  # Flask应用密钥

# 密码哈希配置
PASSWORD_HASH_ROUNDS = get_config_value('security', 'password_hash_rounds', 3, int)
SESSION_TIMEOUT = get_config_value('security', 'session_timeout', 3600, int)  # 1小时

# 登录防爆破与会话安全
LOGIN_MAX_ATTEMPTS = get_config_value('security', 'login_max_attempts', 5, int)
LOGIN_LOCKOUT_SECONDS = get_config_value('security', 'login_lockout_seconds', 300, int)
# HTTPS 部署时应置 True，浏览器只在 HTTPS 下回传会话 Cookie
SESSION_COOKIE_SECURE = get_config_value('security', 'session_cookie_secure', False, bool)
# 仅在确实位于可信反向代理（Nginx）之后时启用，否则客户端可伪造 X-Forwarded-For
TRUST_PROXY_HEADERS = get_config_value('security', 'trust_proxy_headers', False, bool)

# 演示模式总开关：开启后，登录后台的人只能「新增用户 / 新增挂载点 / 启停自己的解析」，
# 改、删、改管理员密码、重启服务等写操作一律 403（后端拦截，不依赖前端藏按钮）。
# 环境变量 DEMO_MODE=1 可覆盖配置文件，方便 Docker 部署时不用改挂载的 config.ini。
DEMO_MODE = (
    _env_flag('DEMO_MODE')
    or get_config_value('security', 'demo_mode', False, bool)
)

# 默认管理员账户
DEFAULT_ADMIN = {
    'username': get_config_value('admin', 'username', 'admin'),
    'password': get_config_value('admin', 'password', 'admin123')
}

# ==================== NTRIP协议配置 ====================


SUPPORTED_NTRIP_VERSIONS = get_config_value('ntrip', 'supported_versions', ['1.0', '2.0'], list)

DEFAULT_NTRIP_VERSION = get_config_value('ntrip', 'default_version', '1.0')
MAX_USER_CONNECTIONS_PER_MOUNT = get_config_value('ntrip', 'max_user_connections_per_mount', 3000, int)
MAX_USERS_PER_MOUNT = get_config_value('ntrip', 'max_users_per_mount', 3000, int)  # 每个挂载点每个用户的最大连接数
MAX_CONNECTIONS_PER_USER = get_config_value('ntrip', 'max_connections_per_user', 3, int)  # 每个用户的最大连接数
# 取流是否校验"用户-挂载点绑定"：
#   False（默认，兼容旧行为）= 任一有效用户可拉取任意挂载点
#   True                      = 仅当挂载点未绑定或绑定到本人时才允许取流
DOWNLOAD_ENFORCE_USER_BINDING = get_config_value('ntrip', 'download_enforce_user_binding', False, bool)

# —— 下载认证模式（实施计划 W0.2）——
# full        = 上传与下载都校验用户名/密码（默认，兼容旧行为）
# upload_only = 仅源站上传校验；下载端**不校验用户名密码**
#               （挂载点存在性、外部可用性、限流、记账、踢人全部照旧，
#                 跳过的只有密码验证这一步）
# 安全语义：upload_only 下任何能连到 NTRIP 端口的人都能拉取所有挂载点数据，
#          适用于内网 / 受控网络 / 公网差分数据开放服务，不适用于按用户计费鉴权。
_AUTH_MODE_RAW = (
    _env_str('NTRIP_AUTH_MODE')
    or get_config_value('ntrip', 'auth_mode', 'full')
    or 'full'
).strip().lower()
AUTH_MODE = _AUTH_MODE_RAW if _AUTH_MODE_RAW in ('full', 'upload_only') else 'full'

# upload_only 模式下下载连接的占位用户名（用于记账/展示/踢人，不查库、不做密码校验）
ANONYMOUS_DOWNLOAD_USERNAME = (
    _env_str('NTRIP_ANONYMOUS_DOWNLOAD_USERNAME')
    or get_config_value('ntrip', 'anonymous_download_username', 'anonymous')
    or 'anonymous'
)
MOUNT_TIMEOUT = get_config_value('ntrip', 'mount_timeout', 1800, int)  # 30分钟
# 源站断开后等待同 IP 重连的宽限期（秒）。期间挂载点保持在线，
# RingBuffer 与全部订阅者原样保留——源站重连对订阅端只表现为"短暂断流"，
# 不会触发订阅端重连。
#
# 这个值必须覆盖客户端"断开 → 重连"的间隔，否则宽限期先到期会踢光订阅者，
# 把一次源站重连放大成 N 个订阅者重连（现场实测：600+ 订阅同时变 404）。
#   * 硬件接收机直连：常在 1 秒内；
#   * 软件源站（2RTKserver 等）：首次约 2 秒，失败后按 2/5/15/30/60 退避；
#   * 客户端主动轮换（如每 30 分钟一次）：同样走这条路径。
# 默认 10 秒可覆盖首次重连与退避第一档（5 秒）。
MOUNT_RECONNECT_GRACE = get_config_value('ntrip', 'mount_reconnect_grace', 10.0, float)
CLIENT_TIMEOUT = get_config_value('ntrip', 'client_timeout', 300, int)  # 5分钟
CONNECTION_TIMEOUT = get_config_value('ntrip', 'connection_timeout', 1800, int)  # 连接超时时间 (秒)
# 比 CONNECTION_TIMEOUT 更早生效的"无数据"判据：差分数据站点正常情况下每 1~5 秒
# 就有一包；超过这么久既没发出去也没有活动，基本可以判定为幽灵连接。
# 置 0 表示只依赖 socket 探测 + CONNECTION_TIMEOUT。
CONNECTION_IDLE_PRUNE = get_config_value('ntrip', 'connection_idle_prune', 600, int)
# 连接记账巡检周期（秒）：清理幽灵 + 与转发器对账
CONNECTION_RECONCILE_INTERVAL = get_config_value('ntrip', 'connection_reconcile_interval', 60, int)

# ==================== TCP配置 ====================

# TCP Keep-Alive配置
TCP_KEEPALIVE = {
    'enabled': get_config_value('tcp', 'keepalive_enabled', True, bool),
    'idle': get_config_value('tcp', 'keepalive_idle', 60, int),      # 开始发送keep-alive探测前的空闲时间
    'interval': get_config_value('tcp', 'keepalive_interval', 10, int),  # keep-alive探测间隔
    'count': get_config_value('tcp', 'keepalive_count', 3, int)       # 最大keep-alive探测次数
}
SOCKET_TIMEOUT = get_config_value('tcp', 'socket_timeout', 120, int)

# ==================== 数据转发配置 ====================

# 环形缓冲区配置
RING_BUFFER_SIZE = get_config_value('data_forwarding', 'ring_buffer_size', 60, int)  # 保留最近多少秒的数据
# 硬上限：单挂载点最多缓存的数据块数，防止上游高频小包把内存打满
RING_BUFFER_MAX_CHUNKS = get_config_value('data_forwarding', 'ring_buffer_max_chunks', 3000, int)

BROADCAST_INTERVAL = get_config_value('data_forwarding', 'broadcast_interval', 0.01, float)  # 广播间隔 (秒)

DATA_SEND_TIMEOUT = get_config_value('data_forwarding', 'data_send_timeout', 5, int)  # 数据发送超时时间（秒）

# 每个客户端的待发队列上限（数据块数）。
# 客户端 TCP 窗口被打满时队列会积压，超过上限就直接丢弃积压、跳到最新数据，
# 避免"内存涨爆 + 延迟越拖越长"（实时差分数据过期即无用）。
CLIENT_SEND_QUEUE_SIZE = get_config_value('data_forwarding', 'client_send_queue_size', 200, int)

# 发送线程数。广播线程只负责切片入队，实际 sendall 由这组线程完成，
# 一个慢客户端最多占住其中一个线程，不再拖死广播轮次。
SENDER_THREADS = get_config_value('data_forwarding', 'sender_threads', 8, int)

# 单客户端应用层待发字节上限。
#
# 超过上限后不静默丢最老的 RTCM，而是明确断开该客户端；接收机重连后
# 从最新历元继续。32KB 对 1.4KB/帧约等于 22 帧，同时把理论应用内存上界
# 从 256KB/连接降到 32KB/连接。
CLIENT_PENDING_MAX_BYTES = get_config_value('data_forwarding', 'client_pending_max_bytes', 32768, int)

# 单客户端应用队列的最老数据年龄上限（毫秒）。0 = 不按年龄限制。
#
# ⚠️ 默认 0（不按年龄踢），原因见下——这个值一旦填错就是"高并发集体掉线"：
#
# 队列年龄量的是**源站帧的产生时刻**到现在的差值，不是客户端消费速度。
# 源站每 1000ms 才产出一帧时，数据进队列就已经 1 秒旧了；此时任何小于
# 帧间隔的阈值都会把**健康客户端**全部踢掉（12k 实测：字节积压最大才
# 3.4KB，远未超 32KB 上限，却因为 age > 阈值被踢了 9555 条）。
#
# 慢客户端判定交给字节预算（CLIENT_PENDING_MAX_BYTES）——那才是可靠信号：
# 它只看客户端自己的队列，不受源站帧率影响。
#
# 需要"禁止发送陈旧历元"时再显式开启，且取值必须**大于源站帧间隔**，
# 并额外留出扇出轮次的余量（1Hz 源站建议 ≥5000）。
_pending_age_env = _env_int('NTRIP_CLIENT_PENDING_MAX_AGE_MS')
CLIENT_PENDING_MAX_AGE_MS = max(
    0, int(_pending_age_env if _pending_age_env is not None
           else get_config_value('data_forwarding',
                                 'client_pending_max_age_ms', 0, int)))

CLIENT_HEALTH_CHECK_INTERVAL = get_config_value('data_forwarding', 'client_health_check_interval', 120, int)  # 客户端健康检查间隔（秒）

# ==================== RTCM解析 ====================

# RTCM解析间隔（秒）
RTCM_PARSE_INTERVAL = get_config_value('rtcm', 'parse_interval', 5, int)

# RTCM缓冲区大小
RTCM_BUFFER_SIZE = get_config_value('rtcm', 'buffer_size', 1000, int)

# RTCM数据解析时长（秒）- 用于修正STR表
RTCM_PARSE_DURATION = get_config_value('rtcm', 'parse_duration', 30, int)

# RTCM消息类型描述字典
RTCM_MESSAGE_DESCRIPTIONS = {
    1001: "L1-Only GPS RTK Observables",
    1002: "Extended L1-Only GPS RTK Observables", 
    1003: "L1&L2 GPS RTK Observables",
    1004: "Extended L1&L2 GPS RTK Observables",
    1005: "Stationary RTK Reference Station ARP",
    1006: "Stationary RTK Reference Station ARP with Antenna Height",
    1007: "Antenna Descriptor",
    1008: "Antenna Descriptor & Serial Number",
    1009: "L1-Only GLONASS RTK Observables",
    1010: "Extended L1-Only GLONASS RTK Observables",
    1011: "L1&L2 GLONASS RTK Observables",
    1012: "Extended L1&L2 GLONASS RTK Observables",
    1013: "System Parameters",
    1019: "GPS Ephemerides",
    1020: "GLONASS Ephemerides",
    1033: "Receiver and Antenna Descriptors",
    1074: "GPS MSM4",
    1075: "GPS MSM5",
    1077: "GPS MSM7",
    1084: "GLONASS MSM4",
    1085: "GLONASS MSM5",
    1087: "GLONASS MSM7",
    1094: "Galileo MSM4",
    1095: "Galileo MSM5",
    1097: "Galileo MSM7",
    1124: "BeiDou MSM4",
    1125: "BeiDou MSM5",
    1127: "BeiDou MSM7"
}

# ==================== Web界面配置 ====================

# WebSocket配置
WEBSOCKET_CONFIG = {
    # 'cors_allowed_origins': get_config_value('websocket', 'cors_allowed_origins', '*'),  # 已移除CORS功能
    'ping_timeout': get_config_value('websocket', 'ping_timeout', 120, int),
    'ping_interval': get_config_value('websocket', 'ping_interval', 15, int)
}
WEBSOCKET_ENABLED = get_config_value('websocket', 'enabled', True, bool)

# 实时数据推送间隔 (秒)
REALTIME_PUSH_INTERVAL = get_config_value('web', 'realtime_push_interval', 3, int)


PAGE_REFRESH_INTERVAL = get_config_value('web', 'page_refresh_interval', 30, int)

# 匿名公开访问：开启后未登录访客也能看「总览 / 实时数据」并自行发起解析，
# 走 /api/public/ 命名空间，敏感信息（用户明细、源站 IP、系统日志）仍然不下发。
# 默认关闭 —— 不开时行为与旧版完全一致（未登录一律跳登录页），
# 需要把数据页开放给所有人时再置 true。
# 环境变量 PUBLIC_ACCESS=true 可覆盖（容器部署不必改挂载的配置文件）。
PUBLIC_ACCESS = (
    _env_flag('PUBLIC_ACCESS')
    or get_config_value('web', 'public_access', False, bool)
)

# ==================== 外部 Caster 拉取与中继 ====================
# 所有开关默认保守值：总开关关闭时行为与旧版完全一致。
# 布尔项统一走 _bool_setting（环境变量三态覆盖 ini），数字项走 _env_int/_env_float。

def _ext_int(env_name, key, default):
    v = _env_int(env_name)
    return v if v is not None else get_config_value(
        'external_caster', key, default, int)


def _ext_bool(env_name, key, default):
    return _bool_setting(env_name, 'external_caster', key, default)


def _ext_float(env_name, key, default):
    v = _env_float(env_name)
    return v if v is not None else get_config_value(
        'external_caster', key, default, float)


# 总闸：后端功能开关；UI 开关独立控制前端入口（测试服 true/false）
EXTERNAL_CASTER_ENABLED = _ext_bool('EXTERNAL_CASTER_ENABLED', 'enabled', False)
EXTERNAL_CASTER_UI_ENABLED = _ext_bool('EXTERNAL_CASTER_UI_ENABLED', 'ui_enabled', False)

# STR 拉取：6h 常规周期 + 失败指数退避 + 按需刷新护栏（防上游按 IP 封禁）
EXTERNAL_STR_REFRESH = _ext_int('EXTERNAL_STR_REFRESH', 'str_refresh', 21600)
EXTERNAL_STR_BACKOFF_MAX = _ext_int('EXTERNAL_STR_BACKOFF_MAX', 'str_backoff_max', 86400)
EXTERNAL_STR_JITTER = _ext_float('EXTERNAL_STR_JITTER', 'str_jitter', 0.10)
EXTERNAL_STR_DEMAND_COOLDOWN = _ext_int(
    'EXTERNAL_STR_DEMAND_COOLDOWN', 'str_demand_cooldown', 900)
EXTERNAL_STR_NEGATIVE_TTL = _ext_int(
    'EXTERNAL_STR_NEGATIVE_TTL', 'str_negative_ttl', 600)

# 连接与 relay 资源
EXTERNAL_CONNECT_TIMEOUT = _ext_int('EXTERNAL_CONNECT_TIMEOUT', 'connect_timeout', 5)
EXTERNAL_READ_TIMEOUT = _ext_int('EXTERNAL_READ_TIMEOUT', 'read_timeout', 20)
EXTERNAL_MAX_RELAYS = _ext_int('EXTERNAL_MAX_RELAYS', 'max_relays', 8)
EXTERNAL_MAX_RELAYS_PER_SOURCE = _ext_int(
    'EXTERNAL_MAX_RELAYS_PER_SOURCE', 'max_relays_per_source', 4)
EXTERNAL_MAX_SUBSCRIBERS_PER_MOUNT = _ext_int(
    'EXTERNAL_MAX_SUBSCRIBERS_PER_MOUNT', 'max_subscribers_per_mount', 200)
EXTERNAL_RELAY_GRACE = _ext_int('EXTERNAL_RELAY_GRACE', 'relay_grace', 5)
EXTERNAL_RELAY_IDLE = _ext_int('EXTERNAL_RELAY_IDLE', 'relay_idle', 60)
EXTERNAL_MAX_STR_BYTES = _ext_int('EXTERNAL_MAX_STR_BYTES', 'max_str_bytes', 4 * 1024 * 1024)

# 账号池（每条外部源可配多个账号）
EXTERNAL_ACCOUNT_POOL = _ext_bool('EXTERNAL_ACCOUNT_POOL', 'account_pool', True)
EXTERNAL_ACCOUNT_LEASE_TTL = _ext_int(
    'EXTERNAL_ACCOUNT_LEASE_TTL', 'account_lease_ttl', 60)

# GGA 转发（默认关；开启后也不能用 MSG_PEEK 采样）
EXTERNAL_GGA_FORWARD = _ext_bool('EXTERNAL_GGA_FORWARD', 'gga_forward', False)
EXTERNAL_GGA_INTERVAL = _ext_int('EXTERNAL_GGA_INTERVAL', 'gga_interval', 1)
EXTERNAL_GGA_MAX_LINE = _ext_int('EXTERNAL_GGA_MAX_LINE', 'gga_max_line', 256)
EXTERNAL_GGA_RATE_LIMIT = _ext_int('EXTERNAL_GGA_RATE_LIMIT', 'gga_rate_limit', 10)
EXTERNAL_LOCATION_SHARE = _ext_bool('EXTERNAL_LOCATION_SHARE', 'location_share', False)
EXTERNAL_LOCATION_RADIUS_M = _ext_int(
    'EXTERNAL_LOCATION_RADIUS_M', 'location_radius_m', 30000)

# 出站 agent 标识池（与账号绑定，减少固定指纹被上游策略识别）
EXTERNAL_UA_POOL_ENABLED = _ext_bool('EXTERNAL_UA_POOL_ENABLED', 'ua_pool_enabled', True)
EXTERNAL_UA_PROFILE_FILE = (
    _env_str('EXTERNAL_UA_PROFILE_FILE')
    or get_config_value('external_caster', 'ua_profile_file',
                        os.path.join(_PROJECT_ROOT, 'src', 'data', 'ntrip_agent_profiles.json'))
)
EXTERNAL_UA_ROTATION = (
    _env_str('EXTERNAL_UA_ROTATION')
    or get_config_value('external_caster', 'ua_rotation', 'per_account')
)
EXTERNAL_UA_BLOCK_COOLDOWN = _ext_int(
    'EXTERNAL_UA_BLOCK_COOLDOWN', 'ua_block_cooldown', 3600)
EXTERNAL_UA_ALLOW_BROWSER = _ext_bool(
    'EXTERNAL_UA_ALLOW_BROWSER', 'ua_allow_browser', False)

# Web 端 RTCM 实时解析线程上限。
# MSM 解析是 CPU 密集型，单线程大约吃 10%~15% 单核；公网演示站多人同时切站时，
# 不做上限会直接把 CPU 打满。超限的新订阅返回 429。
# 以下四项均可用环境变量覆盖：MAX_WEB_PARSERS / PARSER_CLIENT_TTL /
# PARSER_GRACE_SECONDS / PARSER_IP_RATE。
_env_max_parsers = _env_int('MAX_WEB_PARSERS')
WEB_PARSER_LIMIT = (
    _env_max_parsers if _env_max_parsers is not None
    else get_config_value('web', 'max_web_parsers', 4, int)
)
# 客户端心跳超时（秒）：超过这个时间没收到 heartbeat 就视为访客已离开，自动退订
_env_parser_ttl = _env_int('PARSER_CLIENT_TTL')
WEB_PARSER_CLIENT_TTL = (
    _env_parser_ttl if _env_parser_ttl is not None
    else get_config_value('web', 'parser_client_ttl', 45, int)
)
# 订阅数归零后的宽限期（秒）：避免用户来回切站时反复销毁/重建解析线程
_env_parser_grace = _env_int('PARSER_GRACE_SECONDS')
WEB_PARSER_GRACE_SECONDS = (
    _env_parser_grace if _env_parser_grace is not None
    else get_config_value('web', 'parser_grace_seconds', 5, int)
)
# 单 IP 每分钟最多发起多少次解析启动（0 表示不限）
_env_parser_rate = _env_int('PARSER_IP_RATE')
WEB_PARSER_IP_RATE = (
    _env_parser_rate if _env_parser_rate is not None
    else get_config_value('web', 'parser_ip_rate_per_minute', 10, int)
)

# ==================== 预留 ====================
# 支付二维码URL
PAYMENT_QR_CODES = {
    'alipay': get_config_value('payment', 'alipay_qr_code', ''),
    'wechat': get_config_value('payment', 'wechat_qr_code', '')
}

ALIPAY_QR_URL = PAYMENT_QR_CODES['alipay']
WECHAT_QR_URL = PAYMENT_QR_CODES['wechat']

# 线程池配置
THREAD_POOL_SIZE = get_config_value('performance', 'thread_pool_size', 5000, int)
MAX_WORKERS = get_config_value('performance', 'max_workers', 5000, int)
CONNECTION_QUEUE_SIZE = get_config_value('performance', 'connection_queue_size', 5000, int)

MAX_MEMORY_USAGE = get_config_value('performance', 'max_memory_usage', 2048, int)

CPU_WARNING_THRESHOLD = get_config_value('performance', 'cpu_warning_threshold', 80, int)

MEMORY_WARNING_THRESHOLD = get_config_value('performance', 'memory_warning_threshold', 80, int)

# 优雅关闭时等待线程退出的最长秒数，超时后强制继续（避免 docker stop 被 SIGKILL）
SHUTDOWN_TIMEOUT = get_config_value('performance', 'shutdown_timeout', 10, int)


# ==================== 数据面 IO 模型（epoll 改造） ====================
# 默认值刻意是 thread：任何一次合入都必须保持"启动即等价旧行为"，
# 切 epoll 必须是显式动作（`NTRIP_IO_MODE=epoll/auto`），回退只需改一个环境变量。
# 设计要点：fd 单一所有权归 reactor、客户端只有一个写者（`Session.out_queue`）、
# 业务实现（鉴权/响应/注册）由两套 IO 模式共用，不按模式分叉。

def _resolve_io_mode():
    """解析数据面 IO 模型：epoll | thread | auto。

    非法值一律降级为 thread 而不是抛异常——配置写错不该让服务起不来。
    auto 在 Linux 上取 epoll、其余平台取 thread（Windows 无 epoll）。
    """
    raw = (_env_str('NTRIP_IO_MODE') or get_config_value('io', 'mode', 'thread')).strip().lower()
    if raw == 'auto':
        return 'epoll' if sys.platform.startswith('linux') else 'thread'
    if raw not in ('epoll', 'thread'):
        # 不能在这里打日志：config 被 logger 依赖，会循环导入。
        # 由 main.py 启动时比对原始值发现降级并告警。
        return 'thread'
    return raw


IO_MODE = _resolve_io_mode()
IO_MODE_RAW = (_env_str('NTRIP_IO_MODE')
               or get_config_value('io', 'mode', 'thread')).strip().lower()

# 一期固定 1：单 reactor 是本期架构前提，>1 需要 fd 分片与跨 reactor 投递，
# 不在本期范围（见设计 §2.1.2 A2）。
IO_REACTOR_THREADS = _env_int('NTRIP_REACTOR_THREADS') or get_config_value('io', 'reactor_threads', 1, int)

# 多进程分片数（**S1 已实现**：1 = 单进程；>1 = master + N 个 shard 进程）。
# 放在这里而不是 reactor_threads，是因为它约束的是**进程**数：
# 每 shard 一个进程、各自一个 reactor，跨 shard 靠帧总线广播。
# 注意：不能按 mount 亲和切分客户端——热点单挂载点会锁死在单核，等于没分片。
# 取 1 是永恒的安全阀：行为与改造前逐字节一致。
IO_SHARDS = max(1, _env_int('NTRIP_SHARDS')
                or get_config_value('io', 'shards', 1, int))

# 源站钉在哪个 shard（S1 只支持 0）。
#
# 为什么钉住而不是"谁接谁拥有"：源站与订阅者共用 2101 端口，`SO_REUSEPORT`
# 按四元组哈希，源站有 (N-1)/N 的概率落到别的 shard。让源站自己重试的代价
# 是它的退避表（2/4/12/22s）——一次落错就是十几秒的挂载点空白，订阅端全 404。
# 所以非 pin shard 读到 SOURCE 后把 fd（连同已读的握手前缀）用 SCM_RIGHTS
# 交给 pin shard，自己立刻释放。归属仲裁（跨 shard 接管）是 S2 的事。
IO_SOURCE_PIN = _env_int('NTRIP_SOURCE_PIN') or get_config_value('io', 'source_pin', 0, int)

# 源站预留名额（每 shard）。0 = 自动（min(16, max(2, 单shard上限//50))）。
#
# 为什么需要它：连接上限是**按 shard 平分**的，客户端把某一片占满之后，
# 落到这一片的源站连 accept 都过不去（源站在握手前和客户端无法区分）。
# 现场表现是"压测跑得好好的，接收机一重启挂载点就再也不上线"，然后全量
# 订阅变 404。预留名额让客户端只能用到 `上限 - 预留`，源站永远有位置。
IO_SOURCE_RESERVE = (_env_int('NTRIP_SOURCE_RESERVE')
                     or get_config_value('io', 'source_reserve', 0, int))

# 跨进程总线读缓冲（字节）。4MB ≈ 2,800 个 1.4KB 帧，够吸收一次 GC 抖动。
# 调小会在帧率突增时丢帧（`bus_drop`），而丢一帧 = 丢一个历元。
IO_BUS_RCVBUF = (_env_int('NTRIP_BUS_RCVBUF')
                 or get_config_value('io', 'bus_rcvbuf', 4194304, int))
# 总线单轮最多处理多少帧（防止一个很忙的总线把 reactor 卡住一轮）
IO_BUS_BATCH = (_env_int('NTRIP_BUS_BATCH')
                or get_config_value('io', 'bus_batch', 64, int))

# 分片下 master 多久拉一次"在线连接快照"（秒）。0 = 关闭。
#
# 分片后客户端散在各 shard 上，master 没有连接表，Web 的「在线用户明细」
# （每个账号的 IP / 挂载点 / 连接列表）只能靠 shard 回传。这里选**周期全量**
# 而不是增量事件：dgram 总线丢一帧，增量方案就是"这条连接永远在线"，
# 而全量只是这一轮不更新，5 秒后自动纠正。
#
# 代价：12,000 连接约 1.7MB/次 ≈ 340KB/s，master 侧 JSON 解码 1~2% 单核。
# 嫌贵就调大（面板更滞后）或设 0（面板只显示账号数）。
# 注意必须用 `is not None` 判断：0 是合法值，`or` 会把它吞成默认值。
_env_user_sync = _env_float('NTRIP_USER_SYNC_INTERVAL')
IO_USER_SYNC_INTERVAL = (_env_user_sync if _env_user_sync is not None
                         else get_config_value('io', 'user_sync_interval', 5.0, float))
if IO_USER_SYNC_INTERVAL is None:
    IO_USER_SYNC_INTERVAL = 5.0
IO_USER_SYNC_INTERVAL = max(0.0, float(IO_USER_SYNC_INTERVAL))

IO_EDGE_TRIGGERED = _bool_setting('NTRIP_EDGE_TRIGGERED', 'io', 'edge_triggered', False)
IO_SELECT_TIMEOUT = _env_float('NTRIP_SELECT_TIMEOUT') or get_config_value('io', 'select_timeout', 1.0, float)
IO_HANDSHAKE_TIMEOUT = _env_int('NTRIP_HANDSHAKE_TIMEOUT') or get_config_value('io', 'handshake_timeout', 10, int)
IO_SOURCE_IDLE_TIMEOUT = _env_int('NTRIP_SOURCE_IDLE_TIMEOUT') or get_config_value('io', 'source_idle_timeout', 600, int)
# 注意不是 300：CLIENT_TIMEOUT=300 是死配置且会误杀低频挂载点的正常客户端
IO_CLIENT_IDLE_TIMEOUT = _env_int('NTRIP_CLIENT_IDLE_TIMEOUT') or get_config_value('io', 'client_idle_timeout', 600, int)
IO_READ_BUFFER_MAX = _env_int('NTRIP_READ_BUFFER_MAX') or get_config_value('io', 'read_buffer_max', 163840, int)

# 每连接内核收发缓冲（字节）。0 = 用系统默认。
#
# 这是"794MB 撑 12,000 连接"的关键一项：Linux 默认 tcp_rmem 中间值 128KB，
# socket 缓冲是**内核态不可回收内存**，12,000 × 144KB ≈ 1.7GB，进程 RSS 里
# 完全看不出来，但 OOM killer 照样动手。订阅者只发一个 GET 头、之后纯下行，
# 接收缓冲保留 16KB 给源站突发，客户端发送缓冲用 8KB 控制内存。
IO_SOCKET_RCVBUF = (_env_int('NTRIP_SOCKET_RCVBUF')
                    or get_config_value('io', 'socket_rcvbuf', 16384, int))
IO_SOCKET_SNDBUF = (_env_int('NTRIP_SOCKET_SNDBUF')
                    or get_config_value('io', 'socket_sndbuf', 8192, int))
# 发送侧水位（与 CLIENT_PENDING_MAX_BYTES 统一到 32KB）：
# 超 high_water 的慢客户端明确断开；low_water 作为回落参考。
# 两层阈值必须一起调整，否则会出现“只丢数据、永不踢人”。
IO_WRITE_HIGH_WATER = (_env_int('NTRIP_WRITE_BUFFER_HIGH_WATER')
                       or get_config_value('io', 'write_buffer_high_water', 32768, int))
IO_WRITE_LOW_WATER = (_env_int('NTRIP_WRITE_BUFFER_LOW_WATER')
                      or get_config_value('io', 'write_buffer_low_water', 16384, int))
# 慢客户端兜底宽限期：正常写路径在积压超过 high_water 时立即断开；
# 这个秒数只覆盖由其他路径写进队列、没有经过立即检查的会话。
IO_SLOW_CLIENT_GRACE = (_env_int('NTRIP_SLOW_CLIENT_GRACE')
                        or get_config_value('io', 'slow_client_grace', 10, int))
# 兜底扇出周期（秒）：事件驱动路径之外的最后一道保险，防止尾部永久滞留
IO_FANOUT_SWEEP_INTERVAL = (_env_float('NTRIP_FANOUT_SWEEP_INTERVAL')
                            or get_config_value('io', 'fanout_sweep_interval', 0.1, float))
# 发送字节记账的汇总周期（秒）。不要压到 1s：update_user_activity 目前是
# 线性扫描，W5.4 给它加字典索引后才允许提高频率。
# 发送字节记账汇总周期（秒）。1s 的前提是 update_user_activity 已是 O(1)
# （W5.4 加了 connection_id 索引）；没索引时 1Hz × 12k = O(n²)，千万别调小。
IO_STATS_INTERVAL = (_env_int('NTRIP_STATS_INTERVAL')
                     or get_config_value('io', 'stats_interval', 1, int))
IO_AUTH_IN_THREADPOOL = _bool_setting('NTRIP_AUTH_IN_THREADPOOL', 'io', 'auth_in_threadpool', True)
# 匿名订阅的内联判定（epoll 专用快路径）。
#
# upload_only + 挂载点在线时，订阅的判定里一定不碰 SQLite，可以直接在 reactor
# 线程里做完，省掉 提交→worker→回投 的两次线程切换。`.20` 实测：12,000 条按
# 300/s 爬坡，走池子只能建成 7,500 条（其余 30s 超时），内联后 12,000 条全建成。
# 关掉它就退回"全部走池子"的旧行为（留给对照实验与问题定位）。
IO_AUTH_INLINE_ANON = _bool_setting('NTRIP_AUTH_INLINE_ANON', 'io',
                                    'auth_inline_anon', True)
# 认证池线程数。4 是实测够用的保守默认：
#   * upload_only 下认证只查内存缓存，单次 ~0.3ms，4 线程 ≈ 1.3 万次/s，
#     12k 客户端同时重连 1 秒内就能放行；
#   * full 模式要跑 PBKDF2 万轮（~3ms/次），需要更多线程，建议显式配 8。
# 上限受 G-B 的 Threads ≤ 15 约束：8 线程时实测总数 14，只剩 1 个余量，
# 后续任何新增线程都会直接破门禁。
IO_AUTH_WORKERS = _env_int('NTRIP_AUTH_WORKERS') or get_config_value('io', 'auth_workers', 4, int)
# 认证队列上限：超过就回 503，让客户端重试。宁可拒绝一部分新连接，
# 也不让队列无限膨胀——那会把内存和延迟一起拖垮。
IO_AUTH_QUEUE_MAX = _env_int('NTRIP_AUTH_QUEUE_MAX') or get_config_value('io', 'auth_queue_max', 1024, int)
IO_SHUTDOWN_GRACE = _env_int('NTRIP_SHUTDOWN_GRACE') or get_config_value('io', 'shutdown_grace', 10, int)

# accept 队列深度（listen backlog）。
#
# 历史：2048 → 8192 → 32768。演进原因不是"怕慢"，是**怕丢**：
#   * 2,048：12,000 客户端重连风暴时超出部分被内核丢 SYN，客户端重传到 30s
#     超时（实测只连上 5,200 条）；
#   * 8,192：`somaxconn` 也是 8,192 时，`TcpExtListenOverflows` 记到 30,262，
#     服务端只建成 1,379/15,000；
#   * 32,768：`somaxconn` / `tcp_max_syn_backlog` 同步调到 32,768 后，
#     溢出计数 **+0**（实测 12,000 建连风暴下 `TcpExtListenOverflows` 无增长）。
#
# 结论：队列深度的正确取值是"远大于任何可能的瞬时涌入量"，而不是"刚好够"。
# 队列本身不占内存（是内核里的指针数组，32768 × 8B ≈ 256KB）。
# ⚠️ 必须同时保证 `net.core.somaxconn` ≥ 本值，否则 `listen()` 被静默 clamp，
#    超额部分等于没有（`ntrip_reactor._setup_listener` 会告警）。
IO_LISTEN_BACKLOG = _env_int('NTRIP_LISTEN_BACKLOG') or get_config_value('io', 'listen_backlog', 32768, int)

# 写路径诊断计数器。
#
# 现象：扇出把一帧写进内核后立刻取消 EPOLLOUT，但下一秒数据到来时内核缓冲
# 往往还是满的 → 立刻 EPOLLOUT → 首字节就 EAGAIN → 再挂回去。
# thread 模式的 forwarder 有 `retry_at` 退避挡着，epoll 原来没有。
#
# 实测结论（12k 订阅）：92% 的首字节是 EAGAIN，但 `epoll_ctl(MOD)` 因
# `_set_events` 早退只剩 ~66 次/秒，所以"每次空转 2 次系统调用"不成立；
# 真正有效的是退避时**摘掉写监听**（只挡时间戳不摘 = 忙等，事件数反翻倍）。
# 退避默认关闭：摘监听让 flush 降 58%，但转发量降 7.3%，不划算。
#
# 开关本身只增几个 int（每会话 4 个 × 8B × 12k ≈ 384KB），线上开着也无害；
# 但热路径上多 4 条自增指令，追求极致时可以关掉。
IO_STATS_WRITE_PATH = _bool_setting('NTRIP_STATS_WRITE_PATH', 'io',
                                    'stats_write_path', True)

# 写路径计数器的落盘路径。非空时装 `SIGUSR1` 钩子：
#   `kill -USR1 <pid>` → 把 `flush_calls / write_events / first_send_blocked`
#   等写进这个 JSON（含与上次 dump 的差值速率）。
#
# 为什么需要它：压测用的是 `[web] enabled = false`（排除 Flask/psutil 干扰），
# 此时没有 `/api/system/stats`；而热点计数器又只能在进程里读。
# keepalive / SIGUSR1 是唯一"不引入新线程、不占端口"的通道。
# 不设（默认空）则完全不安装，热路径零开销。
IO_STATS_DUMP_PATH = (os.environ.get('NTRIP_STATS_DUMP_PATH')
                      or get_config_value('io', 'stats_dump_path', '', str))

# ---- 写退避（W8，§9.5 实测驱动）----
# `.20` 实测：4,000 连接稳态下 `_flush_out` 4.33 次/连接/秒，
# 其中 92.6% 首字节就 EAGAIN（一个字节都没写出去），76.8% 由 EPOLLOUT
# 触发。根因是 LT 语义下 EPOLLOUT 一直就绪，而内核 send buffer 的回填
# 远慢于 1 Hz 帧率 → 高频空 send 自旋。
#
# `base` = 0 表示**关闭退避**，回到 W8 之前的行为（用于回退对照）。
# `max` 必须明显小于一个 RTCM 帧周期，否则慢客户端会在退避窗口里
# 持续积压，被 S1 秒表误判成慢客户端而断开。
#
# **2026-12-01 默认改为 0（关闭）**：`.20` 三轮对照（4,000@500/s）实测
#   无退避 flush 16,095/s 转发 60.38MB；摘监听退避 flush 6,764/s（-58%）
#   但转发 55.95MB（-7.3%）。省下的 CPU 不足以抵偿吞吐损失，且退避窗口
#   内新帧会叠在积压上，反而把转发量拉低。代码保留，需要时用
#   `NTRIP_WRITE_BACKOFF_BASE=0.02` 或 `[io] write_backoff_base` 打开。
IO_WRITE_BACKOFF_BASE = float(
    os.environ.get('NTRIP_WRITE_BACKOFF_BASE')
    or get_config_value('io', 'write_backoff_base', 0.0, float))
IO_WRITE_BACKOFF_MAX = float(
    os.environ.get('NTRIP_WRITE_BACKOFF_MAX')
    or get_config_value('io', 'write_backoff_max', 0.5, float))

# 排障用：把源站读到的字节原样落盘，用于与客户端收到的内容逐帧比对。
# 空 = 关闭（默认）。开一次只能说明现场，事后一定要删掉环境变量，
# 否则每次源站推流都会往这个文件里追加。
IO_DUMP_SOURCE = (os.environ.get('NTRIP_DUMP_SOURCE')
                  or get_config_value('io', 'dump_source', '', str))

def load_from_env():
    """从环境变量加载配置"""
    global NTRIP_PORT, WEB_PORT, DEBUG, DATABASE_PATH
    
    # NTRIP端口
    if 'NTRIP_PORT' in os.environ:
        try:
            NTRIP_PORT = int(os.environ['NTRIP_PORT'])
        except ValueError:
            pass
    
    # Web端口
    if 'WEB_PORT' in os.environ:
        try:
            WEB_PORT = int(os.environ['WEB_PORT'])
        except ValueError:
            pass
    
    # 调试模式
    if 'DEBUG' in os.environ:
        DEBUG = os.environ['DEBUG'].lower() in ('true', '1', 'yes', 'on')
    
    # 数据库路径
    if 'DATABASE_PATH' in os.environ:
        DATABASE_PATH = os.environ['DATABASE_PATH']
    
    # 密钥
    if 'SECRET_KEY' in os.environ:
        global SECRET_KEY, FLASK_SECRET_KEY
        SECRET_KEY = os.environ['SECRET_KEY']
        FLASK_SECRET_KEY = SECRET_KEY

# ==================== 配置验证 ====================

def validate_config():
    """验证配置参数的有效性"""
    errors = []
    
    # 验证端口范围
    if not (1024 <= NTRIP_PORT <= 65535):
        errors.append(f"NTRIP端口 {NTRIP_PORT} 不在有效范围内 (1024-65535)")
    
    if not (1024 <= WEB_PORT <= 65535):
        errors.append(f"Web端口 {WEB_PORT} 不在有效范围内 (1024-65535)")
    
    # 验证缓冲区大小
    if BUFFER_SIZE <= 0 or BUFFER_SIZE > MAX_BUFFER_SIZE:
        errors.append(f"缓冲区大小 {BUFFER_SIZE} 无效")
    
    # 验证日志目录
    if not os.path.exists(LOG_DIR):
        try:
            os.makedirs(LOG_DIR)
        except Exception as e:
            errors.append(f"无法创建日志目录 {LOG_DIR}: {e}")
    
    return errors


def init_config():
    """初始化配置"""
    
    load_from_env()
    
    errors = validate_config()
    if errors:
        # print("配置验证失败:")
    # for error in errors:
    #     print(f"  - {error}")
        return False
    
    return True

    #雪碧+咖啡=不好喝~！
