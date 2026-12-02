#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import sys
import time
import signal
import logging
import psutil
import threading
import argparse
import os
from pathlib import Path
from threading import Thread

# 解析命令行参数
parser = argparse.ArgumentParser(description='2RTK NTRIP Caster')
parser.add_argument('--config', type=str, help='配置文件路径')
# 内部参数：由 master 用 exec 拉起 shard 进程时使用，不出现在 --help 里。
# 重启为什么不用 fork 见 src/shard_supervisor.py::_spawn_exec。
parser.add_argument('--shard-worker', type=int, default=None,
                    help=argparse.SUPPRESS)
parser.add_argument('--shard-count', type=int, default=0,
                    help=argparse.SUPPRESS)
parser.add_argument('--bus-namespace', type=str, default='',
                    help=argparse.SUPPRESS)
parser.add_argument('--master-pid', type=int, default=0,
                    help=argparse.SUPPRESS)
args = parser.parse_args()

# 添加项目根目录到Python路径
project_root = Path(__file__).parent
sys.path.insert(0, str(project_root))

# 如果指定了配置文件，设置环境变量
if args.config:
    os.environ['NTRIP_CONFIG_FILE'] = args.config

# 导入配置和核心模块
from src import config
from src import logger
from src import forwarder
from src.database import DatabaseManager
from src.connection import get_connection_manager

def setup_logging():
    """设置日志系统"""
    # 初始化日志模块
    logger.init_logging()
    
    # 设置特定模块的日志级别
    logging.getLogger('werkzeug').setLevel(logging.WARNING)
    logging.getLogger('socketio').setLevel(logging.WARNING)
    logging.getLogger('engineio').setLevel(logging.WARNING)
    
    # 记录系统启动日志
    logger.log_system_event('日志系统初始化完成')

def print_banner():
    """打印启动横幅"""
    banner = f"""

    ██████╗ ██████╗ ████████╗██╗  ██╗
    ╚════██╗██╔══██╗╚══██╔══╝██║ ██╔╝
     █████╔╝██████╗╔   ██║   █████╔╝ 
    ██╔═══╝ ██╔══██╗   ██║   ██║  ██╗
    ███████╗██║  ██║   ██║   ██║  ██╗
    ╚══════╝╚═╝  ╚═╝   ╚═╝   ╚═╝  ╚═╝
    2RTK Ntrip Caster {config.VERSION}

NTRIP端口: {config.NTRIP_PORT:<8} Web管理端口: {config.WEB_PORT:<8} 
调试模式: {str(config.DEBUG):<9} 最大连接: {config.MAX_CONNECTIONS:<8} 

    """
    if config.DEMO_MODE:
        # 醒目告警：演示模式会拦掉所有改/删操作，生产库误开会被当成「程序坏了」
        banner += """    ⚠  演示模式（DEMO MODE）已启用
        只能新增用户/挂载点、启停解析；改、删、改密码、重启一律 403。
        切勿在承载真实用户的实例上开启。\n\n"""
    print(banner)

def check_environment():
    """检查运行环境"""
    logger = logging.getLogger('main')
    
    # 检查Python版本
    if sys.version_info < (3, 7):
        logger.error("需要Python 3.7或更高版本")
        sys.exit(1)
    
    # 检查必要的目录（数据库目录、日志目录），不存在则创建
    required_dirs = [
        Path(config.DATABASE_PATH).resolve().parent,
        Path(config.LOG_DIR).resolve()
    ]
    
    for dir_path in required_dirs:
        if not dir_path.exists():
            logger.info(f"创建目录: {dir_path}")
            dir_path.mkdir(parents=True, exist_ok=True)
        if not os.access(str(dir_path), os.W_OK):
            logger.error(f"目录不可写: {dir_path}")
            sys.exit(1)
    
    # 检查端口是否可用
    import socket
    
    def check_port(port, name):
        """检查端口能否用于监听。

        必须先设置 SO_REUSEADDR 再 bind：服务停止后，(本地IP, 端口) 上往往还
        残留着上一轮连接的 TIME_WAIT 状态。Web 端口尤其明显——浏览器 socket.io
        轮询会持续建立/关闭短连接，一次运行下来能累积几百个 TIME_WAIT。
        没有 SO_REUSEADDR 的 bind 会直接 EADDRINUSE，于是重启时误报「端口已被占用」。

        真正的监听端也是这么做的（src/ntrip.py 的 NTRIP 监听、Werkzeug 的
        BaseWSGIServer 都设置了该选项），这里保持一致，否则检查通过与否
        和实际能不能 bind 就不是一回事了。

        Windows 不设：那边 SO_REUSEADDR 语义不同，会允许抢占已被其他进程
        绑定的端口，反而让检查失效。
        """
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if os.name != 'nt':
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(('', port))
            return True
        except OSError as e:
            # bind 失败时再探一次：能连上才说明确实有进程在监听，提示更准确
            listening = False
            try:
                with socket.create_connection(('127.0.0.1', port), timeout=1):
                    listening = True
            except OSError:
                pass
            if listening:
                logger.error(f"{name}端口 {port} 已被占用（有进程正在监听，请先停止该进程）")
            else:
                logger.error(f"{name}端口 {port} 不可用: {e}")
            return False
        finally:
            s.close()
    
    ports_ok = True
    ports_ok &= check_port(config.NTRIP_PORT, "NTRIP")
    if getattr(config, 'WEB_ENABLED', True):
        ports_ok &= check_port(config.WEB_PORT, "Web")
    
    if not ports_ok:
        logger.error("端口检查失败，请检查端口占用情况")
        sys.exit(1)
    
    logger.info("环境检查通过")

class ServiceManager:
    """服务管理器 - 统一管理所有服务组件"""
    
    def __init__(self):
        self.db_manager = None
        self.web_manager = None
        self.ntrip_caster = None
        # 多进程分片（S1）：非 None 表示数据面在 N 个子进程里，master 只管
        # Web + 监督 + 统计汇聚。fork 在 `main()` 里已经做完（必须早于任何
        # 线程/DB 连接），这里只接管它的统计代理。
        self.supervisor = None
        self.web_thread = None
        self.running = False
        self.stopping = False  # 添加停止标志位，防止重复调用
        self.start_time = None
        self.stats_thread = None
        self.stats_interval = 10  # 统计打印间隔（秒）
        self.network_stats_interval = 30
        self.last_network_stats = None
        self._next_network_stats_at = 0.0
        self.system_stats_cache = {}  # 缓存系统统计数据供Web API使用

        # psutil.cpu_percent(interval=None) 首次调用恒为 0，这里先打一次底，
        # 让第一次采集就能拿到有意义的值
        try:
            psutil.cpu_percent(interval=None)
        except Exception:
            pass
        
    def start_all_services(self):
        """启动所有服务"""
        try:
            self.start_time = time.time()
            logger.log_system_event(f'启动2RTK NTRIP Caster v{config.VERSION}')

            # 0. 跨进程状态门面（S0：单进程 read-through，行为与改造前一致）。
            #    必须是第一个初始化的组件：后面所有"挂载点在线 / 连接名额 /
            #    订阅者计数"都经它判定，晚于 forwarder 初始化会让前几条
            #    注册走进另一条路径。
            from src import cluster_state
            if self.supervisor is not None:
                # master 没有数据面，但 Web 的"在线挂载点"要能显示：挂到总线
                # 上用 ShardedState 的只读视图（MOUNT_ON/OFF/SNAP 由 stats
                # 读线程喂进来）。若按 shards=1 初始化，Web 会恒显示 0 个在线
                # 挂载点，运维会误判成源站掉了——这比面板空白更糟。
                _cs = cluster_state.init_cluster_state(
                    shards=self.supervisor.shards, idx=0,
                    bus=self.supervisor.bus)
            else:
                _cs = cluster_state.init_cluster_state()
            _csd = _cs.describe()
            # 用 .get 不用下标：后端有两套实现，键集不齐时宁可少打一个字段，
            # 也不能让 master 在启动日志这一行把整个进程打死。
            logger.log_system_event(
                f"集群状态后端 - {_csd.get('backend')} (shards={_csd.get('shards')}, "
                f"requested={_csd.get('requested_shards', _csd.get('shards'))}, "
                f"单进程连接上限={_csd.get('connection_limit')})")
            
            # 1. 初始化数据库
            self.db_manager = DatabaseManager()
            self.db_manager.init_database()
            logger.log_system_event('数据库初始化完成')
            
            # 2. 初始化并启动数据转发器
            forwarder.initialize()
            if self.supervisor is None:
                forwarder.start_forwarder()
            else:
                # 分片模式：master 不承担数据面，转发器在这里只用来回答
                # Web 的"队列/丢弃"计数，绝不起 broadcast/sender 线程
                # （它是一个没有任何客户端的空实例，起线程等于白烧 CPU）。
                forwarder.get_forwarder().set_event_driven(True)
            logger.log_system_event('数据转发器初始化完成')

            # 2.5 外部 Caster（总开关关闭时是 no-op）
            # 分片模式下**只有 pin shard 能起 relay**：master 没有数据面，它起的
            # relay 拉回来的数据没有任何订阅者，却会真的去连上游——外部挂载点
            # 的上游连接数变成 ×2，撞上对方的风控就是我们被封。更糟的是 master
            # 登记外部挂载点时会向所有 shard 广播 MOUNT_ON，让它们短暂地把一个
            # 没有数据的挂载点当成在线（1 秒后才被 SNAP 纠正）。
            if self.supervisor is None:
                from src import external_caster
                external_caster.get_manager().start()
            else:
                logger.log_system_event(
                    '外部 Caster relay 只在 pin shard 内运行（master 不重复拉流）')
            
            # 3. RTCM解析现在集成在connection_manager中，无需单独启动
            logger.log_system_event('RTCM解析器集成完成')
            
            # 4. 启动Web管理界面
            self._start_web_interface()
            
            # 5. 启动NTRIP服务器（在单独线程中）
            if self.supervisor is not None:
                # 分片模式：数据面已在 N 个子进程里跑着，master 只挂一个
                # 统计代理冒充 `ntrip_caster`（字段名与 reactor 完全一致，
                # 所以下面的 get_system_stats / Web 一行都不用改）。
                self.ntrip_caster = self.supervisor.stats
                self.supervisor.start_stats_reader()
                logger.log_system_event(
                    f'NTRIP 数据面运行在 {self.supervisor.shards} 个分片进程中'
                    f'（源站 pin={self.supervisor.source_pin}，'
                    f'总线={self.supervisor.namespace}），master 不持有连接')
            else:
                self._start_reactor()
            
            # 6. 注册信号处理
            signal.signal(signal.SIGINT, self._signal_handler)
            signal.signal(signal.SIGTERM, self._signal_handler)
            # 写路径诊断计数器（§9.5）：必须在主线程装——reactor 跑在 daemon
            # 线程里，`signal.signal` 在非主线程直接抛 ValueError。
            # 没配 `[io] stats_dump_path` 时是空操作。
            try:
                _dump_hook = getattr(self.ntrip_caster, '_install_dump_signal', None)
                if _dump_hook is not None:
                    _dump_hook()
            except Exception as _exc:
                logger.log_debug(f'写路径计数器钩子安装异常: {_exc}', 'main')
            
            self.running = True
            _web_desc = f'Web端口: {config.WEB_PORT}' if getattr(config, 'WEB_ENABLED', True) else 'Web: 已关闭'
            logger.log_system_event(f'所有服务已启动 - NTRIP端口: {config.NTRIP_PORT}, {_web_desc}')
            
            # 启动统计监控线程
            self._start_stats_monitor()
            
            # 主循环 - 保持服务运行
            self._main_loop()
            
        except Exception as e:
            logger.log_error(f"启动服务失败: {e}", exc_info=True)
            self.stop_all_services()
            raise
    
    def _start_reactor(self):
        """单进程路径：起 epoll/thread 数据面线程（行为与改造前一致）。"""
        # 数据面实现由 [io] mode 决定：thread（默认，等价旧行为）或 epoll。
        from src.ntrip_reactor import create_ntrip_server
        self.ntrip_caster = create_ntrip_server(self.db_manager)
        _io_mode = getattr(self.ntrip_caster, 'io_mode', None) \
            or getattr(config, 'IO_MODE', 'thread')
        # 这行是压测与现场排障的唯一依据：日志里没有 io_mode=epoll，
        # 就说明这轮跑的还是旧线程模型（Windows 无 epoll 时会静默回落）。
        logger.log_system_event(
            f'NTRIP 数据面已启动 - io_mode={_io_mode}, '
            f'实现={type(self.ntrip_caster).__name__}')
        if (getattr(config, 'IO_MODE_RAW', _io_mode) == 'epoll'
                and _io_mode != 'epoll'):
            logger.log_warning(
                f'配置要求 epoll 但当前平台不支持，已回落 {_io_mode}')
        self.ntrip_thread = threading.Thread(target=self.ntrip_caster.start, daemon=True)
        self.ntrip_thread.start()
        time.sleep(1)  # 等待NTRIP服务器启动

    def _start_web_interface(self):
        """启动Web管理界面（web.enabled=false 时整块跳过，不导入 Web 栈）"""
        if not getattr(config, 'WEB_ENABLED', True):
            self.web_manager = None
            self.web_thread = None
            logger.log_system_event('Web 管理界面已关闭（web.enabled=false），当前为纯数据面模式')
            return

        from src.web import create_web_manager, set_server_instance
        self.web_manager = create_web_manager(
            self.db_manager, 
            forwarder.get_forwarder(), 
            self.start_time
        )
        # 设置服务器实例供Web API使用
        set_server_instance(self)
        self.web_manager.start_rtcm_parsing()
        
        def run_web():
            self.web_manager.run(host=config.WEB_HOST, port=config.WEB_PORT, debug=False)
        
        self.web_thread = Thread(target=run_web, daemon=True)
        self.web_thread.start()
        
        # 显示所有可访问的Web管理界面地址
        web_urls = config.get_display_urls(config.WEB_PORT)
        if len(web_urls) == 1:
            logger.log_info(f'Web管理界面已启动，管理地址: {web_urls[0]}')
        else:
            logger.log_system_event('Web管理界面已启动，可通过以下地址访问:')
            for url in web_urls:
                logger.log_system_event(f'  - {url}')
    
    def _start_stats_monitor(self):
        """启动统计监控线程"""
        self.stats_thread = Thread(target=self._stats_monitor_worker, daemon=True)
        self.stats_thread.start()
 
    def _stats_monitor_worker(self):
        """统计监控工作线程"""
        while self.running:
            try:
                # 先采集再睡：原来先 sleep(10)，启动后前 10 秒任何请求都会
                # 落进 get_system_stats 的"缓存为空 → 现场采集"分支
                self._update_system_stats()
                time.sleep(self.stats_interval)
            except Exception as e:
                logger.log_error(f"统计监控异常: {e}", exc_info=True)
                time.sleep(self.stats_interval)

    def _update_system_stats(self):
        """更新系统统计信息到缓存"""
        try:
            # interval=None：返回"距上次调用"的均值，立刻返回。
            # 原来 interval=1 会在请求线程里阻塞 1 秒，管理页首屏因此卡顿。
            cpu_percent = psutil.cpu_percent(interval=None)
            memory = psutil.virtual_memory()
            
            # 网卡计数比 CPU/内存更贵，但 Web 只展示速率；10 秒刷新没有
            # 额外信息量，因此每 30 秒采一次，中间沿用上一次速率。
            now = time.monotonic()
            if now >= self._next_network_stats_at:
                network_stats = psutil.net_io_counters()
                network_bandwidth = self._calculate_network_bandwidth(network_stats)
                self._next_network_stats_at = now + self.network_stats_interval
            else:
                network_bandwidth = self.system_stats_cache.get('network_bandwidth', {})
            
            # 获取NTRIP服务器统计
            ntrip_stats = self.ntrip_caster.get_performance_stats() if self.ntrip_caster else {}
            
            # 获取连接管理器统计
            conn_manager = get_connection_manager()
            # 后台统计只要计数：不要逐连接明细（12k 条 = 12k 个 dict/次，
            # 且建 dict 期间还持着 user_lock，会拖住建连与断开）
            conn_stats = conn_manager.get_statistics(include_users=False)
            
            # 计算运行时间
            uptime = time.time() - self.start_time if self.start_time else 0
            uptime_str = self._format_uptime(uptime)
            
            # 计算数据传输统计
            # mounts 既可能是 dict（get_system_stats 里按 dict 用）也可能是 list，统一处理
            mounts_stats = conn_stats.get('mounts') or {}
            if isinstance(mounts_stats, dict):
                total_data_bytes = sum(
                    v.get('total_bytes', 0) for v in mounts_stats.values() if isinstance(v, dict)
                )
            else:
                total_data_bytes = sum(
                    m.get('total_bytes', 0) for m in mounts_stats if isinstance(m, dict)
                )
            total_data_mb = total_data_bytes / (1024 * 1024)
            
            # 更新缓存
            self.system_stats_cache = {
                'timestamp': time.strftime('%Y-%m-%d %H:%M:%S'),
                'uptime': uptime,  # 保存数字格式的运行时间
                'uptime_str': uptime_str,  # 保存格式化的运行时间字符串
                'cpu_percent': cpu_percent,
                'memory': memory,
                'network_bandwidth': network_bandwidth,
                'ntrip_stats': ntrip_stats,
                'conn_stats': conn_stats,
                'total_data_mb': total_data_mb
            }
            
        except Exception as e:
            logger.log_error(f"更新统计信息失败: {e}", exc_info=True)
    

    
    def get_system_stats(self):
        """获取系统统计数据供Web API使用

        缓存里只放"贵"的东西（psutil 的 CPU/内存/网卡速率，10 秒一次）；
        运行时长、在线挂载点/用户在这些**每次调用时实时取**——
        原来整份数据都来自 10 秒缓存，于是前端看到的连接数最多滞后 10 秒，
        运行时长也是每 10 秒跳一格。
        """
        try:
            stats = self.system_stats_cache.copy()
            if not stats:
                # 如果缓存为空，立即更新一次（psutil 已改非阻塞，不会卡住请求线程）
                self._update_system_stats()
                stats = self.system_stats_cache.copy()

            if not stats:
                return {}

            memory_info = stats.get('memory')
            network_info = stats.get('network_bandwidth', {})
            # NTRIP 计数只是一次加锁读整数，不放进 10 秒缓存
            try:
                ntrip_stats = self.ntrip_caster.get_performance_stats() if self.ntrip_caster else {}
            except Exception:
                ntrip_stats = stats.get('ntrip_stats', {})

            # 实时部分
            uptime = time.time() - self.start_time if self.start_time else 0
            sharded = self.supervisor is not None
            try:
                # 分片模式下 master 的 ConnectionManager 是**空的**（数据面在
                # shard 里），直接问它只能拿到 0 条 mounts。首页「在线 RTK
                # 基准站」列表读的正是 `stats['mounts']`，于是出现「在线挂载点
                # 卡片显示 1、下面列表空白」。改问 cluster_view：它由各 shard
                # 每秒上报的明细汇总而成，字段与 ConnectionManager 对齐。
                view = None
                if sharded:
                    from src import cluster_view as _cv_view
                    view = _cv_view.get_mount_view()
                conn_stats = (view.get_statistics() if view is not None
                              else get_connection_manager().get_statistics())
            except Exception as e:
                logger.log_error(f"获取连接统计失败: {e}")
                conn_stats = {}

            # 分片模式：master 没有连接管理器，conn_stats 恒为 0，但挂载点
            # 确实在线（在某个 shard 里）。用 shard 每秒上报汇总的 source_mounts
            # 补上，否则首页"在线挂载点"显示 0，看着像源站掉了。
            #
            # S1.5 把同一个兜底补齐到 connections / users / total_bytes：
            # 只补 mounts 时首页会同时出现「活跃连接 12,000」和「在线用户 0」，
            # 前端两处读的是不同字段（app.js 顶部读 connections.active，
            # 卡片读 counts.connections），看起来像程序坏了。

            def _shard_fallback(single_val, shard_key):
                if single_val:
                    return single_val
                if not sharded:
                    return 0
                try:
                    return int(ntrip_stats.get(shard_key, 0) or 0)
                except (TypeError, ValueError):
                    return 0

            _shard_mounts = len(ntrip_stats.get('source_mounts') or []) if sharded else 0

            # 明细视图的诊断口径：`shards_reporting` 是**当前仍在按时上报**的
            # shard 数，`mounts` 是视图里能看到的挂载点数。分片模式下
            # "STR 表空"只可能是这两个数不对，直接看这里比翻日志快。
            try:
                from src import cluster_view as _cv
                _mt = _cv.get_mount_table()
                _cv_stats = _mt.stats() if _mt is not None else None
                if _cv_stats is not None:
                    # 在线连接表（S3）：connections 对不上"在线连接"卡片，
                    # 就是用户快照通道没跑起来（或 user_sync_interval=0）。
                    _ut = _cv.get_user_table()
                    _cv_stats['users_table'] = _ut.stats() if _ut is not None else None
            except Exception:
                _cv_stats = None

            counts = {
                # 统一口径：本机在线 + 外部正在出数据的 relay（不含 STR 缓存）
                'mounts': conn_stats.get('total_mounts', 0) or _shard_mounts,
                'local_mounts': conn_stats.get('local_online_mounts', 0) or _shard_mounts,
                'external_relays': conn_stats.get('external_relay_mounts', 0),
                'external_available': conn_stats.get('external_available_mounts', 0),
                'users': _shard_fallback(conn_stats.get('total_users', 0), 'users'),
                'connections': _shard_fallback(
                    conn_stats.get('total_connections', 0), 'active_connections'),
            }

            # 总流量：单进程取挂载点累加；分片取各 shard 上报的下行累计字节。
            data_bytes = sum(
                m.get('total_bytes', 0) for m in conn_stats.get('mounts', [])
                if isinstance(m, dict)
            )
            if not data_bytes and sharded:
                data_bytes = int(ntrip_stats.get('sent_bytes', 0) or 0)

            return {
                'timestamp': time.strftime('%Y-%m-%d %H:%M:%S'),
                'uptime': uptime,  # 数字格式的运行时间（秒）
                'uptime_str': self._format_uptime(uptime),
                'cpu_percent': round(stats.get('cpu_percent', 0), 1),
                'memory': {
                    'percent': round(getattr(memory_info, 'percent', 0), 1),
                    'used': getattr(memory_info, 'used', 0),
                    'total': getattr(memory_info, 'total', 0)
                },
                'network_bandwidth': {
                    'sent_rate': network_info.get('sent_rate', 0) if isinstance(network_info, dict) else 0,
                    'recv_rate': network_info.get('recv_rate', 0) if isinstance(network_info, dict) else 0,
                    'display': network_info.get('display', '') if isinstance(network_info, dict) else ''
                },
                'connections': {
                    'active': ntrip_stats.get('active_connections', 0),
                    'total': ntrip_stats.get('total_connections', 0),
                    'rejected': ntrip_stats.get('rejected_connections', 0),
                    'max_concurrent': ntrip_stats.get('max_connections', 0)
                },
                # 明确的计数口径，前端直接用，不再自己数密钥猜含义
                'counts': counts,
                'mounts': conn_stats.get('mounts', []),
                'users': conn_stats.get('users', []),
                'data_transfer': {
                    'total_bytes': data_bytes
                },
                # 转发器实时计数：dropped_bytes 持续增长说明有客户端跟不上
                'forwarder': self._get_forwarder_stats(),
                # 队列最老数据年龄：与连接 TTFB 分开，直接反映 RTCM 是否
                # 已经开始发送旧历元。分片模式下取各 shard 的保守最大值。
                'queue_age': {
                    'p50_ms': ntrip_stats.get('queue_age_p50_ms', 0),
                    'p95_ms': ntrip_stats.get('queue_age_p95_ms', 0),
                    'p99_ms': ntrip_stats.get('queue_age_p99_ms', 0),
                    'max_ms': ntrip_stats.get('queue_age_max_ms', 0),
                    'samples': ntrip_stats.get('queue_age_samples', 0),
                },
                # 分片明细视图的自检（单进程为 None）。排障时先看这里：
                # shards_reporting 掉到 0 = shard 没上报，mounts=0 = 视图空。
                'cluster_view': _cv_stats,
            }
        except Exception as e:
            logger.log_error(f"获取系统统计数据失败: {e}", exc_info=True)
            return {}

    @staticmethod
    def _get_forwarder_stats():
        """转发器计数（失败时返回空字典，不影响主接口）"""
        try:
            fw_stats = forwarder.get_stats() or {}
            fwd = fw_stats.get('forwarder', {})
            queue_info = fw_stats.get('send_queue', {})
            return {
                'active_clients': fwd.get('active_clients', 0),
                'total_bytes_sent': fwd.get('total_bytes_sent', 0),
                'dropped_bytes': fwd.get('dropped_bytes', 0),
                'failed_sends': fwd.get('failed_sends', 0),
                'disconnected_clients': fwd.get('disconnected_clients', 0),
                'send_queue_pending': queue_info.get('pending_clients', 0),
                'sender_threads': queue_info.get('sender_threads', 0),
            }
        except Exception:
            return {}
    
    def _calculate_network_bandwidth(self, current_stats):
        """计算网络带宽

        返回结构化数据（bytes/s），前端按 formatBytes(sent_rate) 展示；
        原来返回的是 "↑x Mbps ↓y Mbps" 字符串，而后端又按 dict 取值，
        结果页面上收发速率永远是 0。
        """
        now = time.time()
        if self.last_network_stats is None:
            self.last_network_stats = (current_stats, now)
            return {'sent_rate': 0, 'recv_rate': 0, 'sent_mbps': 0.0, 'recv_mbps': 0.0, 'display': '计算中...'}
        
        last_stats, last_time = self.last_network_stats
        time_diff = now - last_time
        if time_diff <= 0:
            return {'sent_rate': 0, 'recv_rate': 0, 'sent_mbps': 0.0, 'recv_mbps': 0.0, 'display': '计算中...'}
        
        bytes_sent_diff = max(0, current_stats.bytes_sent - last_stats.bytes_sent)
        bytes_recv_diff = max(0, current_stats.bytes_recv - last_stats.bytes_recv)
        
        sent_rate = bytes_sent_diff / time_diff          # bytes/s
        recv_rate = bytes_recv_diff / time_diff
        sent_mbps = (bytes_sent_diff * 8) / (time_diff * 1024 * 1024)
        recv_mbps = (bytes_recv_diff * 8) / (time_diff * 1024 * 1024)
        total_mbps = sent_mbps + recv_mbps
        
        self.last_network_stats = (current_stats, now)
        
        return {
            'sent_rate': sent_rate,
            'recv_rate': recv_rate,
            'sent_mbps': round(sent_mbps, 3),
            'recv_mbps': round(recv_mbps, 3),
            'display': f"↑{sent_mbps:.2f} Mbps ↓{recv_mbps:.2f} Mbps (总计: {total_mbps:.2f} Mbps)"
        }
    
    def _format_uptime(self, seconds):
        """格式化运行时间"""
        days = int(seconds // 86400)
        hours = int((seconds % 86400) // 3600)
        minutes = int((seconds % 3600) // 60)
        secs = int(seconds % 60)
        
        if days > 0:
            return f"{days}天 {hours}小时 {minutes}分钟"
        elif hours > 0:
            return f"{hours}小时 {minutes}分钟"
        else:
            return f"{minutes}分钟 {secs}秒"

    def _stop_ntrip_server(self):
        """停 NTRIP 数据面，并等 reactor 线程真正退出。

        epoll 模式下 `stop()` 会触发"排空 wbuf → teardown"，必须 join
        之后才能继续收尾，否则 forwarder 先被清掉会把在途数据掐断。
        """
        if not self.ntrip_caster:
            return
        try:
            self.ntrip_caster.stop()
        except Exception as e:
            logger.log_error(f'停止NTRIP服务器时出错: {e}')
            return
        th = getattr(self, 'ntrip_thread', None)
        if th is not None and th.is_alive():
            grace = float(getattr(config, 'IO_SHUTDOWN_GRACE', 10) or 10)
            th.join(timeout=grace + 5)

    def _main_loop(self):
        """主循环 - 监控服务状态"""
        while self.running:
            try:
                # 分片模式：回收/重启死掉的 shard（每秒一次，内部有退避）
                if self.supervisor is not None:
                    self.supervisor.poll()

                # 检查各服务状态
                if self.ntrip_caster and not self.ntrip_caster.running:
                    logger.log_error('NTRIP服务器意外停止')
                    break
                    
                if self.web_thread and not self.web_thread.is_alive():
                    logger.log_error('Web服务意外停止')
                    break
                
                # 短暂休眠避免CPU占用过高
                time.sleep(1)
                
            except Exception as e:
                logger.log_error(f"主循环异常: {e}", exc_info=True)
                break
    
    def _signal_handler(self, signum, _frame):
        """信号处理器

        第一次信号走优雅关闭；再收到一次说明关闭卡住了，直接强制退出，
        避免运维按两次 Ctrl+C 也退不出来。
        """
        if self.stopping:
            logger.log_warning(f'收到信号 {signum}，关闭已在进行中，强制退出')
            os._exit(1)
        logger.log_system_event(f'收到信号 {signum}，开始关闭所有服务')
        self.stop_all_services()
    
    def stop_all_services(self):
        """停止所有服务"""
        if self.stopping:
            logger.log_system_event('服务正在关闭中，避免重复调用')
            return
            
        self.stopping = True
        logger.log_system_event('正在关闭所有服务')
        
        try:
            self.running = False
            
            # 等待统计监控线程结束
            if self.stats_thread and self.stats_thread.is_alive():
                logger.log_system_event('正在停止统计监控线程')
                self.stats_thread.join(timeout=2)
            
            # 关闭顺序很重要：先停外部 relay（避免上游线程往已关闭通道写数据），
            # 再停转发器（关掉所有客户端/源站 socket），
            # 再停 NTRIP（此时 worker 的 recv/send 才会立即返回），最后停 Web。
            #
            # **epoll 模式要反过来**：数据面只有一个 reactor，先停 forwarder
            # 会通过 close 钩子把客户端全关掉，reactor 的"停机前把 wbuf 推完"
            # 就没东西可推了——现场表现是重启瞬间末帧被截断。所以 epoll 下
            # 先让 reactor 自己排空退出，再收尾 forwarder。
            epoll_mode = getattr(config, 'IO_MODE', 'thread') == 'epoll'
            try:
                from src import external_caster
                external_caster.get_manager().stop()
            except Exception as e:
                logger.log_error(f'停止外部 Caster 时出错: {e}')

            if epoll_mode:
                self._stop_ntrip_server()
                try:
                    forwarder.stop_forwarder()
                except Exception as e:
                    logger.log_error(f'停止数据转发器时出错: {e}')
            else:
                try:
                    forwarder.stop_forwarder()
                except Exception as e:
                    logger.log_error(f'停止数据转发器时出错: {e}')
                self._stop_ntrip_server()
            
            # 停止Web管理器
            if self.web_manager:
                try:
                    # 先停所有 Web 解析订阅（线程按挂载点复用，可能不止一个），
                    # 再停推送循环
                    try:
                        self.web_manager.parser_registry.shutdown()
                    except Exception as e:
                        logger.log_error(f'停止Web解析订阅时出错: {e}')
                    self.web_manager.stop_rtcm_parsing()
                except Exception as e:
                    logger.log_error(f'停止Web管理器时出错: {e}')

            # 最后收 shard 子进程：**必须在 Web 之后**，否则运维在关闭过程中
            # 打开管理页会看到"0 个分片在跑"，以为只是前端抽风。
            if self.supervisor is not None:
                try:
                    self.supervisor.shutdown(
                        grace=float(getattr(config, 'IO_SHUTDOWN_GRACE', 10) or 10) + 5)
                except Exception as e:
                    logger.log_error(f'停止分片子进程时出错: {e}')
                self.supervisor = None
            
            logger.log_system_event('所有服务已关闭')
            
        except Exception as e:
            logger.log_error(f'关闭服务时发生异常: {e}')
        finally:
            # 关闭完成后保持 stopping=True，后续信号直接走强制退出分支
            pass

# 全局服务器实例
server = None

def get_server_instance():
    """获取服务器实例"""
    return server

def _run_shard_worker() -> int:
    """exec 起来的 shard 进程入口（只有一个数据面，没有 Web）。

    这里**绝不能**调 `check_environment()`：它会 bind 2101/5757 来做端口探测，
    而此刻 master 的 Web 正在 5757 上监听 —— 探测必然失败并 `sys.exit(1)`，
    于是"shard 一重启就立刻退出"，看起来像配置坏了。
    """
    config.init_config()
    try:
        os.makedirs(config.LOG_DIR, exist_ok=True)
        Path(config.DATABASE_PATH).resolve().parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        sys.stderr.write(f'shard worker: 无法创建目录: {exc}\n')

    from src import ntrip_bus
    from src.shard_supervisor import shard_child_main

    shards = max(2, int(args.shard_count or 0)
                 or int(getattr(config, 'IO_SHARDS', 1) or 1))
    ns = args.bus_namespace or ntrip_bus.bus_namespace(
        int(getattr(config, 'NTRIP_PORT', 2101) or 2101),
        str(getattr(config, 'DATABASE_PATH', '') or ''))
    pin = int(getattr(config, 'IO_SOURCE_PIN', 0) or 0)
    if pin < 0 or pin >= shards:
        pin = 0
    return shard_child_main(int(args.shard_worker), shards, ns, pin,
                            expected_parent=int(args.master_pid or 0))


def main():
    """主函数"""
    global server
    # 分片工作进程：master 用 exec 拉起的全新进程，走独立入口。
    # 必须放在最前面——它不打印横幅、不检查端口、不起服务。
    if args.shard_worker is not None:
        sys.exit(_run_shard_worker())
    try:
        # 设置日志
        setup_logging()
        
        # 打印启动信息
        print_banner()
        
        # 初始化配置（必须先于环境检查，否则环境变量 NTRIP_PORT/WEB_PORT 的覆盖不会生效）
        config.init_config()
        logger.log_system_event('配置初始化完成')

        # 检查环境
        check_environment()

        # ---- 多进程分片：fork 必须发生在这里 ----
        # 此刻进程里只有日志 handler，没有线程、没有 SQLite 连接、没有业务
        # socket —— 这是唯一安全的 fork 点。往后再 fork 会继承线程与锁状态，
        # 症状是"子进程启动后立刻卡死且没有日志"。
        supervisor = None
        _shards = int(getattr(config, 'IO_SHARDS', 1) or 1)
        if _shards > 1:
            from src import ntrip_bus
            if not ntrip_bus.bus_available():
                logger.log_warning(
                    f'配置了 shards={_shards}，但当前平台没有 unix dgram 总线'
                    f'（Windows），本次按单进程运行')
            elif getattr(config, 'IO_MODE', 'thread') != 'epoll':
                logger.log_warning(
                    f'配置了 shards={_shards}，但 [io] mode={config.IO_MODE}；'
                    f'分片只支持 epoll，本次按单进程运行')
            else:
                from src.shard_supervisor import ShardSupervisor
                # pin 必须是一个真实存在的 shard 下标。配错（>= shards，或负数）
                # 的后果不是"降级"，而是**所有源站都被交接给一个不存在的进程**：
                # 每个 SOURCE 都会落到 sendmsg 成功、无人接管的分支上，接收机
                # 只能按退避表 2/4/12/22s 反复重连，日志里却只看到"交接成功"。
                _pin = int(getattr(config, 'IO_SOURCE_PIN', 0) or 0)
                if _pin < 0 or _pin >= _shards:
                    logger.log_warning(
                        f'[io] source_pin={_pin} 越界（shards={_shards}），已回落到 0')
                    config.IO_SOURCE_PIN = 0
                supervisor = ShardSupervisor(_shards, config.IO_SOURCE_PIN)
                supervisor.fork_children()

        # 创建服务器实例并启动所有服务
        server = ServiceManager()
        server.supervisor = supervisor
        globals()['server'] = server  # 设置全局变量
        server.start_all_services()
        
    except KeyboardInterrupt:
        logger.log_system_event('收到中断信号，正在关闭服务')
    except Exception as e:
        logger.log_error(f"启动失败: {e}", exc_info=True)
        sys.exit(1)
    finally:
        if server:
            server.stop_all_services()
        logger.log_system_event('程序已退出')
        logger.shutdown_logging()

if __name__ == '__main__':
    main()
