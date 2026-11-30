#!/usr/bin/env python3
# -*- coding: utf-8 -*-


import os
import sys
import logging
from logging.handlers import RotatingFileHandler


class _ThrottledRotatingFileHandler(RotatingFileHandler):
    """把轮转尺寸检查从"每行一次"降到"每 4MB 一次"。

    标准 `RotatingFileHandler.shouldRollover` 每写一条记录都要
    `self.stream.seek(0, 2)` + `tell()`（真实 lseek/fstat）。在 eMMC/SD 卡上
    这是毫秒级系统调用：建连风暴时每秒 ~500 行日志 = 每秒 500 次磁盘探测，
    py-spy 抓到的现场就是 reactor 线程卡在 shouldRollover → os.path.exists。

    这里用内存计数器累计已写字节，只有跨过 4MB 才做一次真实检查。
    maxBytes 默认 10MB，因此轮转最多晚 4MB 发生 —— 对可用性无影响。
    """

    _CHECK_EVERY = 4 * 1024 * 1024

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._pending = 0

    def emit(self, record):
        try:
            # getMessage() 不含时间戳/前缀（约 100 字节），对 4MB 粒度足够精确
            self._pending += len(record.getMessage()) + 64
        except Exception:
            pass
        super().emit(record)

    def shouldRollover(self, record):
        if self.maxBytes <= 0 or self._pending < self._CHECK_EVERY:
            return False
        self._pending = 0
        return super().shouldRollover(record)
from pathlib import Path
import threading
import time

# 导入配置
try:
    from . import config
except ImportError:
   
    class DefaultConfig:
        LOG_LEVEL = 'INFO'
        LOG_DIR = 'logs'
        LOG_FORMAT = '%(asctime)s - %(name)s - %(levelname)s - %(message)s'
        LOG_FILES = {
            'main': 'main.log',
            'ntrip': 'ntrip.log',
            'error': 'errors.log'
        }
        LOG_MAX_SIZE = 10 * 1024 * 1024  # 10MB
        LOG_BACKUP_COUNT = 5
        DEBUG = False
    
    config = DefaultConfig()

class _KeySampler:
    """按 key 限频：同一 key 每 interval 秒最多放行一次。

    与 AntiSpamLogger 的区别：那个是"窗口内最多 N 条"，这个是"每 N 秒 1 条"，
    适合"每个用户每分钟一条"这类审计日志。带容量上限，防止 key 无限增长
    （客户端可以伪造用户名，不设上限就是内存泄漏）。
    """

    __slots__ = ('interval', 'max_keys', '_seen', '_lock')

    def __init__(self, interval=60.0, max_keys=4096):
        self.interval = interval
        self.max_keys = max_keys
        self._seen = {}
        self._lock = threading.Lock()

    def allow(self, key) -> bool:
        now = time.time()
        with self._lock:
            last = self._seen.get(key)
            if last is not None and now - last < self.interval:
                return False
            if len(self._seen) >= self.max_keys:
                horizon = now - self.interval
                for k, ts in list(self._seen.items()):
                    if ts < horizon:
                        del self._seen[k]
                if len(self._seen) >= self.max_keys:
                    self._seen.clear()
            self._seen[key] = now
            return True


class _SuppressCounter:
    """按 key 限频，并统计被抑制了多少条，供下一次放行时一并播报。

    与 `_KeySampler` 的区别只有一个：多记一个 per-key 的抑制计数。之所以不
    直接给 `_KeySampler` 加字段，是为了不动认证成功日志那条热路径的数据结构
    （那条路径每次建连都会走，多一次 dict 操作就是白给）。

    播报抑制数很重要：只把日志从 250 行/s 砍到 1 条/min，运维会误以为"只有
    一个客户端在重试"。带上计数才是"一条日志 + 完整信息量"。
    """

    __slots__ = ('interval', 'max_keys', '_seen', '_suppressed', '_lock')

    def __init__(self, interval=60.0, max_keys=2048):
        self.interval = float(interval)
        self.max_keys = int(max_keys)
        self._seen = {}          # key -> 上次放行的时间戳
        self._suppressed = {}    # key -> 自上次放行以来被抑制的条数
        self._lock = threading.Lock()

    def allow(self, key):
        """返回 (是否放行, 期间被抑制的条数)。"""
        now = time.time()
        with self._lock:
            last = self._seen.get(key)
            if last is not None and now - last < self.interval:
                self._suppressed[key] = self._suppressed.get(key, 0) + 1
                return False, 0
            if len(self._seen) >= self.max_keys:
                # 客户端可以伪造挂载点名，不设上限就是内存泄漏；
                # 先清过期，还满就整体丢弃（宁可多打一条，也不能涨内存）
                horizon = now - self.interval
                for k, ts in list(self._seen.items()):
                    if ts < horizon:
                        del self._seen[k]
                        self._suppressed.pop(k, None)
                if len(self._seen) >= self.max_keys:
                    self._seen.clear()
                    self._suppressed.clear()
            self._seen[key] = now
            return True, self._suppressed.pop(key, 0)

    def reset(self):
        with self._lock:
            self._seen.clear()
            self._suppressed.clear()


_auth_log_sampler = _KeySampler(interval=60.0, max_keys=8192)

# 拒绝类日志（离线挂载点 404 等）按 key 限频。现场：源站闪断 3 秒，
# 616 个订阅同时重连 → 每秒 250 行一模一样的 404，日志本身成了 eMMC 上的
# 写放大源（`_ThrottledRotatingFileHandler` 只省了 stat，省不了 write）。
# 60s 与认证成功日志的采样窗口保持一致，运维看日志的节奏是同一个。
_reject_log_sampler = _SuppressCounter(interval=60.0, max_keys=4096)

# 连接/断开各写一条完整审计会在一批接收机同时掉线时刷满 ntrip.log。
# 按“事件类型 + 挂载点”采样；被抑制条数会在下一次放行时补报。
_client_event_sampler = _SuppressCounter(interval=60.0, max_keys=4096)


class NTRIPLogger:
    """
    NTRIP Caster 日志管理器

    """
    
    _instance = None
    _lock = threading.Lock()
    _web_instance = None  
    
    def __new__(cls):
        """单例模式实现"""
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super(NTRIPLogger, cls).__new__(cls)
        return cls._instance
    
    def __init__(self):
        """初始化日志系统"""
        if hasattr(self, '_initialized'):
            return
        
        self._initialized = True
        self._loggers = {}
        self._setup_logging()
    
    def _setup_logging(self):
        """设置日志系统"""
        
        log_dir = Path(config.LOG_DIR)
        log_dir.mkdir(exist_ok=True)
        
        
        formatter = logging.Formatter(
            config.LOG_FORMAT,
            datefmt='%Y-%m-%d %H:%M:%S'
        )
        
        # 创建不同类型的日志记录器
        self._create_logger('main', config.LOG_FILES['main'], logging.INFO, formatter)
        self._create_logger('ntrip', config.LOG_FILES['ntrip'], logging.DEBUG, formatter)
        self._create_logger('error', config.LOG_FILES['errors'], logging.ERROR, formatter)
        
        self._create_root_logger(formatter)
    
    def _create_logger(self, name, filename, level, formatter):
        """创建指定类型的日志记录器"""
        logger = logging.getLogger(f'ntrip.{name}')
        logger.setLevel(level)
        
        logger.handlers.clear()
        
        file_path = os.path.join(config.LOG_DIR, filename)
        file_handler = _ThrottledRotatingFileHandler(
            file_path,
            maxBytes=config.LOG_MAX_SIZE,
            backupCount=config.LOG_BACKUP_COUNT,
            encoding='utf-8'
        )
        file_handler.setLevel(level)
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)
        
        if config.DEBUG or level >= logging.ERROR:
            console_handler = logging.StreamHandler(sys.stdout)
            console_handler.setLevel(level)
            console_handler.setFormatter(formatter)
            logger.addHandler(console_handler)
        
        logger.propagate = False
        
        self._loggers[name] = logger
    
    def _create_root_logger(self, formatter):
        """创建根日志记录器"""
        root_logger = logging.getLogger('ntrip')
        root_logger.setLevel(getattr(logging, config.LOG_LEVEL.upper()))
        
        root_logger.handlers.clear()
        
        main_file_path = os.path.join(config.LOG_DIR, config.LOG_FILES['main'])
        main_handler = _ThrottledRotatingFileHandler(
            main_file_path,
            maxBytes=config.LOG_MAX_SIZE,
            backupCount=config.LOG_BACKUP_COUNT,
            encoding='utf-8'
        )
        main_handler.setLevel(logging.INFO)
        main_handler.setFormatter(formatter)
        root_logger.addHandler(main_handler)
        
        error_file_path = os.path.join(config.LOG_DIR, config.LOG_FILES['errors'])
        error_handler = _ThrottledRotatingFileHandler(
            error_file_path,
            maxBytes=config.LOG_MAX_SIZE,
            backupCount=config.LOG_BACKUP_COUNT,
            encoding='utf-8'
        )
        error_handler.setLevel(logging.ERROR)
        error_handler.setFormatter(formatter)
        root_logger.addHandler(error_handler)
        
        if config.DEBUG:
            console_handler = logging.StreamHandler(sys.stdout)
            console_handler.setLevel(getattr(logging, config.LOG_LEVEL.upper()))
            console_handler.setFormatter(formatter)
            root_logger.addHandler(console_handler)
        
        self._loggers['root'] = root_logger
    
    def get_logger(self, name='root'):
        """获取指定名称的日志记录器"""
        if name in self._loggers:
            return self._loggers[name]
        else:
            
            logger = logging.getLogger(f'ntrip.{name}')
            logger.setLevel(getattr(logging, config.LOG_LEVEL.upper()))
            return logger
    
    @classmethod
    def set_web_instance(cls, web_instance):
        """
        设置Web实例引用，用于实时日志推送

        """
        cls._web_instance = web_instance
    
    def _push_to_web(self, message, log_type='info'):
        """
        推送日志消息到Web前端
            log_type: 日志类型 ('info', 'warning', 'error', 'debug')
        """
        # 过滤频繁的日志信息，避免前端刷屏
        filtered_keywords = [
            '用户活动更新', 'MSM', '卫星', '推送数据', '客户端连接',
            'RTCM data', 'Performance:', 'Database', 'bytes for mount'
        ]
        
        # 检查是否包含需要过滤的关键词
        if any(keyword in message for keyword in filtered_keywords):
            return  # 不推送这些频繁的日志到前端
            
        if self._web_instance and hasattr(self._web_instance, 'push_log_message'):
            try:
                self._web_instance.push_log_message(message, log_type)
            except Exception:
                # 避免日志推送失败影响主要功能
                pass
    
    def log_info(self, message, module='main'):
        """记录信息日志"""
        logger = self.get_logger(module)
        logger.info(message)
        self._push_to_web(message, 'info')
    
    def log_debug(self, message, module='main'):
        """记录调试日志"""
        logger = self.get_logger(module)
        logger.debug(message)
        # 不推送调试日志到前端，避免刷屏
        # if config.DEBUG:  # 只在调试模式下推送调试日志
        #     self._push_to_web(message, 'debug')
    
    def log_warning(self, message, module='main'):
        """记录警告日志"""
        logger = self.get_logger(module)
        logger.warning(message)
        self._push_to_web(message, 'warning')
    
    def log_error(self, message, module='error', exc_info=False):
        """记录错误日志"""
        logger = self.get_logger(module)
        logger.error(message, exc_info=exc_info)
        self._push_to_web(message, 'error')
    
    def log_critical(self, message, module='error', exc_info=False):
        """记录严重错误日志"""
        logger = self.get_logger(module)
        logger.critical(message, exc_info=exc_info)
        self._push_to_web(message, 'error')
    
    def log_ntrip_request(self, method, path, client_ip, user_agent=''):
        """记录NTRIP请求日志"""
        message = f"NTRIP {method} request: {path} from {client_ip}"
        if user_agent:
            message += f" (User-Agent: {user_agent})"
        self.get_logger('ntrip').info(message)
    
    def log_ntrip_response(self, method, path, status_code, client_ip):
        """记录NTRIP响应日志"""
        message = f"NTRIP {method} response: {status_code} for {path} to {client_ip}"
        self.get_logger('ntrip').info(message)
    
    def log_client_connect(self, username, mount, client_ip, ntrip_version):
        """记录客户端连接日志"""
        message = f"Client connected: {username}@{mount} from {client_ip} (NTRIP {ntrip_version})"
        return self.log_client_event(('client_connect', mount), message)
    
    def log_client_disconnect(self, username, mount, client_ip, reason=''):
        """记录客户端断开连接日志"""
        message = f"Client disconnected: {username}@{mount} from {client_ip}"
        if reason:
            message += f" (Reason: {reason})"
        return self.log_client_event(('client_disconnect', mount), message)

    def log_client_event(self, key, message, module='ntrip', level='info'):
        """限频记录连接/断开事件，并保留被抑制条数。"""
        if isinstance(key, (tuple, list)):
            key = ':'.join(str(k) for k in key)
        allowed, suppressed = _client_event_sampler.allow(key)
        if not allowed:
            return False
        if suppressed:
            message += (f"（最近 {_client_event_sampler.interval:.0f} 秒另有 "
                        f"{suppressed} 条同类事件未记录）")
        if level == 'debug':
            self.log_debug(message, module)
        else:
            self.log_info(message, module)
        return True
    
    def log_data_transfer(self, mount, bytes_sent, client_count):
        """记录数据传输日志"""
        message = f"Data transfer: {bytes_sent} bytes sent to {client_count} clients for mount {mount}"
        self.get_logger('ntrip').debug(message)
    
    def log_mount_operation(self, operation, mount, username='', details=''):
        """记录挂载点操作日志"""
        message = f"Mount {operation}: {mount}"
        if username:
            message += f" by {username}"
        if details:
            message += f" ({details})"
        self.get_logger('ntrip').info(message)
    
    def log_authentication(self, username, mount, success, client_ip, reason=''):
        """记录认证日志

        成功日志按 `(username, mount)` 每 60 秒采样一条：epoll 模式下 12,000 个
        客户端重连会瞬间产生 12,000 行同样的日志，磁盘 IO 反过来拖慢认证线程。
        失败日志**不采样**——安全审计需要完整的爆破痕迹。
        """
        status = 'SUCCESS' if success else 'FAILED'
        message = f"Authentication {status}: {username}@{mount} from {client_ip}"
        if reason:
            message += f" (Reason: {reason})"
        
        if success:
            if _auth_log_sampler.allow(f'{username}@{mount}'):
                self.get_logger('ntrip').info(message)
        else:
            self.get_logger('error').warning(message)
    
    def log_system_event(self, event, details=''):
        """记录系统事件日志"""
        message = f"System event: {event}"
        if details:
            message += f" - {details}"
        self.get_logger('main').info(message)
        self._push_to_web(f"系统事件: {event}" + (f" - {details}" if details else ""), 'info')
    
    def log_performance(self, metric, value, unit=''):
        """记录性能指标日志"""
        message = f"Performance: {metric} = {value}"
        if unit:
            # 确保单位字符串不会被误解为格式化字符
            safe_unit = str(unit).replace('%', '%%')
            message += f" {safe_unit}"
        self.get_logger('main').debug(message)
    
    def log_rtcm_data(self, mount, message_type, message_length, client_count):
        """记录RTCM数据处理日志"""
        message = f"RTCM data: Type {message_type}, {message_length} bytes for mount {mount}, sent to {client_count} clients"
        self.get_logger('ntrip').debug(message)
    
    def log_database_operation(self, operation, table, success, details=''):
        """记录数据库操作日志"""
        status = 'SUCCESS' if success else 'FAILED'
        message = f"Database {operation} {status}: {table}"
        if details:
            message += f" ({details})"
        
        if success:
            self.get_logger('main').debug(message)
        else:
            self.get_logger('error').error(message)
    
    def log_web_request(self, method, path, client_ip, status_code, response_time=None):
        """记录Web请求日志"""
        message = f"Web {method} {path} from {client_ip} - {status_code}"
        if response_time is not None:
            message += f" ({response_time:.3f}s)"
        self.get_logger('main').info(message)
    
    def shutdown(self):
        """关闭日志系统"""
        for logger in self._loggers.values():
            for handler in logger.handlers:
                handler.close()
                logger.removeHandler(handler)
        
        
        root_logger = logging.getLogger()
        for handler in root_logger.handlers:
            handler.close()
            root_logger.removeHandler(handler)


_logger_instance = None
_logger_lock = threading.Lock()

def get_logger(name='root'):
    """获取全局日志实例"""
    global _logger_instance
    if _logger_instance is None:
        with _logger_lock:
            if _logger_instance is None:
                _logger_instance = NTRIPLogger()
    return _logger_instance.get_logger(name)

def init_logging():
    """初始化日志系统"""
    global _logger_instance
    if _logger_instance is None:
        with _logger_lock:
            if _logger_instance is None:
                _logger_instance = NTRIPLogger()
    return _logger_instance

def set_web_instance(web_instance):
    """设置Web实例引用，用于实时日志推送"""
    NTRIPLogger.set_web_instance(web_instance)


def log_info(message, module='main'):
    """记录信息日志"""
    logger_instance = init_logging()
    logger_instance.log_info(message, module)

def log_debug(message, module='main'):
    """记录调试日志"""
    logger_instance = init_logging()
    logger_instance.log_debug(message, module)

def log_warning(message, module='main'):
    """记录警告日志"""
    logger_instance = init_logging()
    logger_instance.log_warning(message, module)


def log_reject_sampled(key, message, module='ntrip'):
    """限频地记录一条"拒绝"日志，返回是否真正写出。

    key 决定限频粒度：`('mount_offline', mount)` 这种二元组最合适 ——
    按挂载点而不是按客户端 IP，因为一次源站闪断会让**所有**订阅同时 404，
    按 IP 限频等于没限（同 IP 也常常是同一个 NAT 后面的一批接收机）。

    被抑制的条数会拼在下一条放行的日志尾巴上，保证信息量不丢。

    走 `NTRIPLogger.log_info` 而不是裸 `get_logger().info`：原路径会把这条
    推送 Web 实时日志面板，限频后正好顺带治住 616 个订阅同时重连把面板刷爆
    （那条 push 再经由 SocketIO 广播，代价比写文件高得多）。
    """
    if isinstance(key, (tuple, list)):
        key = ':'.join(str(k) for k in key)
    allowed, suppressed = _reject_log_sampler.allow(key)
    if not allowed:
        return False
    if suppressed:
        message += (f"（最近 {_reject_log_sampler.interval:.0f} 秒另有 "
                    f"{suppressed} 条同类拒绝未记录）")
    init_logging().log_info(message, module)
    return True


def log_error(message, module='error', exc_info=False):
    """记录错误日志"""
    logger_instance = init_logging()
    logger_instance.log_error(message, module, exc_info)

def log_critical(message, module='error', exc_info=False):
    """记录严重错误日志"""
    logger_instance = init_logging()
    logger_instance.log_critical(message, module, exc_info)

def log_ntrip_request(method, path, client_ip, user_agent=''):
    """记录NTRIP请求日志"""
    logger_instance = init_logging()
    logger_instance.log_ntrip_request(method, path, client_ip, user_agent)

def log_ntrip_response(method, path, status_code, client_ip):
    """记录NTRIP响应日志"""
    logger_instance = init_logging()
    logger_instance.log_ntrip_response(method, path, status_code, client_ip)

def log_client_connect(username, mount, client_ip, ntrip_version):
    """记录客户端连接日志"""
    logger_instance = init_logging()
    logger_instance.log_client_connect(username, mount, client_ip, ntrip_version)

def log_client_disconnect(username, mount, client_ip, reason=''):
    """记录客户端断开连接日志"""
    logger_instance = init_logging()
    logger_instance.log_client_disconnect(username, mount, client_ip, reason)

def log_client_event(key, message, module='ntrip', level='info'):
    """限频记录客户端连接/断开事件。"""
    return init_logging().log_client_event(key, message, module, level)

def log_data_transfer(mount, bytes_sent, client_count):
    """记录数据传输日志"""
    logger_instance = init_logging()
    logger_instance.log_data_transfer(mount, bytes_sent, client_count)

def log_mount_operation(operation, mount, username='', details=''):
    """记录挂载点操作日志"""
    logger_instance = init_logging()
    logger_instance.log_mount_operation(operation, mount, username, details)

def log_authentication(username, mount, success, client_ip, reason=''):
    """记录认证日志"""
    logger_instance = init_logging()
    logger_instance.log_authentication(username, mount, success, client_ip, reason)

def log_system_event(event, details=''):
    """记录系统事件日志"""
    logger_instance = init_logging()
    logger_instance.log_system_event(event, details)

def log_performance(metric, value, unit=''):
    """记录性能指标日志"""
    logger_instance = init_logging()
    logger_instance.log_performance(metric, value, unit)

def log_rtcm_data(mount, message_type, message_length, client_count):
    """记录RTCM数据处理日志"""
    logger_instance = init_logging()
    logger_instance.log_rtcm_data(mount, message_type, message_length, client_count)

def log_database_operation(operation, table, success, details=''):
    """记录数据库操作日志"""
    logger_instance = init_logging()
    logger_instance.log_database_operation(operation, table, success, details)

def log_web_request(method, path, client_ip, status_code, response_time=None):
    """记录Web请求日志"""
    logger_instance = init_logging()
    logger_instance.log_web_request(method, path, client_ip, status_code, response_time)

def shutdown_logging():
    """关闭日志系统"""
    global _logger_instance
    if _logger_instance is not None:
        _logger_instance.shutdown()
        _logger_instance = None


logger = get_logger('main')

