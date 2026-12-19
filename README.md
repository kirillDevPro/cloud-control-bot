<p align="center">
  <img src="assets/hero.png" alt="Cloud Control Bot — Telegram bot for server monitoring, provider balances, uptime tracking and quick server actions" width="880">
</p>

<h1 align="center">Cloud Control Bot</h1>

<p align="center">
  <b>Monitor uptime, power-control, and track costs of your cloud servers — all from Telegram. Vultr · Hetzner · AWS</b>
</p>

<p align="center">
  <a href="https://github.com/kirillDevPro/cloud-control-bot/actions/workflows/ci.yml"><img src="https://github.com/kirillDevPro/cloud-control-bot/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://www.python.org/downloads/"><img src="https://img.shields.io/badge/python-3.12%20%7C%203.13-blue.svg" alt="Python 3.12 | 3.13"></a>
  <a href="https://docs.aiogram.dev/"><img src="https://img.shields.io/badge/aiogram-3.x-2CA5E0?logo=telegram&logoColor=white" alt="aiogram 3.x"></a>
  <img src="https://img.shields.io/badge/i18n-EN%20%7C%20RU%20%7C%20UK%20%7C%20ES-success" alt="i18n: EN | RU | UK | ES">
  <a href="https://github.com/astral-sh/ruff"><img src="https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json" alt="Ruff"></a>
  <a href="#status"><img src="https://img.shields.io/badge/verified%20working-2026--12--18-brightgreen" alt="Verified working: 2026-12-18"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-PolyForm%20Noncommercial%201.0.0-orange.svg" alt="License: PolyForm Noncommercial 1.0.0"></a>
  <a href="https://github.com/kirillDevPro/cloud-control-bot/stargazers"><img src="https://img.shields.io/github/stars/kirillDevPro/cloud-control-bot?style=social" alt="GitHub stars"></a>
</p>

<p align="center">
  <a href="#features">Features</a> ·
  <a href="#supported-providers">Providers</a> ·
  <a href="#installation">Installation</a> ·
  <a href="#configuration">Configuration</a> ·
  <a href="#running">Running</a> ·
  <a href="#running-on-windows">Windows</a> ·
  <a href="#deployment-247">Deployment</a> ·
  <a href="#adding-a-new-provider">Adding a provider</a> ·
  <a href="#development">Development</a> ·
  <a href="#troubleshooting">Troubleshooting</a>
</p>

A Telegram bot to **monitor, power-manage, and track the cost** of your cloud servers across
**Vultr**, **Hetzner**, and **AWS**. It watches your instances around the clock via ICMP ping
(plus optional per-server TCP, HTTP, and SSL-certificate checks), alerts you the moment one goes
down (or comes back), lets you start / stop / reboot servers straight from chat, and keeps an eye
on provider balances and costs.

Built on [aiogram 3.x](https://docs.aiogram.dev/), with one isolated worker process per
server, supervised background tasks, and heartbeat-based stall detection for unattended
24/7 operation.

> The bot's user-facing text is available in **English, Russian, Ukrainian, and Spanish** — default
> English, with each user picking their language in Settings (or `/language`). The code,
> docstrings, and this documentation are in English.

---

## Status

Maintained and in daily production use. A working check runs every week against a live
deployment; rare commits mean the bot is stable, not abandoned.

Verified working: 2026-12-18

---

## Features

- **Multi-provider monitoring** — Vultr, Hetzner Cloud, and AWS (EC2 + Lightsail) side by side.
- **Multi-account support** — several API keys per provider, auto-discovered from environment
  variables (no manual provider list to maintain).
- **Per-server ping workers** — each enabled server is monitored by its own isolated process;
  one crash never takes down the others.
- **Instant up/down alerts** — delivery-confirmed notifications with per-direction cooldowns and
  debouncing of transient provider failures (alerts only on sustained outages).
- **Service checks (TCP / HTTP / SSL)** — beyond ICMP ping, configure per-server checks straight
  from chat with no restart: a TCP port probe, an HTTP(S) endpoint check (status code / body
  keyword / latency), and SSL-certificate expiry warnings. TCP/HTTP alerts are edge-triggered,
  SSL-expiry alerts level-triggered; every target is address-validated to prevent false "healthy" reads.
- **Power management from chat** — start, stop, reboot, and graceful (ACPI) shutdown where the
  provider supports it.
- **Multilingual UI (EN / RU / UK / ES)** — per-user language selection persisted across restarts;
  even background alerts are rendered in each recipient's own language.
- **Balance & cost tracking** — prepaid balance for Vultr, monthly costs via AWS Cost Explorer,
  with low-balance threshold alerts.
- **Statistics** — hourly availability stats and ping-error history persisted in SQLite, on a
  configurable rolling window (30 days by default). A removed server's history is kept for a
  grace period instead of being erased at once, so a server that comes back keeps it.
- **Guarded server removal** — a provider API that answers "success" with an empty or truncated
  server list cannot wipe a fleet: an empty response is ignored until it persists for about an
  hour, and a mass disappearance is applied only once the next sync cycle reports the same thing.
  A partial failure is never reported as an empty success either — one unreachable AWS region, or
  a malformed or truncated page from Vultr, is treated as an outage rather than as an emptied
  account. Alerts are debounced to match: a single self-healing empty cycle is logged and not
  sent, a repeated one alerts at most once a day per provider, and a provider whose list comes
  back gets a "recovered" notice.
- **Self-healing** — a supervisor restarts crashed background tasks and reconciles missing
  workers; subsystem health (queue fill, live worker count, manager liveness) is monitored.

---

## Supported providers

| Provider | Instances           | Balance / cost                | Graceful shutdown |
|----------|---------------------|-------------------------------|-------------------|
| Vultr    | Cloud Compute       | Prepaid balance               | No                |
| Hetzner  | Cloud               | Postpaid (no balance API)     | Yes               |
| AWS      | EC2 + Lightsail     | Postpaid (AWS Cost Explorer)  | EC2 only          |

---

## Architecture

```
main.py (main process)
|
+-- ApplicationContainer (DI: settings -> repos -> providers -> PingManager -> bot)
|
+-- PingManager
|   +-- one worker process per enabled server
|   +-- ping_results_queue   (IPC Queue: results -> main process)
|   +-- shared_state         (DictProxy: current status sync)
|
+-- up to 6 supervised background tasks
|   +-- ping_results_processor  reads the queue, writes SQLite, sends notifications
|   +-- balance_checker         polls balances, alerts below threshold (only if a provider exposes balance)
|   +-- servers_sync_task       syncs the server list with provider APIs
|   +-- workers_health_task     monitors + reconciles worker processes
|   +-- log_cleanup_task        removes rotated logs
|   +-- service_checks_task     runs per-server TCP/HTTP/SSL checks (main process), writes SQLite, alerts
|
+-- supervisor + heartbeat registry
|   crash -> CRITICAL log + alert + recreate; stale heartbeat -> alert
|
+-- Telegram bot (aiogram polling)
```

Servers are identified by a **composite key** `f"{provider_alias}:{server_id}"`
(e.g. `hetzner_prod:12345`, `aws_main:us-east-1:i-0123456789abcdef`), which keeps
instances from different accounts and regions cleanly separated.

### Project layout

```
src/
+-- config/          settings (Pydantic), config.yaml, provider auto-discovery
+-- providers/       BaseProvider + Vultr / Hetzner / AWS, factory, manager, mixins
+-- monitoring/      PingManager and the per-server ping worker
+-- checks/          TCP / HTTP / SSL service-check runners + address-validation chokepoint
+-- background_tasks/ ping processor, balance checker, sync, health, service checks, supervisor, heartbeat
+-- bot/             routers, formatters, keyboards, middlewares, notifications, utils
+-- storage/         JSON + SQLite repositories (servers, balance, statistics)
+-- models/          Server, Provider, PingResult, billing models
+-- utils/           logging, log cleanup
+-- container.py     application container / wiring
+-- exceptions.py    typed exception hierarchy
main.py              entry point
```

---

## Requirements

- **Python 3.12+** (CI runs the suite on 3.12 and 3.13).
- **Raw-socket / ICMP privileges.** ICMP ping requires the `CAP_NET_RAW` capability:
  - Linux: run as root, or grant the capability once with
    `sudo setcap cap_net_raw+ep $(readlink -f $(which python3))`. Note a `setcap` grant
    is **invalidated whenever the interpreter is replaced** (a pip/apt upgrade or venv
    rebuild) and applies to every script that interpreter runs — for a real deployment
    prefer the scoped capability of the [Docker](#deployment-247) (`cap_add: NET_RAW`) or
    systemd (`AmbientCapabilities=CAP_NET_RAW`) setups below.
  - Windows: run the terminal / service as Administrator.
- API credentials for at least one provider (see below).

---

## Installation

```bash
git clone https://github.com/kirillDevPro/cloud-control-bot.git
cd cloud-control-bot

python -m venv venv
# Linux/macOS:
source venv/bin/activate
# Windows (PowerShell):
.\venv\Scripts\Activate.ps1
# Windows (Git Bash):
source venv/Scripts/activate

pip install -r requirements.txt
```

---

## Configuration

Configuration comes from two sources, with the following priority:

**environment variables (`.env`) > `src/config/config.yaml` > built-in defaults**

### 1. Secrets — `.env`

Copy the template and fill it in:

```bash
cp .env.example .env
```

```dotenv
TELEGRAM_BOT_TOKEN=123456:your-bot-token   # from @BotFather
ADMIN_IDS=123456789                         # Telegram user IDs, comma-separated

# Providers are auto-discovered from variable names:
HETZNER_PROD_API_KEY=...        # -> alias "hetzner_prod"
VULTR_MAIN_API_KEY=...           # -> alias "vultr_main"
AWS_MAIN_ACCESS_KEY_ID=...       # -> alias "aws_main" (both AWS keys required)
AWS_MAIN_SECRET_ACCESS_KEY=...
```

#### Provider auto-discovery

The bot detects providers from the **shape** of your environment variables — there is no
provider list to maintain by hand:

| Pattern                                                       | Resulting alias      |
|--------------------------------------------------------------|----------------------|
| `HETZNER_{SUFFIX}_API_KEY`                                    | `hetzner_{suffix}`   |
| `VULTR_{SUFFIX}_API_KEY`                                      | `vultr_{suffix}`     |
| `AWS_{SUFFIX}_ACCESS_KEY_ID` + `AWS_{SUFFIX}_SECRET_ACCESS_KEY` | `aws_{suffix}`     |

`{SUFFIX}` matches `[A-Z0-9_]+` (the full pattern is e.g. `^HETZNER_([A-Z0-9_]+)_API_KEY$`).

The display name is generated automatically: `Hetzner (prod)`, `Vultr`, `AWS (prod)`, etc.

Automatic AWS inventory discovery uses `ec2:DescribeRegions` and `lightsail:GetRegions`
in addition to the instance listing permissions. If region discovery fails, the bot
keeps that account's saved servers until a complete sync succeeds.
The suffix `main` is hidden, so `VULTR_MAIN_API_KEY` simply shows as `Vultr`. Add a second
account by adding another suffix, e.g. `HETZNER_STAGING_API_KEY`.

### 2. Non-secrets — `src/config/config.yaml`

Ping intervals, balance threshold, sync interval, and log level:

```yaml
monitoring:
  ping_interval: 60     # seconds between pings (10-3600)
  ping_timeout: 5       # ping timeout in seconds (1-30)
  ping_attempts: 3      # attempts before marking offline (1-10)
balance:
  threshold: 2000.0     # low-balance alert threshold (USD)
  check_interval: 10800 # balance poll interval (seconds)
sync:
  servers_interval: 600  # server-list sync interval (seconds)
  max_removal_ratio: 0.3 # share of a provider's fleet whose simultaneous disappearance
                         # must be confirmed by a second sync cycle before removal (0-1)
stats:
  retention_days: 30     # rolling statistics window in days (1-365)
  deleted_grace_days: 7  # keep a removed server's statistics this long, so a server
                         # that reappears keeps its history (1-90)
checks:                 # per-server TCP/HTTP/SSL service checks
  interval: 60          # default TCP/HTTP check interval in seconds (10-3600)
  tcp_timeout: 5        # TCP connect-check timeout in seconds (1-60)
  http_timeout: 10      # HTTP endpoint-check timeout in seconds (1-60)
  ssl_interval: 21600   # SSL expiry-check interval in seconds (3600-86400)
  ssl_warn_days: 14     # default days-before-expiry to start warning (1-365)
logging:
  level: INFO           # DEBUG, INFO, WARNING, ERROR, CRITICAL
```

---

## Running

```bash
python main.py

# with debug logging:
LOG_LEVEL=DEBUG python main.py
```

In Telegram, open the bot and use `/start`. The main menu exposes **Monitoring**,
**Management**, and **Balance**. Only the user IDs listed in `ADMIN_IDS` are allowed in.
Per-server TCP/HTTP/SSL service checks are configured from a server's control screen
(**Servers → pick a server → Checks**), and apply on the next cycle with no restart.

Runtime data lives in `data/` (server cache, balance history, SQLite statistics, callback
cache) and logs in `logs/` — both are gitignored and safe to delete to reset state.

### Running on Windows

The bot runs on **Windows Server 2016 and newer** (2019 / 2022 / 2025) and **Windows 10 / 11** —
anything Python 3.12+ installs on. There is no separate Windows build; `python main.py` is identical
on every platform, and `multiprocessing` uses the native `spawn` start method.

One Windows-specific requirement: **run it as Administrator.** ICMP ping uses raw sockets, which on
Windows are only available to elevated processes. Without admin rights every ping fails and *all*
servers are reported offline. Start an elevated terminal ("Run as administrator"), then:

```powershell
.\venv\Scripts\Activate.ps1
python main.py
```

For unattended 24/7 operation, register it as a Windows service that restarts on crash and runs
elevated — Task Scheduler (built in: *Run with highest privileges* + *Run whether user is logged on
or not*) or a service wrapper such as [NSSM](https://nssm.cc/) both work.

---

## Deployment (24/7)

For unattended operation, run the bot under a process manager that restarts it on
crash — the in-app supervisor only restarts background *tasks*, not the `main.py`
process itself.

### Docker (recommended)

```bash
cp .env.example .env   # fill in your tokens/keys
docker compose up -d --build
docker compose logs -f
```

The provided `docker-compose.yml` reads secrets from `.env`, runs the process
unprivileged with only `CAP_NET_RAW` (for ICMP), persists `data/` and `logs/` in named
volumes, and restarts automatically (`restart: unless-stopped`).

### systemd (without Docker)

A sample unit lives at [`deploy/cloud-control-bot.service`](deploy/cloud-control-bot.service).
It restarts the process on failure and grants `CAP_NET_RAW` via `AmbientCapabilities`
(no `setcap` needed). Adjust the paths/user, then:

```bash
sudo cp deploy/cloud-control-bot.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now cloud-control-bot
journalctl -u cloud-control-bot -f
```

---

## Adding a new provider

1. Create a subclass of `BaseProvider, RetryMixin, HttpClientMixin` in `src/providers/`.
2. Implement `get_servers()`, `start_server()`, `stop_server()`, `reboot_server()`,
   `shutdown_server()`, and optionally `get_balance()`.
3. Add the type to the `ProviderType` enum (`src/models/provider.py`) and register it in
   `ProviderFactory` (`src/providers/factory.py`).
4. Add the env-var pattern to `src/config/provider_discovery.py`.

---

## Development

Install the pinned dev tools (ruff, mypy):

```bash
pip install -r requirements-dev.txt
```

Then run the same checks CI runs (ruff/mypy configured in `pyproject.toml`):

```bash
ruff check src main.py scripts/check_i18n_locales.py
mypy src main.py scripts/check_i18n_locales.py
python scripts/check_i18n_locales.py   # EN/RU/UK/ES locale parity
```

All three run automatically in CI on every push and pull request, across Linux and
Windows on Python 3.12 and 3.13.

---

## Troubleshooting

- **`PermissionError` / "Operation not permitted" on ping, or every server shows
  offline.** The process lacks raw-socket privileges — see
  [Requirements](#requirements) (Linux `setcap` / `CAP_NET_RAW`, Windows Administrator).
- **The bot ignores you / "access denied".** Your Telegram user ID isn't in `ADMIN_IDS`.
  Get your ID from [@userinfobot](https://t.me/userinfobot) and add it (comma-separated)
  in `.env`, then restart.
- **No providers detected.** Check the env-var *shape*: Hetzner/Vultr need `*_API_KEY`,
  AWS needs **both** `*_ACCESS_KEY_ID` and `*_SECRET_ACCESS_KEY` for the same suffix
  (see [Provider auto-discovery](#provider-auto-discovery)).

---

## Contributing

Issues and pull requests are welcome. Please run `ruff` and `mypy` before opening a PR and
keep the existing conventions: code, docstrings, and comments in English; user-facing
strings go through the i18n catalog (`src/bot/i18n/locales/`) — English (`en.py`) is the
source of truth, Russian, Ukrainian, and Spanish are translations of it, never hard-code a UI string.
Adding a new message means adding it to every locale (the `python scripts/check_i18n_locales.py`
parity check, which CI runs, fails otherwise).

---

## Security

The bot holds cloud-provider API keys and can power-manage live servers. See
[SECURITY.md](SECURITY.md) for the disclosure process and operator hardening notes.

---

## License

Source-available under the [PolyForm Noncommercial License 1.0.0](LICENSE) — **not** an
OSI open-source license. You may install, run, and modify this bot for **noncommercial
purposes only**: personal, educational, research, or other non-profit use. **Commercial
use is not permitted.**
