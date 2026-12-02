# NTRIPcaster 配置说明书

本文对应两个文件：

- `config.ini.example` —— 主配置文件模板，安装时会被复制成 `config.ini`
- `.env.example` —— 环境变量模板，用于覆盖配置文件里的值

看完本文你应该能回答三个问题：**这个开关默认是开还是关、它管什么、我该不该动它**。

## 目录

- [一分钟上手](#一分钟上手)
- [开关速查表（重点）](#开关速查表重点)
- [逐段配置说明](#逐段配置说明)
- [常见场景配方](#常见场景配方)
- [环境变量覆盖速查](#环境变量覆盖速查)
- [踩坑清单](#踩坑清单)

---

## 一分钟上手

```bash
cp config.ini.example config.ini
# 至少改这两项：
#   [security] secret_key   —— 留空则首次启动自动生成并落盘
#   [admin] password        —— 登录后立即改掉
```

**优先级**：环境变量 > `config.ini` > 代码内置默认值。

**生效方式**：配置只在启动时读取，改完必须 `systemctl restart 2rtk`（或重启容器）。`systemctl reload` 不会重新加载配置。

**升级时补新键**：`update.sh` 不会覆盖你的 `config.ini`，新版本新增的配置项不会自己出现。用随包提供的脚本补齐（只补缺的键，已有值一个都不动）：

```bash
sudo /opt/2rtk/venv/bin/python /opt/2rtk/scripts/merge_config.py --apply \
    --config /etc/2rtk/config.ini --example /opt/2rtk/config.ini.example
sudo systemctl restart 2rtk
```

**注意**：同一个段里出现重复键（例如两行 `demo_mode`）会导致程序启动失败。

---

## 开关速查表（重点）

这张表列出所有 true/false 类开关和几个枚举型开关。**"默认"列以 `config.ini.example` 为准**（安装包复制的就是它）。

### 认证与安全

| 配置项 | 默认 | 状态 | 作用 | 什么时候改 |
|---|---|---|---|---|
| `[ntrip] auth_mode` | `full` | 枚举 | 下载侧认证模式。`full` = 上传下载都校验密码；`upload_only` = 只校验源站上传，下载放开 | 公网差分开放服务改 `upload_only`；按账号鉴权/计费保持 `full` |
| `[ntrip] download_enforce_user_binding` | `false` | 关 | 是否强制"用户只能拉自己绑定的挂载点" | 需要按挂载点分权限时开 |
| `[web] public_access` | `false` | 关 | 未登录访客能否看总览/实时数据并发起解析（走 `/api/public/`，不下发用户明细和源站 IP） | 想把数据页开放给所有人时开 |
| `[security] demo_mode` | `false` | 关 | 演示模式：后台只能新增用户/挂载点、启停解析；改/删/改密码/重启一律 403 | 仅对外公开的演示站开；**生产实例千万别开** |
| `[security] session_cookie_secure` | `false` | 关 | Session Cookie 加 `Secure` 标志 | 全站 HTTPS 时开 |
| `[security] trust_proxy_headers` | `false` | 关 | 是否信任 `X-Forwarded-For` 取客户端 IP | 只在确实位于 Nginx 等可信反代后面时开，否则客户端可伪造 IP |

### Web 管理界面

| 配置项 | 默认 | 状态 | 作用 | 什么时候改 |
|---|---|---|---|---|
| `[web] enabled` | `true` | 开 | Web 面板总开关。关闭后不导入 Flask（省约 27MB 内存）、不监听 5757 | 纯转发节点 / 边缘节点 / 压测时关 |
| `[websocket] enabled` | `true` | 开 | Web 实时推送（SocketIO） | 一般保持开 |
| `[development] debug_mode` | `false` | 关 | Flask 调试模式 | 生产必须关 |

### 外部 Caster（拉取与中继上游）

| 配置项 | 默认 | 状态 | 作用 | 什么时候改 |
|---|---|---|---|---|
| `[external_caster] enabled` | `false` | 关 | **后端总闸**。关闭时连接口都不注册，访问 `/api/external-casters*` 直接 404 | 需要从中转站拉流时开 |
| `[external_caster] ui_enabled` | `false` | 关 | 前端"外部 Caster"设置页入口。后端照常工作，只是界面不显示 | 管理员需要在面板上配置时开 |
| `[external_caster] account_pool` | `true` | 开 | 账号池：每条外部源可配多个账号轮换，租约到期自动回收 | 一般保持开 |
| `[external_caster] gga_forward` | `false` | 关 | 是否周期重发缓存的最后一条 GGA（NMEA 定位语句）给上游 | 上游要求 NMEA 时才开 |
| `[external_caster] location_share` | `false` | 关 | 是否向上游共享位置 | 按需开 |
| `[external_caster] ua_pool_enabled` | `true` | 开 | 出站 User-Agent 标识池，随机使用常见厂商标识，与账号绑定 | 上游按 UA 限流时可关 |
| `[external_caster] ua_allow_browser` | `false` | 关 | 浏览器/爬虫类标识是否进池 | 一般保持关（容易被上游封） |

> **重要**：`enabled=false` 时，前端看不到外部 Caster 面板，API 返回 `{"error":"Not found"}`，
> 这不是数据丢了 —— 数据库里的源和挂载点都还在，只是总闸没开。

### 数据面 IO

| 配置项 | 默认 | 状态 | 作用 | 什么时候改 |
|---|---|---|---|---|
| `[io] mode` | `thread` | 枚举 | 数据面模型。`thread` = 每连接一线程（旧行为）；`epoll` = 单 reactor 事件驱动；`auto` = Linux 用 epoll | **安装包 `install.sh` 会改成 `epoll`**；手改配置时显式写 `epoll`；回退写 `thread` |
| `[io] shards` | `1` | 枚举 | 多进程分片数。1 = 单进程；>1 = master + N shard | 需要超过单进程约 8000 连接时开（前提是 Linux + epoll） |
| `[io] edge_triggered` | `false` | 关 | epoll 边缘触发。对读写循环要求更严格 | 非必要不开 |
| `[io] auth_in_threadpool` | `true` | 开 | 认证丢线程池，reactor 不碰数据库 | 强烈建议保持开 |
| `[io] auth_inline_anon` | `true` | 开 | 匿名订阅在 reactor 内联判定（不查库、不进池），决定建连速率 | 压测对照实验才关 |
| `[io] stats_write_path` | `true` | 开 | 写路径诊断计数器，每连接只增几个整数 | 排查 EPOLLOUT 空转时用 |
| `[io] write_backoff_base` | `0.0` | 关（=0） | 写侧退避基数，大于 0 才启用 EPOLLOUT 退避 | 排查写空转时可试 `0.02` |
| `[io] stats_dump_path` | 空 | 关 | SIGUSR1 落盘统计路径 | 排障时设 `/tmp/2rtk_write_stats.json` |
| `[io] dump_source` | 空 | 关 | 把源站原始字节写文件，用于逐帧比对丢帧 | 排障时开，平时关（费磁盘） |
| `[logging] log_frequent_status` | `false` | 关 | 记录高频状态日志 | 一般保持关 |
| `[tcp] keepalive_enabled` | `true` | 开 | TCP keepalive | 一般保持开 |
| `[payment]` 二维码 | 空 | 关 | 管理端收款码，留空不显示 | 按需填 |

---

## 逐段配置说明

### `[app]` / `[caster]` —— 展示信息

| 配置项 | 默认 | 作用 |
|---|---|---|
| `name` / `description` / `author` / `contact` / `website` | 见示例 | Web 面板与接口里显示的应用信息 |
| `version` | `2.4.0` | **运行期以 `VERSION` 文件为准**，这里只是老部署兜底 |
| `country` / `latitude` / `longitude` | `CHN` / `25.2034` / `110.2775` | 写入 SOURCETABLE 的 STR 记录，给客户端看站点位置 |

### `[network]` / `[ntrip]` —— 连接与协议

| 配置项 | 默认 | 作用 |
|---|---|---|
| `host` | `0.0.0.0` | 监听地址 |
| `port` | `2101` | NTRIP 端口 |
| `max_connections` | `20000` | 总连接上限（安装包会按机器内存调小） |
| `max_connections_per_ip` | `0`（不限） | 单 IP 并发上限，`upload_only` 下做 IP 维度保护 |
| `buffer_size` / `max_buffer_size` | `81920` / `655360` | 单连接缓冲与上限（字节） |
| `supported_versions` / `default_version` | `1.0,2.0` / `1.0` | 支持的 NTRIP 协议版本与默认版本 |
| `max_users_per_mount` / `max_user_connections_per_mount` | `3000` / `3000` | 单挂载点订阅数上限（防单用户多开互踢） |
| `max_connections_per_user` | `3` | 单用户连接数；`upload_only` 下不生效 |
| `anonymous_download_username` | `anonymous` | `upload_only` 下下载连接统一记这个占位名 |
| `mount_timeout` / `client_timeout` / `connection_timeout` | `1800` / `300` / `1800` | 源站/客户端/连接超时（秒） |
| `connection_idle_prune` | `600` | 残留连接老化清理阈值（秒），0 = 用 `connection_timeout` |
| `connection_reconcile_interval` | `60` | 巡检对账间隔（秒，最小 10），兜住断开漏删 |

> **`upload_only` 的行为要特别注意**：下载不校验密码，所有下载连接统一记为 `anonymous`，
> 管理页的"在线账号"会全部显示离线 —— 这是设计如此，不是故障。要看到真实在线账号必须切回 `full`。

### `[web]` —— Web 面板

| 配置项 | 默认 | 作用 |
|---|---|---|
| `port` | `5757` | Web 端口 |
| `realtime_push_interval` / `page_refresh_interval` | `3` / `30` | 实时推送间隔 / 页面刷新间隔（秒） |
| `max_web_parsers` | `4` | 同时解析的挂载点上限（RTCM 解析吃 CPU，单线程约 10%~15% 单核） |
| `parser_client_ttl` / `parser_grace_seconds` | `45` / `5` | 解析订阅心跳超时 / 退订宽限（秒） |
| `parser_ip_rate_per_minute` | `10` | 单 IP 每分钟发起解析次数上限，0 = 不限 |

### `[external_caster]` —— 上游拉取与中继

前两个开关见上面的速查表。其余关键项：

| 配置项 | 默认 | 作用 |
|---|---|---|
| `str_refresh` / `str_backoff_max` / `str_jitter` | `21600` / `86400` / `0.10` | STR 表刷新周期（6 小时）、失败退避上限、抖动。频繁拉取容易被上游封 IP |
| `str_demand_cooldown` / `str_negative_ttl` | `900` / `600` | 按需刷新冷却 / 负缓存（秒），防上游反复探测 |
| `connect_timeout` / `read_timeout` | `5` / `20` | 上游连接/读取超时（秒） |
| `max_relays` / `max_relays_per_source` / `max_subscribers_per_mount` | `8` / `4` / `200` | 三级 relay 限额：全进程 / 单源 / 单挂载点 |
| `relay_grace` / `relay_idle` | `5` / `60` | 最后订阅者离开宽限 / 空闲断连（秒） |
| `max_str_bytes` | `4194304` | 单次 STR 响应体上限（字节） |
| `account_lease_ttl` | `60` | 账号租约 TTL（秒） |
| `ua_rotation` / `ua_block_cooldown` | `per_account` / `3600` | UA 轮换策略 / 上游 403 后标识冷却（秒） |

### `[database]` —— 数据库

| 配置项 | 默认 | 作用 |
|---|---|---|
| `path` | `2rtk.db` | SQLite 路径。**相对路径是相对工作目录**（systemd 里是 `WorkingDirectory`），容器里建议写绝对路径并挂卷 |
| `pool_size` / `timeout` | `10` / `30` | 连接池容量 / 超时 |

### `[logging]` —— 日志

| 配置项 | 默认 | 作用 |
|---|---|---|
| `log_dir` | `logs` | 日志目录 |
| `main_log_file` / `ntrip_log_file` / `error_log_file` | `main.log` / `ntrip.log` / `errors.log` | 三类日志文件名 |
| `log_level` | `WARNING` | 日志级别（DEBUG/INFO/WARNING/ERROR） |
| `log_format` | 见示例 | 格式串，`%` 要写成 `%%`（configparser 插值） |
| `max_log_size` / `backup_count` | `10485760` / `5` | 单文件轮转阈值（字节）/ 保留份数 |

### `[security]` / `[admin]` —— 安全与管理员

| 配置项 | 默认 | 作用 |
|---|---|---|
| `secret_key` | 空 | 加密密钥（外部 caster 密码等）。留空首次启动自动生成落到 `<DATA_DIR>/.secret_key`；**迁移数据库时必须带上原密钥，否则加密数据解不开** |
| `password_hash_rounds` | `3` | 口令哈希轮数（太大拖慢认证） |
| `session_timeout` | `3600` | 登录态有效期（秒） |
| `login_max_attempts` / `login_lockout_seconds` | `5` / `300` | 登录失败限流：同 IP+用户名失败 N 次锁定 |
| `username` / `password` | `admin` / `admin123` | 首次启动创建的管理员，登录后立即改密码 |

### `[tcp]` / `[data_forwarding]` / `[rtcm]` —— 传输与缓冲

| 配置项 | 默认 | 作用 |
|---|---|---|
| `keepalive_idle` / `keepalive_interval` / `keepalive_count` | `60` / `10` / `3` | TCP keepalive 参数（秒/次） |
| `socket_timeout` | `120` | socket 超时（秒） |
| `ring_buffer_size` / `ring_buffer_max_chunks` | `60` / `3000` | 环形缓冲保留秒数 / 最大块数 |
| `broadcast_interval` | `0.01` | 广播间隔（秒） |
| `client_send_queue_size` | `200` | 单客户端待发队列上限（块） |
| `sender_threads` | `8` | 发送线程数 |
| `client_pending_max_bytes` / `client_pending_max_age_ms` | `32768` / `500` | 单客户端积压字节上限 / 最老数据年龄（毫秒），防发旧历元给慢链路 |
| `data_send_timeout` / `client_health_check_interval` | `5` / `120` | 发送超时 / 健康检查间隔（秒） |
| `parse_interval` / `buffer_size` / `parse_duration` | `5` / `1000` / `30` | RTCM 解析节流参数 |

### `[io]` —— 数据面细节（epoll / 分片）

| 配置项 | 默认 | 作用 |
|---|---|---|
| `reactor_threads` | `1` | reactor 线程数，固定 1 |
| `source_pin` | `0` | 源站钉在哪个 shard，当前只支持 0 |
| `source_reserve` | `0`（自动） | 每 shard 给源站预留的连接名额，防客户端占满导致挂载点起不来 |
| `bus_rcvbuf` / `bus_batch` | `4194304` / `64` | 跨进程总线接收缓冲 / 单轮最多处理帧数 |
| `user_sync_interval` | `5.0` | master 拉取在线连接快照周期（秒），0 = 关闭（面板只剩账号数） |
| `select_timeout` | `1.0` | selector 等待上限（秒），决定定时器精度 |
| `handshake_timeout` | `10` | 读完请求头超时（秒） |
| `source_idle_timeout` / `client_idle_timeout` | `600` / `600` | 源站/客户端静默掉线判定（秒） |
| `read_buffer_max` | `163840` | 单连接读缓冲上限（字节） |
| `socket_rcvbuf` / `socket_sndbuf` | `16384` / `8192` | 每连接内核收发缓冲（字节）。**高并发关键项**：默认 tcp_rmem 128KB 时 12k 连接会吃掉约 1.6GB 内核内存 |
| `write_buffer_high_water` / `write_buffer_low_water` | `32768` / `16384` | 写侧高低水位，须与 `client_pending_max_bytes` 一致 |
| `slow_client_grace` / `fanout_sweep_interval` | `10` / `0.1` | 慢客户端宽限 / 兜底扇出周期（秒） |
| `stats_interval` | `1` | 字节记账汇总周期（秒） |
| `auth_workers` / `auth_queue_max` | `4` / `1024` | 认证池线程数 / 队列上限（满则 503）。`full` 模式跑 PBKDF2 建议 8 |
| `listen_backlog` | `32768` | listen 队列深度。**必须 <= `net.core.somaxconn`**，否则被内核静默截断 |
| `shutdown_grace` / `shutdown_timeout` | `10` / `15` | 停机宽限 / 强制退出超时（秒） |

### `[performance]` —— 资源与告警

| 配置项 | 默认 | 作用 |
|---|---|---|
| `thread_pool_size` / `max_workers` | `5000` / `5000` | 线程池容量（thread 模式相关） |
| `connection_queue_size` | `5000` | 连接队列 |
| `max_memory_usage` | `2048` | 内存上限（MB） |
| `cpu_warning_threshold` / `memory_warning_threshold` | `80` / `80` | 告警阈值（%） |

---

## 常见场景配方

### 1. 公网开放差分服务（不校验下载密码）

```ini
[ntrip]
auth_mode = upload_only
anonymous_download_username = anonymous

[network]
max_connections_per_ip = 0

[security]
demo_mode = false
```

效果：源站上传必须校验账号密码；任何客户端都能拉流。管理页在线账号全显示离线（正常现象）。

### 2. 按账号鉴权 / 计费

```ini
[ntrip]
auth_mode = full
download_enforce_user_binding = true

[io]
auth_workers = 8
```

效果：下载必须校验密码，管理页显示真实在线账号；每个账号只能拉自己绑定的挂载点。

### 3. 从中转站拉外部挂载点

```ini
[external_caster]
enabled = true
ui_enabled = true
```

然后在面板"外部 Caster"页添加源和账号。只让后端拉、不在前端显示时把 `ui_enabled` 留 `false`。

### 4. 多进程分片（突破单进程连接上限）

```ini
[io]
mode = epoll
shards = 4
```

配套：Linux + `net.core.somaxconn` / `net.ipv4.tcp_max_syn_backlog` 都调到 32768，并核对 `ss -ltn` 的 Send-Q == `listen_backlog`。

### 5. 纯转发边缘节点（省内存）

```ini
[web]
enabled = false
```

效果：不加载 Flask，省约 27MB 常驻内存，不监听 5757。

### 6. 对外演示站

```ini
[security]
demo_mode = true
[admin]
username = admin
password = admin123
```

效果：访客只能新增、不能改删。演示模式下管理员口令必须是默认值，否则日志会告警。**别在承载真实用户的实例上开。**

---

## 环境变量覆盖速查

环境变量优先级最高，适合容器部署时不改挂载的 `config.ini`。完整列表见 `.env.example`，常用的：

| 环境变量 | 对应配置项 |
|---|---|
| `NTRIP_CONFIG_FILE` | 配置文件路径 |
| `NTRIP_HOST` / `NTRIP_PORT` / `WEB_HOST` / `WEB_PORT` | 监听地址与端口 |
| `DATABASE_PATH` / `LOG_DIR` / `DATA_DIR` | 数据目录 |
| `SECRET_KEY` | `[security] secret_key` |
| `DEMO_MODE` / `PUBLIC_ACCESS` | 演示模式 / 公开访问 |
| `DEBUG` / `LOG_LEVEL` | 调试 / 日志级别 |
| `NTRIP_AUTH_MODE` / `NTRIP_ANONYMOUS_DOWNLOAD_USERNAME` | 认证模式 / 占位用户名 |
| `NTRIP_IO_MODE` / `NTRIP_SHARDS` / `NTRIP_SOURCE_PIN` | 数据面模型 / 分片数 / 源站 shard |
| `NTRIP_SOCKET_RCVBUF` / `NTRIP_SOCKET_SNDBUF` | 每连接缓冲 |
| `EXTERNAL_CASTER_ENABLED` / `EXTERNAL_CASTER_UI_ENABLED` | 外部 Caster 总闸 / UI |

注意 `DEMO_MODE=1` 这种写法只能开不能关（环境变量为 false 时无法覆盖 ini 里的 true）；外部 Caster 的开关用了三态实现，可以显式设 `EXTERNAL_CASTER_ENABLED=false` 关闭。

---

## 踩坑清单

1. **`demo_mode` 容易被漏掉**：它是 `[security]` 段里的开关，和账号数据无关。迁移数据库时不会跟着走，必须单独比对配置。
2. **`external_caster.enabled=false` 时 API 直接 404**：不是接口没实现，也不是数据丢了 —— 总闸关着。数据库里的源、账号、2345 条挂载点都还在。
3. **`database.path` 是相对路径**：相对的是工作目录（systemd 的 `WorkingDirectory`）。替换数据库时一定要确认程序实际读的是哪个文件。
4. **`listen_backlog` 与内核参数联动**：`net.core.somaxconn`、`net.ipv4.tcp_max_syn_backlog`、配置的 `listen_backlog` 三者都要 32768，否则建连风暴时丢 SYN。
5. **`secret_key` 决定加密数据能否解开**：外部 Caster 密码是 Fernet 加密存的。迁移数据库必须带原密钥，否则密码全废。
6. **重复键导致启动失败**：同一个段里两行同名配置（例如两行 `demo_mode`）会直接启动失败。用 `merge_config.py` 补齐新键，不要手工复制粘贴整段。
7. **改完要重启**：配置只在启动时读取，`systemctl reload` 无效。
8. **`upload_only` 下在线账号全离线是正常的**：不校验密码就不会有"登录用户"，所有下载连接统一记 `anonymous`。
