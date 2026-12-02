# 2RTK NTRIP Caster

**Language:** **English** · [简体中文](README-zh.md)

A lightweight NTRIP caster written in Python, supporting NTRIP v1.0 and v2.0, administered through a web interface.

Add users and mount points in your browser, and watch live caster connection info — no config file editing, no CLI.

- Web-based administration — deploy on any cloud host
- SQLite storage for users and mount points
- Upload RTCM data to a mount point and the STR table entry is generated and corrected automatically (RTCM parsed via `pyrtcm`)
- **High concurrency: 12,000 real clients served on a 794MB Armbian box** (300s, zero drops — see [stress test notes](STRESS-TUTORIAL.md))
- Runs on Debian / Ubuntu / CentOS / Armbian and any system with Python 3.9+
- Docker support
- Bilingual web UI: English / 中文 (`?lang=en|zh` also works)

## Documentation

- [Installation guide](INSTALL-TUTORIAL.md) · [Docker guide](DOCKER-TUTORIAL.md) · [Demo mode guide](DEMO-TUTORIAL.md)
- [Configuration reference](CONFIG-TUTORIAL.md) — every option's purpose, default value, and on/off guidance
- [High-concurrency stress test notes](STRESS-TUTORIAL.md) — 12K real clients and the network-bandwidth ceiling

## Official Site & Demo Server

- Website: **https://2rtk.com**
- Public test server: **http://2rtk.net:5757** — log in with `admin` / `admin123` and try it out.
  (The demo instance runs in demo mode, where writes are limited to creating new records.)

## One-click Install (Debian 11+ / Ubuntu 22.04+)

Installs all dependencies, registers a **systemd service**, and enables **auto-start on boot**.

> ⚠️ **Not supported:** Ubuntu 20.04 and Debian 10. They ship Python 3.8, while `pyrtcm==1.1.8` requires Python 3.9+. Use Debian 11+ / Ubuntu 22.04+ (or newer).

The script downloads the source, installs dependencies, and creates the service. It auto-detects your network (tries GitCode first, falls back to GitHub; force it with `REPO_SOURCE`) and switches to a mainland-China PyPI mirror for faster installs.

Run with `sudo bash install.sh` as a normal user; if you are already logged in as **root**, use `bash install.sh` (no sudo).

**International** (GitHub):

```bash
git clone https://github.com/Rampump/NTRIPcaster.git && cd NTRIPcaster && sudo bash install.sh
```

**Mainland China** (GitCode):

```bash
git clone https://gitcode.com/rampump/NTRIPcaster.git && cd NTRIPcaster && sudo bash install.sh
```

The script reuses a local source directory and skips duplicate downloads. On network trouble, force a source: `REPO_SOURCE=github` or `REPO_SOURCE=gitcode`.

## Docker Deployment (Recommended)

One command, no manual configuration.

**International** (Docker Hub):

```bash
docker run -d --name ntrip-caster -p 2101:2101 -p 5757:5757 2rtk/ntripcaster:latest
```

**Mainland China** (Tencent Cloud mirror — no login, fast direct connection):

```bash
docker run -d --name ntrip-caster -p 2101:2101 -p 5757:5757 ccr.ccs.tencentyun.com/2rtk/ntripcaster:latest
```

## Access

| | |
|---|---|
| Web admin: | `http://yourserverip:5757` |
| NTRIP service: | `ntrip://yourserverip:2101` |
| Default account: | `admin` / `admin123` — **change this password immediately** |

## Data Plane: thread vs epoll

The NTRIP data plane has two interchangeable implementations, selected by one switch:

| `[io] mode` / `NTRIP_IO_MODE` | Behaviour |
|---|---|
| `thread` (default) | One thread per connection — the original implementation, always available |
| `epoll` | Single reactor, event-driven — Linux only, ≈5–7KB RSS per connection, ≈6% of one core per 1,000 subscriptions |
| `auto` | `epoll` on Linux, `thread` everywhere else |

The startup log always states which one is live — `io_mode=epoll, 实现=EpollNTRIPCaster`.
If epoll is configured on a platform without `EpollSelector` (Windows / macOS), the service
falls back to `thread` and logs a warning instead of failing to start.

**Measured on a real ARMv8 / 4-core / 794MB Armbian box** (`auth_mode=upload_only`,
real RTCM source): **12,000 subscriptions × 300s, 12,000/12,000 — zero failures, zero
rejections, zero drops**; 2.82 GB / 30 million frames, RSS 225 MB (just 28% of RAM),
14 fixed threads, 94.6% of one core. Serving over ten thousand real clients on a
low-spec ARM machine is proven achievable. At 13,000, handshakes queue up (8,159 already
connected stayed drop-free).

The next ceiling is the **100 Mbps NIC** (measured uplink capped at 86–92 Mbps): at 16,000
clients CPU was only 13.5% and RAM 65% — neither was saturated, but bandwidth hit the
physical limit. The software had headroom; the wire did not. Break through it with a
gigabit NIC end-to-end or a lower per-client rate. See the [stress test notes](STRESS-TUTORIAL.md).

Before switching to epoll, check three things: `ulimit -n` ≥ target connection count, and both
`net.core.somaxconn` and `net.ipv4.tcp_max_syn_backlog` ≥ `[io] listen_backlog` (default
32768). Miss one and SYN packets are dropped during a connect storm — the symptom is "CPU and
memory both look fine, but only half the clients connect".
Rollout and rollback: switch `NTRIP_IO_MODE` from `thread` to `epoll`, then remove the variable
to fall back to the default. All three stages must behave identically (byte-for-byte identical
forwarding). Rollback is deleting that one environment variable and restarting.

### Multi-process sharding (`[io] shards`)

Past the single-core ceiling, set `[io] shards = N` (or `NTRIP_SHARDS=N`) to run **one master +
N reactor processes** on the same port:

```
master       Web UI + supervision + stats aggregation (no data plane, holds no client socket)
shard 0      listener + SOURCE handling + fan-out      <- sources are pinned here
shard 1..N-1 listener + fan-out                        <- source frames arrive over a dgram bus
```

* Connections are spread by the kernel (`SO_REUSEPORT`, 4-tuple hash) — **not** by mount
  affinity, so a single hot mount point still uses every core.
* Cross-process cost is `frame rate × (N-1)` messages, **independent of subscriber count**;
  subscribers are always fanned out locally by the shard they landed on.
* A source that lands on a non-pinned shard is **handed over** (fd + already-read handshake
  bytes via `SCM_RIGHTS`) instead of being refused: a 503 would cost 2/4/12/22s of receiver
  retry backoff and a 404 storm for every subscriber.
* Requirements: Linux, `mode = epoll`, and `fork`. Otherwise the service logs a warning and runs
  single-process — it never runs half-sharded.
* `shards = 1` (default) is byte-for-byte the old behaviour; that is the rollback path.
* The master has no data plane, so Web pages get their data from shard reports: totals, traffic
  and mount online state are aggregated every second; STR rows, per-mount rate/bytes/subscribers
  and external mounts are reported by the shard that owns the source. Live RTCM decoding is
  **opt-in per view** — the master asks that shard to tap the stream only while the panel is
  open, so an unopened panel costs nothing.
* The online user list is a **periodic full snapshot**: every shard ships its whole connection
  table every `[io] user_sync_interval` (default 5 s) and the master replaces that shard's bucket
  wholesale. Incremental open/close events would be cheaper, but one dropped datagram would leave
  a connection "online forever"; a dropped snapshot only means one stale round. Set the interval
  to `0` to switch the channel off (the panels then show account counts only).
* Kicking a user (password change / account deletion) is broadcast as a control frame, so the
  shard holding those sockets really closes them — otherwise a receiver could keep streaming with
  its old session after its password was changed.
* **SOURCETABLE is cluster-wide**: clients land on a random shard while sources only live on the
  pinned one, so the master pushes the merged STR rows to *every* shard over the bus (`STR_SNAP`,
  sent when the content changes plus a 10 s full refresh). Each shard merges them with its own
  local rows (local first) and answers from the result. Without this, only the 1/N process that
  owns the source could advertise it and every other connection got a table with just CAS/NET —
  the client "cannot find the station" yet streams fine once you type the name in.

## External Caster Relay (optional)

Off by default. Set `EXTERNAL_CASTER_ENABLED=true` and add upstream casters in **Settings → External casters** (host, port, credentials, account pool). `EXTERNAL_CASTER_UI_ENABLED=false` keeps the backend relay running while hiding the configuration page — useful for test servers.

- Pulls each upstream SOURCETABLE and caches its mount points locally; external mounts are merged into the STR table with local-first de-duplication, and local / external stations are listed separately in the web UI.
- Subscribing to an external mount opens an upstream relay on demand — the first subscriber starts it and the last one leaving closes it after a grace period. Web-based RTCM parsing reuses the same relay.
- Supports an account pool, randomized User-Agents and optional GGA forwarding. Relay/parser limits and switch throttling protect upstreams from aggressive polling.
- Demo mode friendly: writes return `403 demo_readonly` while read APIs and relay keep working.

**Connection limits (anti-ban protection)**

Many upstream casters enforce their own per-user connection cap — some even advertise it in the SOURCETABLE (for example, "max 3 connections per user"). Exceeding that cap is the most common cause of upstream bans, so the relay deliberately stays below it:

- One upstream connection per mount: multiple subscribers share a single relay and data is fanned out locally (up to 200 subscribers per mount).
- At most **4 relays per upstream source** and **8 relays globally**. Once a limit is reached, new subscriptions are rejected instead of opening more upstream connections — requesting many different mounts will not create a corresponding number of connections.
- A failed connection (401 / 403 / 404 / timeout) is closed and rolled back immediately, with no retry storm. A User-Agent rejected with 403 / 406 is cooled down and replaced.
- Relays close after a 5-second grace with no subscribers, or 60 seconds idle. SOURCETABLEs refresh every 6 hours with exponential backoff (up to 24 hours); on-demand refreshes are single-flight, capped at 2 per hour with a 15-minute cooldown and a 10-minute negative cache.
- Tunable in `[external_caster]`: `max_relays_per_source`, `max_relays`, `max_subscribers_per_mount`, `relay_grace`, `relay_idle`, `str_refresh`, `str_demand_cooldown`, `str_negative_ttl`. The default of 4 relays per source suits casters with no advertised cap. For a caster that advertises a per-user cap (e.g. 3 connections), set `max_relays_per_source` to that value or lower (e.g. 2) to leave headroom.

Detailed design: the inline comments of `[external_caster]` in `config.ini.example` are the
authoritative reference.

## Acknowledgments

Built on these excellent open source projects:

| Library | Version | Purpose | License |
|---|---|---|---|
| [Flask](https://flask.palletsprojects.com/) | 3.0.3 | Web framework | BSD-3-Clause |
| [Flask-SocketIO](https://flask-socketio.readthedocs.io/) | 5.3.6 | Real-time WebSocket updates | MIT |
| [python-socketio](https://github.com/miguelgrinberg/python-socketio) | 5.8.0 | Socket.IO protocol | MIT |
| [psutil](https://github.com/giampaolo/psutil) | 5.9.5 | System resource monitoring | BSD-3-Clause |
| [pyrtcm](https://github.com/semuconsulting/pyrtcm) | 1.1.8 | RTCM 3.x message parsing (MSM) | BSD-3-Clause |
| [pyproj](https://github.com/pyproj4/pyproj) | 3.5.0 | Coordinate transformation | MIT |
| [reverse-geocode](https://github.com/thampiman/reverse-geocode) | 1.6.6 | Offline reverse geocoding | MIT |

Special thanks to **semuconsulting** for `pyrtcm`, which does the heavy lifting of RTCM parsing and STR table correction.

Contributions are welcome — issues and pull requests are appreciated.

## License

[Apache License 2.0](LICENSE). Third-party libraries keep their original licenses.

---

If this project helps you, please give it a **Star** ⭐
