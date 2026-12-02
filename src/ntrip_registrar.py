"""源站 / 下载客户端的注册决策层（thread 与 epoll 共用）。

## 这层解决什么问题

`handle_upload` / `handle_download` 里混了三件事：

1. **业务决策**：挂载点合不合法、占用没占用、账号对不对、能不能占槽位；
2. **副作用登记**：连接管理器记账、forwarder 加客户端、外部 relay 占号；
3. **IO**：把响应 `sendall` 出去，然后进入读循环。

epoll 化只应替换第 3 件。如果直接复制一份业务判断到 reactor，两份代码
一定会分叉（顺序不同、回滚漏一步、日志文案不同），而这类 bug 在
万级压测里表现为"偶发 401/404"，几乎无法复现。

所以这里把 1+2 抽成 `SourceRegistrar` / `ClientRegistrar`：
输入是纯数据（ip、user-agent、auth header…），输出是 `Decision`
（放行还是拒绝、要回什么字节、失败了要回滚什么），**不碰 socket 的收发**。

## Decision 的回滚契约

注册失败时，本层**已经**把占用的资源按逆序回滚干净（槽位、client、relay）。
调用方拿到 `ok=False` 只需要把 `response` 发出去然后关连接，不需要再做清理。
这样"两条路径各自漏一步回滚"的可能性被彻底消掉。
"""

import re

from . import cluster_state
from . import config
from . import connection
from . import forwarder
from . import logger
from . import ntrip_auth
from . import ntrip_response
from .logger import log_debug, log_error, log_info, log_warning


# 挂载点名白名单：直接来自请求路径，若不校验会原样进入在线列表并渲染到页面
MOUNT_NAME_RE = re.compile(r'^[A-Za-z0-9_-]{1,50}$')

# SOURCETABLE 的挂载点列表路径
SOURCETABLE_PATHS = ('/', '', '/sourcetable')


class TakeoverError(Exception):
    """同 IP 重连接管失败：reactor 未能回收旧会话。

    此时**必须放弃本次注册**并要求源站重试，绝不能退回"按名删记录 + 加新记录"
    —— 那会让在线记录指向一个已经关掉的 socket（管理页显示在线、实际没有数据），
    而且旧会话仍活着时会撞上"迟到判定被 409 拒绝"，源站要等到旧会话自己超时
    （默认 600s）才可能接回来。
    """


class Decision:
    """注册结果。

    `response` 是**已经构造好的字节**，调用方只负责发；`close_after=True`
    表示发完就关（错误、sourcetable、单次请求），否则进入流式状态。
    """

    __slots__ = ('ok', 'response', 'close_after', 'reason', 'mount', 'username',
                 'connection_id', 'client_info', 'ext_acquired', 'ext_holder',
                 'is_external', 'mount_connection_established')

    def __init__(self, ok, response=b'', close_after=True, reason='', mount='',
                 username='', connection_id=None, client_info=None,
                 ext_acquired=False, ext_holder='', is_external=False,
                 mount_connection_established=False):
        self.ok = ok
        self.response = response
        self.close_after = close_after
        self.reason = reason
        self.mount = mount
        self.username = username
        self.connection_id = connection_id
        self.client_info = client_info
        self.ext_acquired = ext_acquired
        self.ext_holder = ext_holder
        self.is_external = is_external
        self.mount_connection_established = mount_connection_established

    def __repr__(self):
        return (f"Decision(ok={self.ok}, reason={self.reason!r}, "
                f"mount={self.mount!r}, close_after={self.close_after})")


def _reject(ntrip_version, code, message, protocol_type='ntrip2_0',
            reason='', mount='', username='') -> Decision:
    return Decision(False,
                    response=ntrip_response.error_response(
                        ntrip_version, code, message, protocol_type=protocol_type),
                    close_after=True, reason=reason or message, mount=mount,
                    username=username)


def _challenge(ntrip_version, message, protocol_type='ntrip2_0',
               reason='', mount='', username='') -> Decision:
    return Decision(False,
                    response=ntrip_response.auth_challenge(
                        ntrip_version, message, protocol_type=protocol_type),
                    close_after=True, reason=reason or message, mount=mount,
                    username=username)


def _line_mount(line: str) -> str:
    """从一行 STR 里取挂载点名（第 2 个字段）。取不到返回空串。"""
    parts = (line or '').split(';')
    return parts[1].strip() if len(parts) > 1 else ''


def merge_sourcetable_lines(local_lines, cluster_lines=None,
                            online_names=None, default_builder=None):
    """合成 SOURCETABLE 的 STR 行：本地 → 集群缓存 → 在线兜底。

    分片下每个 shard 只知道自己那份 STR（只有持有源站的进程有），客户端
    按 SO_REUSEPORT 随机落 shard，所以必须把 master 汇总的全站行也带上，
    否则 3/4 的连接会拿到一张只有 CAS+NET 的表。

    三段优先级（与单进程"本地优先"口径一致）：
    1. `local_lines`：本进程真正持有源站的行（内容最新，优先）；
    2. `cluster_lines`：master 汇总的其他 shard 的行（`{name: line}`）；
    3. `online_names`：集群说在线、但两边都还没有 STR 的名字（源站刚连上，
       明细还没到）—— 用默认模板补一行。**不能省略**：客户端拿到表才知道
       有这个挂载点，否则这一两秒里它连挂载点都不存在。
    """
    out = []
    seen = set()
    for line in local_lines or ():
        name = _line_mount(line)
        if name:
            if name in seen:
                continue
            seen.add(name)
        out.append(line)

    for name, line in (cluster_lines or {}).items():
        if not name or name in seen or not line:
            continue
        out.append(line)
        seen.add(name)

    builder = default_builder or (lambda n: connection.build_default_str(
        n, {'mount_name': n}, log=False))
    for name in online_names or ():
        if not name or name in seen:
            continue
        out.append(builder(name))
        seen.add(name)
    return out


def build_sourcetable_content(mount_list=None):
    """CAS + NET + STR 行，纯文本（不含 HTTP/SOURCETABLE 头）。

    `mount_list` 为 None 时用本进程的在线表（thread 模式、单进程行为不变）；
    分片下由 reactor 传入 `merge_sourcetable_lines(...)` 的结果。
    """
    if mount_list is None:
        mount_list = connection.generate_mount_list()

    cas_line = (f"CAS;{config.APP_AUTHOR};{config.NTRIP_PORT};{config.APP_NAME};"
                f"{config.APP_AUTHOR};0;{config.CASTER_COUNTRY};"
                f"{config.CASTER_LATITUDE};{config.CASTER_LONGITUDE};"
                f"{config.HOST};0;{config.APP_WEBSITE}")
    net_line = (f"NET;{config.APP_AUTHOR};{config.APP_AUTHOR};B;"
                f"{config.CASTER_COUNTRY};{config.APP_WEBSITE};"
                f"{config.APP_WEBSITE};{config.APP_CONTACT};none")

    lines = [cas_line, net_line]
    lines.extend(mount_list)
    return '\r\n'.join(lines) + '\r\n' if lines else '\r\n'


class SourceRegistrar:
    """源站上传注册（挂载点占用 + 账号校验 + 记账）。"""

    def __init__(self, db_manager):
        self.db_manager = db_manager
        # 同 IP 重连的"接管钩子"，由 reactor 注入（thread 模式没有，也不需要：
        # thread 模式关掉旧 socket 旧 handler 就会自己退出）。
        self._replace_hook = None

    def set_replace_hook(self, fn):
        """注入接管钩子 `fn(mount, client_ip) -> bool`。

        返回 True 表示**旧会话已由 reactor 真正回收**（selector 已注销、
        socket 已关、会话表已摘）。此时必须改用 `replace_existing=True`
        登记新记录——不能再 `remove_mount_connection`，那条路会把该挂载点的
        **全部下游订阅**一起踢掉（实测一次重连踢掉 600+，它们重连时正赶上
        记录被摘的空窗，于是全部 404）。
        """
        self._replace_hook = fn

    def _take_over(self, mount, client_ip):
        """同 IP 重连：先真正回收旧源站，再让新连接登记。

        顺序不能反。旧实现是 `remove_mount_connection` + `add_mount_connection`：
        记录换了，但旧会话在 reactor 里还活着、还在往**同一个挂载点缓冲区**
        写数据 —— 两条源站的 RTCM 帧会交错，接收机直接解不出定位。

        返回 True 表示"旧会话已回收，请用 replace_existing=True 登记"；
        返回 False 表示没有接管钩子（thread 模式），已按旧行为摘掉记录；
        接管失败抛 `TakeoverError`（调用方回 503 让源站重试）。
        """
        hook = self._replace_hook
        if hook is None:
            # thread 模式：没有会话表可接管，关 socket 就等于杀旧 handler
            connection.get_connection_manager().remove_mount_connection(
                mount, "相同IP重复连接")
            return False
        try:
            done = hook(mount, client_ip)
        except Exception as exc:
            raise TakeoverError(str(exc)) from exc
        if not done:
            raise TakeoverError("reactor 未能回收旧源站会话")
        return True

    def register(self, path, client_ip, user_agent='Unknown',
                 ntrip_version='1.0', protocol_type='ntrip1_0',
                 auth_header='', ntrip1_password='', client_socket=None) -> Decision:
        try:
            mgr = connection.get_connection_manager()
            # 与旧实现一致：每次源站接入前先把僵尸连接清一遍
            mgr.cleanup_zombie_connections()
            mgr.force_refresh_connections()

            mount = (path or '').lstrip('/')
            if not mount:
                return _reject(ntrip_version, 400, "Missing mount point",
                               protocol_type, reason='missing_mount')
            if not MOUNT_NAME_RE.match(mount):
                log_warning(f"拒绝非法挂载点名称 {client_ip}: {mount[:50]!r}")
                return _reject(ntrip_version, 400, "Invalid mount point name",
                               protocol_type, reason='invalid_mount', mount=mount[:50])

            same_ip_duplicate = False
            if mgr.is_mount_online(mount):
                existing = mgr.get_mount_info(mount)
                if existing and existing['ip_address'] != client_ip:
                    log_warning(
                        f"挂载点 {mount} 已被 {existing['ip_address']} 占用，"
                        f"拒绝来自 {client_ip} 的连接")
                    return _reject(
                        ntrip_version, 409,
                        f"Mount point {mount} is already online from "
                        f"{existing['ip_address']}",
                        protocol_type, reason='mount_occupied', mount=mount)
                if existing and existing['ip_address'] == client_ip:
                    log_warning(f"检测到相同IP({client_ip})的重复连接，"
                                f"回收旧会话后接管挂载点 {mount}")
                    same_ip_duplicate = True

            auth = ntrip_auth.verify_user(
                self.db_manager, protocol_type, mount, auth_header,
                request_type='upload', ntrip1_password=ntrip1_password,
                client_address=(client_ip, 0))
            if not auth.ok:
                log_warning(f"源站认证失败 {client_ip}: mount={mount}, {auth.message}")
                return _challenge(ntrip_version, auth.message, protocol_type,
                                  reason='auth_failed', mount=mount)

            # 接管必须放在认证**之后**：认证失败就原样保留旧源站，
            # 不能因为一个冒名/错密码的重连把在线流打断。
            replaced = False
            if same_ip_duplicate:
                try:
                    replaced = self._take_over(mount, client_ip)
                except TakeoverError as exc:
                    log_warning(f"挂载点 {mount} 同 IP 重连未能接管旧会话，"
                                f"要求源站重试: {exc}")
                    return _reject(
                        ntrip_version, 503,
                        "Caster busy replacing the previous source, retry later",
                        protocol_type, reason='takeover_failed', mount=mount,
                        username=auth.username or '')

            ok, message = mgr.add_mount_connection(
                mount, client_ip, user_agent, ntrip_version, client_socket,
                replace_existing=replaced)

            if not ok:
                log_warning(f"挂载点 {mount} 连接被拒绝: {message}")
                if replaced:
                    # 旧会话已经被回收，这条记录指向的是已关闭的 socket：
                    # 留着会让挂载点"看起来在线、实际没数据"，必须摘掉
                    mgr.remove_mount_connection(mount, "接管后登记失败")
                return _reject(ntrip_version, 409, message, protocol_type,
                               reason='mount_register_failed', mount=mount)

            log_info(f"挂载点 {mount} 已成功添加到连接管理器")
            logger.log_mount_operation(
                'upload_connected', mount, auth.username or mount)

            return Decision(True,
                            response=ntrip_response.upload_success(ntrip_version),
                            close_after=False, reason='ok', mount=mount,
                            username=auth.username or mount,
                            mount_connection_established=True)

        except Exception as exc:
            log_error(f"源站注册异常: {exc}", exc_info=True)
            return _reject(ntrip_version, 500, "Internal Server Error",
                           protocol_type, reason='exception')


class ClientRegistrar:
    """下载客户端注册（认证模式 + 可用性 + 限流占位 + relay 占号）。"""

    def __init__(self, db_manager):
        self.db_manager = db_manager

    def can_decide_inline(self, path, client_ip='') -> bool:
        """这条订阅能不能在 reactor 线程里直接判完，不进认证工作池。

        只有"免认证的匿名订阅 + 挂载点此刻在线"才满足：

        * `auth_mode=upload_only` 且用户名解析成匿名占位名 → 不查 users 表、
          不做 PBKDF2；
        * 挂载点内存里在线 → 注册路径里的"库中是否存在"判定本来就会被跳过。

        其余情况一律留在池里：`full` 模式要撞 SQLite + 一万轮哈希；离线挂载点
        要查库区分 404 / 404-offline；外部 relay 要占号。**reactor 线程碰数据库
        是硬红线**，所以这里只放行"确定不碰库"的那一条。

        为什么要这条快路径：epoll 下走池子要经历 提交队列 → worker → 回投
        reactor 两次线程切换（外加两次 GIL 往返）。`.20` 实测每条订阅的建连
        成本 3.6ms，12,000 条按 300/s 爬坡时池子只能完成 7,500 条（其余 30 秒
        超时）；同样的负载改内联后 **12,000 条全部建成、零失败**。
        """
        mount = (path or '').lstrip('/')
        if not MOUNT_NAME_RE.match(mount):
            return True          # 非法名字：纯字符串判定，不碰库
        from .ntrip import resolve_download_auth
        need_verify, _anon_user, _mode = resolve_download_auth(
            mount, '', client_ip)
        if need_verify:
            return False
        # 离线 → 要查库区分 404 与 404-offline，必须回池子。
        # 在线判定走 ClusterState：多进程下这里是"本地视图"（由总线维护），
        # 单进程下就是 connection 的内存表（read-through，零行为变化）。
        return cluster_state.get_cluster_state().mount_online(mount)

    def register(self, path, client_ip, user_agent='Unknown',
                 ntrip_version='1.0', protocol_type='ntrip2_0',
                 auth_header='', client_socket=None) -> Decision:
        ext = None
        ext_acquired = False
        connection_id = None
        client_info = None
        mount = ''
        username = ''

        try:
            mount = (path or '').lstrip('/')
            if not MOUNT_NAME_RE.match(mount):
                return _reject(ntrip_version, 400, "Invalid mount point name",
                               protocol_type, reason='invalid_mount')

            # 认证模式：full 校验密码；upload_only 用占位用户名记账
            from .ntrip import resolve_download_auth, download_reserve_policy
            need_verify, anon_user, _mode = resolve_download_auth(
                mount, auth_header, client_ip)

            if need_verify:
                auth = ntrip_auth.verify_user(
                    self.db_manager, protocol_type, mount, auth_header,
                    request_type='download', client_address=(client_ip, 0))
                if not auth.ok:
                    return _challenge(ntrip_version, auth.message, protocol_type,
                                      reason='auth_failed', mount=mount)
                username = auth.username
            else:
                username = anon_user
                log_debug(f"下载免认证放行 (auth_mode=upload_only): mount={mount}, "
                          f"客户端={client_ip}")

            # 挂载点存在性判定：在线挂载点**不查库**。
            #
            # 源站注册时已经校验过"DB 里有这条配置"并把挂载点登记进内存表，
            # 所以「内存显示在线」本身就是"DB 里存在"的充分证据。
            # 而 epoll 下订阅注册跑在 4 个认证线程里，12,000 个客户端重连
            # 会排 12,000 次 SQLite 查询 —— 实测把建连尾延迟拖到 5 秒。
            # 离线路径（外部 relay / 真下线）才需要查库区分 404 与 404-offline。
            online = cluster_state.get_cluster_state().mount_online(mount)
            if not online and not self.db_manager.check_mount_exists_in_db(mount):
                return _reject(ntrip_version, 404, "Mount point not found",
                               protocol_type, reason='mount_not_found', mount=mount)

            if config.EXTERNAL_CASTER_ENABLED:
                from . import external_caster
                ext = external_caster.get_manager()
            is_external = not online
            if is_external and not (ext and ext.is_mount_available(mount)):
                # 限频：源站闪断一次，几千个订阅同时重连会刷出几千行同样的
                # 404（实测 250 行/s）。按挂载点每 60s 一条，并播报被抑制数。
                logger.log_reject_sampled(
                    ('mount_offline', mount),
                    f"拒绝订阅离线挂载点 {mount} (客户端 {client_ip})")
                return _reject(ntrip_version, 404, "Mount point is offline",
                               protocol_type, reason='mount_offline', mount=mount)

            user_limit, ip_limit, _policy = download_reserve_policy()
            # 限流走 ClusterState：多进程下这是共享计数（跨 shard 全局生效），
            # 单进程下原样转给 connection.try_reserve_slot。
            # 只允许在认证线程调用 —— reactor 线程碰它是硬红线。
            ok, reserve_error, connection_id = \
                cluster_state.get_cluster_state().reserve(
                    username, mount, client_ip,
                    user_agent=user_agent, protocol_version=ntrip_version,
                    client_socket=None, limit=user_limit, ip_limit=ip_limit)
            if not ok:
                log_warning(
                    f"拒绝订阅: 用户 {username} 连接数超限 "
                    f"(用户上限 {user_limit or '不限'}, IP 上限 {ip_limit or '不限'}), "
                    f"挂载点 {mount}, 客户端 {client_ip}")
                return _challenge(
                    ntrip_version,
                    reserve_error or f"User connection limit exceeded (max: {user_limit})",
                    protocol_type, reason='limit_exceeded', mount=mount,
                    username=username)

            # 200 响应作为首包交给 forwarder 的发送队列：
            # 不能由 reactor 先 send，否则与发送线程抢写同一 socket 会串包
            header_bytes = ntrip_response.download_success(
                ntrip_version, protocol_type=protocol_type)

            try:
                client_info = forwarder.add_client(
                    client_socket, username, mount, user_agent, (client_ip, 0),
                    ntrip_version, connection_id, initial_data=header_bytes)
            except Exception as exc:
                log_error(f"添加客户端失败: {exc}", exc_info=True)
                client_info = None

            if not client_info:
                cluster_state.get_cluster_state().release(username, connection_id)
                return _reject(ntrip_version, 500, "Failed to add client",
                               protocol_type, reason='add_client_failed',
                               mount=mount, username=username)

            if is_external and ext:
                holder = f'ntrip:{connection_id}'
                if not ext.acquire(mount, holder):
                    forwarder.remove_client(client_info)
                    cluster_state.get_cluster_state().release(username, connection_id)
                    return _reject(ntrip_version, 503,
                                   "External relay busy or unavailable",
                                   protocol_type, reason='relay_busy', mount=mount,
                                   username=username)
                ext_acquired = True

            return Decision(True, response=b'', close_after=False, reason='ok',
                            mount=mount, username=username,
                            connection_id=connection_id, client_info=client_info,
                            ext_acquired=ext_acquired,
                            ext_holder=f'ntrip:{connection_id}' if ext_acquired else '',
                            is_external=is_external)

        except Exception as exc:
            log_error(f"客户端注册异常: {exc}", exc_info=True)
            # 逆序回滚，保证不泄漏槽位 / 客户端 / relay
            try:
                if ext_acquired and ext:
                    ext.release(mount, f'ntrip:{connection_id}')
            except Exception:
                pass
            try:
                if client_info:
                    forwarder.remove_client(client_info)
            except Exception:
                pass
            try:
                if connection_id:
                    cluster_state.get_cluster_state().release(username, connection_id)
            except Exception:
                pass
            return _reject(ntrip_version, 500, "Internal Server Error",
                           protocol_type, reason='exception', mount=mount)
