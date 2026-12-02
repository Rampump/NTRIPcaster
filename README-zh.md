# 2RTK NTRIP Caster

**语言 / Language:** [English](README.md) · **简体中文**

一个使用 Python 编写的简易 NTRIP Caster，支持 NTRIP v1.0 和 v2.0 协议，通过 Web 管理页面进行管理。

在浏览器里就能添加用户和挂载点，并查看 NTRIP Caster 的实时连接信息 —— 不用改配置文件，不用敲命令。

- Web 可视化管理，任意云主机都能部署
- 使用 SQLite 存储用户与挂载点信息
- 在网页上添加挂载点并上传 RTCM 数据，STR 表信息会自动生成并校验修正（RTCM 解析基于 `pyrtcm`）
- **高并发：实测 794MB 内存的 Armbian 小主机上稳定服务 12,000 个真实客户端**（300 秒零掉线，见 [压测实录](STRESS-TUTORIAL.md)）
- 支持 Debian / Ubuntu / CentOS / Armbian 等，任何有 Python 3.9+ 的系统都能跑
- 支持 Docker 部署
- Web 界面中英文双语，页头可切换（也支持 `?lang=zh|en`）

## 文档

- [安装教程](INSTALL-TUTORIAL.md) · [Docker 教程](DOCKER-TUTORIAL.md) · [演示模式教程](DEMO-TUTORIAL.md)
- [配置说明书](CONFIG-TUTORIAL.md) —— 每个配置项的作用、默认值、开关建议
- [高并发压测实录](STRESS-TUTORIAL.md) —— 12K 真实客户端压测、网口带宽墙分析

## 官网与测试服务器

- 官网：**https://2rtk.com**
- 公开测试服务器：**http://2rtk.net:5757** —— 默认账号 `admin` / `admin123`，可直接登录试用。
  （演示实例开启了演示模式，写操作仅限新增记录。）

## 一键安装（Debian 11+ / Ubuntu 22.04+）

自动安装依赖、创建 **systemd 服务**、设置**开机自启**。

> ⚠️ **不支持**：Ubuntu 20.04 和 Debian 10。它们自带 Python 3.8，而 `pyrtcm==1.1.8` 要求 Python 3.9+。请使用 Debian 11+ / Ubuntu 22.04+（或更新的发行版）。

脚本会自动下载源码、安装依赖、创建服务；自动适配网络（先试 GitCode，失败回退 GitHub，也可用 `REPO_SOURCE` 指定）；自动切换 pip 国内镜像加速依赖安装。

普通用户用 `sudo bash install.sh`；已是 root 登录的直接用 `bash install.sh`（无需 sudo）。

**国际服务器**（从 GitHub 拉取）：

```bash
git clone https://github.com/Rampump/NTRIPcaster.git && cd NTRIPcaster && sudo bash install.sh
```

**中国区服务器**（从 GitCode 拉取）：

```bash
git clone https://gitcode.com/rampump/NTRIPcaster.git && cd NTRIPcaster && sudo bash install.sh
```

脚本会自动检测本地源码、跳过重复下载；如遇网络问题，可加 `REPO_SOURCE=github` 或 `REPO_SOURCE=gitcode` 强制指定源。

## Docker 部署（推荐）

一键部署，无需手动配置。

**国际服务器**（Docker Hub 官方镜像）：

```bash
docker run -d --name ntrip-caster -p 2101:2101 -p 5757:5757 2rtk/ntripcaster:latest
```

**中国区服务器**（腾讯云镜像，无需登录、直连快）：

```bash
docker run -d --name ntrip-caster -p 2101:2101 -p 5757:5757 ccr.ccs.tencentyun.com/2rtk/ntripcaster:latest
```

## 访问地址

| | |
|---|---|
| Web 管理界面： | `http://yourserverip:5757` |
| NTRIP 服务： | `ntrip://yourserverip:2101` |
| 默认账号： | `admin` / `admin123` —— **请立即修改默认密码** |

## 数据面：thread 与 epoll

数据面有两套可互换的实现，一个开关切换：

| `[io] mode` / `NTRIP_IO_MODE` | 行为 |
|---|---|
| `thread`（默认） | 每连接一线程，原始实现，任何平台可用 |
| `epoll` | 单 reactor 事件驱动，仅 Linux；每连接约 5–7KB RSS，每 1,000 订阅约 6% 单核 |
| `auto` | Linux 走 epoll，其他平台走 thread |

启动日志里必有一行说明当前跑在哪套上：`io_mode=epoll, 实现=EpollNTRIPCaster`。
在不支持 `EpollSelector` 的平台（Windows / macOS）配 `epoll` 会自动回落 `thread`
并打一条告警，而不是起不来。

**ARMv8 4 核 / 794MB 内存的 Armbian 实机实测**（`auth_mode=upload_only`、
真实 RTCM 源）：**12,000 订阅 × 300 秒，12,000/12,000 零失败零拒绝零掉线**，
2.82 GB / 3,000 万帧，RSS 225MB（仅占内存 28%），14 线程固定，单核 94.6%。
低配 ARM 跑上万真实客户端是实测可达的。13,000 档为握手排队超时（已连上的 8,159 条零掉线）。

继续加压的瓶颈是**百兆网口带宽**（实测上行顶在 86–92 Mbps）：16,000 档 CPU 仅 13.5%、
内存 65%，都没满，但带宽已到物理上限 —— 程序还有余力，是网线先跑满了。
要突破得换千兆网口（全链路）或降低每客户端速率。详见 [压测实录](STRESS-TUTORIAL.md)。

切 epoll 前请先确认三件事：`ulimit -n` ≥ 目标连接数、`net.core.somaxconn` 与
`net.ipv4.tcp_max_syn_backlog` 都 ≥ `[io] listen_backlog`（默认 32768）。
三项缺一就会在建连风暴里丢 SYN，表现为"CPU 内存都正常但只连上一半"。
灰度与回退：`NTRIP_IO_MODE` 从 `thread` 切 `epoll` 再删掉环境变量回到默认，
三个阶段服务行为应完全一致（转发字节逐一相同）；回退只需删掉这个环境变量后重启。

### 多进程分片（`[io] shards`）

单核撞墙之后，把 `[io] shards` 设为 N（或 `NTRIP_SHARDS=N`），同端口跑 **1 个 master +
N 个 reactor 进程**：

```
master       Web 界面 + 进程监督 + 统计汇总（没有数据面，不持有客户端 socket）
shard 0      监听 + 源站握手 + 扇出          <- 源站钉在这一片
shard 1..N-1 监听 + 扇出                     <- 源站帧经 dgram 总线广播过来
```

- 连接由内核按四元组哈希分流（`SO_REUSEPORT`），**不按挂载点亲和**，单个热点挂载点照样用满多核。
- 跨进程代价是 `帧率 × (N-1)` 条消息，**与订阅者数量无关**；订阅者始终由所在 shard 本地扇出。
- 源站落到非 pin 的 shard 时走**交接**（`SCM_RIGHTS` 移交 fd + 已读握手前缀），而不是回 503：
  接收机的重试退避是 2/4/12/22 秒，一次落错就是十几秒挂载点空白加全量 404。
- 前置条件是 Linux + `mode = epoll` + `fork`；不满足时启动告警并回落单进程，不会半开。
- `shards = 1`（默认）与老版本逐字节一致，这也是回退路径。
- master 没有数据面，Web 页面的数据来自各 shard 上报：连接总数/流量/挂载点在线状态每秒汇总；
  STR 表、挂载点明细（速率/字节/订阅数）与外部挂载点由持有源站的 shard 上报。实时 RTCM 解析是
  **按需开启**——只有面板打开时 master 才让对应 shard 复制一份字节流，没人看时零开销。
- 在线用户明细走**周期全量快照**：每个 shard 每 `[io] user_sync_interval`（默认 5 秒）把
  自己那份连接表整份回给 master，master 整桶替换。增量事件更省，但 dgram 丢一帧就会让
  一条连接"永远在线"；丢一份快照只是这一轮不更新，下一轮自动纠正。设为 `0` 可关掉这条
  通道（面板只显示账号数）。
- 踢账号（改口令 / 删用户）走控制帧广播，由持有 socket 的 shard 真正断开——否则改了密码
  的接收机还能用旧会话继续收数据。
- **SOURCETABLE 是全站的**：客户端按四元组随机落片，而源站只连着 pin shard，所以
  master 把汇总后的 STR 行经总线推给**所有** shard（`STR_SNAP`，内容变化才发，另有 10 秒
  全量兜底），shard 侧收齐才替换，并优先用本地行回答。没有这条通道时，只有持有源站的
  那 1/N 个进程能吐出 STR 行，其余连接拿到的表里只有 CAS/NET——客户端"查不到基准站"却能
  正常拉流，比彻底连不上更难排查。

## 外部 Caster 中继（可选）

默认关闭。设置 `EXTERNAL_CASTER_ENABLED=true` 后，管理员可在「设置 → 外部 Caster」配置上游地址、端口、账号与账号池。`EXTERNAL_CASTER_UI_ENABLED=false` 可在测试服务器上只开后端中继、隐藏前端配置入口。

- 拉取各上游 SOURCETABLE 并缓存挂载点，融合进对外 STR 表（同名以本地优先去重）；Web 页面将本地与外部基准站分开列出。
- 按需中继：第一个订阅者建立上游连接，最后一个离开后在宽限期内自动关闭；Web 端 RTCM 解析复用同一条中继。
- 支持账号池、随机 User-Agent 与可选的 GGA 转发；中继/解析限额与切换节流防止对上游频繁请求。
- 兼容演示模式：写操作返回 `403 demo_readonly`，读接口与中继不受影响。

**连接数限制（防止上游风控）**

很多上游 Caster 自身会限制每个用户的连接数，有的甚至直接在 SOURCETABLE 里标明（例如「单用户最大连接数 3」）。超过该限制是触发上游封禁的最常见原因，因此程序会主动把并发量压在上限以内：

- 每个挂载点只保持 1 条上游连接：多用户共享同一条中继并在本地扇出（单挂载最多 200 个订阅者）。
- 单个源最多 **4 条**中继，全局最多 **8 条**。达到上限后新订阅会被直接拒绝，不会继续向上游建连——订阅再多不同挂载点，也不会产生对应数量的连接。
- 建连失败（401 / 403 / 404 / 超时）立即关闭并回滚，不做重试风暴；被上游以 403 / 406 拒绝的 User-Agent 会进入冷却并自动更换。
- 无人订阅 5 秒（宽限期）或空闲 60 秒后自动关闭中继。SOURCETABLE 每 6 小时刷新一次，失败指数退避（最长 24 小时）；按需刷新单飞、每小时最多 2 次，带 15 分钟冷却与 10 分钟负缓存。
- 可在 `[external_caster]` 调整：`max_relays_per_source`、`max_relays`、`max_subscribers_per_mount`、`relay_grace`、`relay_idle`、`str_refresh`、`str_demand_cooldown`、`str_negative_ttl`。默认的单源 4 条适用于未声明上限的宽松源；对声明了单用户连接数的 Caster（例如 3 条），应将 `max_relays_per_source` 设为该值或更低（如 2），留出余量。

详细设计以 `config.ini.example` 中 `[external_caster]` 段的行内注释为准。

## 致谢

本项目基于以下优秀的开源项目构建：

| 库 | 版本 | 用途 | 许可证 |
|---|---|---|---|
| [Flask](https://flask.palletsprojects.com/) | 3.0.3 | Web 框架 | BSD-3-Clause |
| [Flask-SocketIO](https://flask-socketio.readthedocs.io/) | 5.3.6 | WebSocket 实时推送 | MIT |
| [python-socketio](https://github.com/miguelgrinberg/python-socketio) | 5.8.0 | Socket.IO 协议实现 | MIT |
| [psutil](https://github.com/giampaolo/psutil) | 5.9.5 | 系统资源监控 | BSD-3-Clause |
| [pyrtcm](https://github.com/semuconsulting/pyrtcm) | 1.1.8 | RTCM 3.x 电文解析（MSM） | BSD-3-Clause |
| [pyproj](https://github.com/pyproj4/pyproj) | 3.5.0 | 坐标转换 | MIT |
| [reverse-geocode](https://github.com/thampiman/reverse-geocode) | 1.6.6 | 离线反向地理编码 | MIT |

特别感谢 **semuconsulting** 的 `pyrtcm`，RTCM 解析与 STR 表修正的重活都由它完成。

欢迎提交 Issue 和 Pull Request。

## 开源许可

[Apache License 2.0](LICENSE)。所有第三方库保留其原有开源许可证。

---

如果这个项目对你有帮助，欢迎点个 **Star** ⭐
