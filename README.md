# Nodeglow

Self-hosted infrastructure monitoring with **log intelligence** and
**incident correlation**: host checks, remote probes, a Rust agent, syslog,
SNMP and 32 integrations in one place, with one consistent answer to "what is
broken right now, and what changed since I last looked".

Nodeglow runs as a small Docker Compose stack (PostgreSQL, ClickHouse, a
FastAPI backend, a Next.js UI and an update sidecar) on a single Linux host.
It is free and open source: all of it is licensed under the
[AGPL-3.0](LICENSE).

![Overview during an outage: a failed switch and the hosts behind it grouped into one incident, "Needs a look", at a glance, hosts by checker](docs/screenshots/overview-dark.png)

<details>
<summary>More screenshots (demo data)</summary>

| | |
|---|---|
| ![Overview, light theme](docs/screenshots/overview-light.png) | ![Hosts with the unified state](docs/screenshots/hosts.png) |
| ![Incidents with affected hosts](docs/screenshots/incidents.png) | ![Topology tree with the branch below a failed switch](docs/screenshots/topology.png) |
| ![Logs](docs/screenshots/logs.png) | ![Topology tree, light theme](docs/screenshots/topology-light.png) |

</details>

---

## Features

**Monitoring**

- **Host checks** — ICMP, TCP and HTTP(S) per host. HTTP checks can set
  method, path, expected status, a keyword and redirect handling, and record
  why a check failed.
- **One host state everywhere** — `up`, `degraded`, `warning`, `down`,
  `unknown`, `maintenance`, `disabled`, computed by one probe-aware rule for
  lists, badges, dashboard and topology. No fresh data means `unknown`, never
  a stale green.
- **Remote probes** — let an enrolled agent run the checks for hosts in
  networks the server cannot reach; a silent probe turns its hosts `unknown`.
- **Agent** — Rust agent for Linux and Windows: CPU, memory, disks, network,
  processes, Docker, temperatures, journal / Windows Event Log, watched
  services (a stopped service raises an incident), disk limits (a nearly
  full volume shows on the overview, a full one raises an incident), signed
  auto-update.
- **Integrations** — 32 built-in collectors (table below), one Python file
  each.
- **SNMP** — MIB upload, OID browser, polling with thresholds.
- **Certificates** — TLS expiry tracking, discovered by the network scanner.
- **Discovery and scans** — subnet scans with port/service identification and
  an inbox of things to review (new ports, certificates).
- **Uptime and SLA** — 24 h / 7 d / 30 d availability, history heatmaps,
  latency thresholds per host or globally.

**Logs**

- **Syslog receiver** — UDP/TCP (RFC 3164/5424), stored in ClickHouse, with
  host auto-assignment, full-text search, a live tail that filters "severity
  N or worse", and an optional sender allowlist.
- **Log intelligence** — template extraction ("log patterns"), auto-tagging,
  noise scoring, burst detection, per-host rate baselines with spike and
  silence detection, and precursor patterns learned from past incidents.
- **Traffic** — interface bandwidth and top talkers.

**Alerting and incidents**

- **Incident correlation** — groups related failures (several hosts down,
  syslog + ping, integration + host) into one incident with its affected
  hosts.
- **Alert rules** — custom conditions (contains, regex, numeric operators) on
  any field.
- **Notifications** — Telegram, Discord, e-mail, webhook, Microsoft Teams,
  Slack, ntfy, PagerDuty, Opsgenie and Jira Service Management (the last
  three not in 2.0.0). Channel secrets are encrypted and write-only.
- **Inbound events** — other systems (Alertmanager, scripts) open and
  resolve incidents through the API.
- **Maintenance windows** — one-off and recurring; hosts in a window are
  shown as `maintenance` and do not alert.

**Operations**

- **Overview dashboard** — health, open incidents, internet/WAN, topology,
  groups, latency, syslog, availability and "since your last visit", from a
  single `GET /api/v2/dashboard`; a full change feed on `/changes`.
- **Weekly report** — scheduled e-mail summary of incidents, availability,
  syslog and certificate expiry.
- **Self-monitoring** — Nodeglow raises ordinary incidents when one of its own
  jobs or data sources stops working.
- **Users and access** — admin / editor / read-only roles, optional LDAP,
  API keys with the same roles, audit log.
- **Updates and backups** — one-click updates with signature verification,
  a database dump before every update and a daily scheduled dump, encrypted
  JSON export.
- **AI (opt-in)** — off until an admin enables it; Anthropic, Azure OpenAI or
  any OpenAI-compatible endpoint including local models (Ollama, vLLM, LM
  Studio); personal data and secrets are redacted before anything is sent.
  The AI features (Glow, postmortem drafts, the daily summary) are part of
  every installation.
- **UI** — keyboard-driven (command palette, `g …` shortcuts), light, dark or
  system theme, works on phones; fonts are self-hosted, nothing is loaded from
  third-party CDNs.

### Integrations

"Tested against" names the version of the real product that the
integration was last checked against in a test setup: connected through the
UI, values compared with the product itself, then a stopped target, wrong
credentials and the recovery. "Never ran against a real system" means it was
written from the vendor's API documentation only, so expect rough edges and
please report what you find. "Not yet tested here" means it has been in use
for longer but has not been through that test yet. Details are in the
[integration test matrix](https://github.com/jubacCH/Nodeglow/issues/157).

| Integration | What is monitored | Tested against |
|---|---|---|
| **Proxmox VE** | Nodes, VMs, LXC containers — CPU, RAM, disk, IO rates; last backup per guest (backup files and vzdump task logs, failed runs with the reason); nodes, VMs and LXCs imported as hosts (nodes at the address Nodeglow reaches them, an address entered for a node stays, LXCs by their static address); an API token with the PVEAuditor role on / is enough | Proxmox VE 9.3.1, a single node (2026-12-29) and a two-node cluster: quorum lost, node powered off, node without status (2026-12-30); not yet: larger clusters, running VMs (no nested virtualisation here), HA, Ceph |
| **UniFi** | APs, switches, clients, signal strength, PoE ports | UniFi Network Application 10.6.111, self-hosted, with an access point and a switch simulated over the inform protocol (2026-12-25, retested 2026-12-30); not yet: UniFi OS consoles, gateways (WAN, speed tests), clients |
| **UniFi NAS** | Storage, volumes, RAID | Not yet tested here |
| **Pi-hole** | Query stats, blocking %, top domains and blocked domains, local DNS records, blocking on or off | Pi-hole 6 (FTL 6.9.1; 2026-12-24, retested 2026-12-30, also over HTTPS and with two-factor authentication and an app password) and Pi-hole 5.18.3 (2026-12-24) |
| **AdGuard Home** | Query stats, blocking %, top domains, filtering on or off | AdGuard Home 0.107.71 (2026-12-24, retested 2026-12-30) |
| **Technitium DNS** | Queries, blocking, cluster health, available updates | Technitium DNS Server 15.6.2 (2026-12-24, retested 2026-12-30) |
| **Portainer** | Containers per environment (unhealthy, restarting), stacks, environments Portainer cannot reach | Portainer CE 2.45.6 (2026-12-24, retested 2026-12-30) |
| **TrueNAS** | Pool usage and health, disks with temperatures, TrueNAS's own alerts, system info; TrueNAS 25.04 and later over the WebSocket API with an API key and the user it belongs to (HTTPS only: TrueNAS revokes keys sent over plain HTTP), older versions over the REST API | Not yet tested here; against TrueNAS 27.0.1 only the connection and a wrong API key were checked (2026-12-30), not yet the collected values |
| **Synology DSM** | Volumes, shares, CPU, RAM, SMART | Not yet tested here |
| **pfSense / OPNsense** | OPNsense: CPU, memory, uptime, version, assigned interfaces (link lost), gateways (down, packet loss, delay); a non-admin API user needs the privileges Lobby: Dashboard, Diagnostics: System Activity, Status: Interfaces and System: Gateways. pfSense (needs the REST API package, v2 or v1): CPU, memory, uptime, version, interfaces (link lost), gateways (down, packet loss, delay); a non-admin user needs the v2 privileges api-v2-status-system-get, api-v2-system-version-get, api-v2-system-hostname-get, api-v2-status-interfaces-get, api-v2-status-gateways-get and api-v2-interfaces-get (whether an interface is enabled; a disabled one does not alert); v1 has no CPU usage or uptime | OPNsense 26.7 (2026-12-29); pfSense CE 2.7.2 with REST API package v2.4.3 and v1.9.1 (2026-12-29) |
| **Home Assistant** | Entities per domain, unavailable entities, pending updates, automations, recovery or safe mode | Home Assistant 2026.12.3 (2026-12-24, retested 2026-12-30) |
| **Gitea** | Repos, users, organisations, open issues per repo, version | Gitea 1.25.3 (2026-12-24, retested 2026-12-30) |
| **phpIPAM** | Subnets with usage and phpIPAM thresholds, addresses (Offline ones as inactive); import into Hosts with a button and an optional interval | phpIPAM 1.9.5 (2026-12-24, retested 2026-12-30) |
| **Speedtest** | Download, upload, latency — Ookla CLI if bundled (`BUNDLE_OOKLA=1`, own builds only), otherwise `speedtest-cli` (often reports no latency; [pin a close server](docs/OPERATIONS.md#speedtest)) | `speedtest-cli` 2.1.3 against the public speedtest.net servers (2026-12-25, retested 2026-12-30); the Ookla CLI not yet |
| **UPS / NUT** | Battery charge, runtime, load, voltages, on battery, low battery, battery to replace, overload, forced shutdown | Network UPS Tools 2.8.2 (2026-12-24, retested 2026-12-30) |
| **Redfish / iDRAC** | Server health (incl. rolled-up memory and CPU faults), temperatures, fans, power supplies, power draw, system info | DMTF Redfish Mockup Server 1.3.0 (public-rackmount1, simulated BMC; 2026-12-25, retested 2026-12-30); not yet against a real iDRAC, iLO or other BMC |
| **Swisscom Internet-Box** | WAN status, connected devices, device info | Not yet tested here |
| **Cloudflare** | Zones, DNS records, analytics, security events | Not yet tested here |
| **Nginx Proxy Manager** | Proxy hosts, certificates and their expiry, redirections, streams, hosts NPM cannot serve because nginx rejected their configuration | Nginx Proxy Manager 2.17.1 (2026-12-24, retested 2026-12-30) |
| **Proxmox Backup Server** | Datastore usage, backup age per group (all namespaces), verification, failed tasks; the API token (and, with privilege separation, its user) needs the Audit role on `/` | Proxmox Backup Server 4.2.16 (2026-12-24, retested 2026-12-30) |
| **Veeam Backup & Replication** | Job results and age, repository capacity, sessions | Never ran against a real system |
| **Synology Backup** | Hyper Backup and Active Backup for Business task results | Never ran against a real system |
| **Prometheus exporter** | Any `/metrics` endpoint, with your own alert rules per series | node_exporter 1.10.2 (2026-12-24, retested 2026-12-30) |
| **Domain expiry** | Registration expiry and hold status via RDAP; host names such as www.example.com are checked as their registered domain (registries without expiry data, such as .ch and .nl, are shown as not readable) | Public RDAP of .com, .org, .dev, .uk, .fr, .nl and .swiss (2026-12-25, retested 2026-12-30) |
| **Microsoft 365 / Entra ID** | Service health, licence usage, expiring app secrets and certificates | Never ran against a real system |
| **VMware vSphere** | Hosts, VMs, datastores, vCenter appliance health | Never ran against a real system |
| **FortiGate** | CPU, memory, interfaces, IPsec tunnels, HA, FortiGuard licences | Never ran against a real system |
| **Kubernetes** | Nodes, failing pods, stalled workloads, pending volume claims; trusts the cluster's own CA | k3s v1.37.4 API server, with nodes and pods simulated by kwok 0.8 (2026-12-24; the API server retested without nodes 2026-12-30); not yet against a cluster with real kubelets |
| **NetBox** | Sites, devices, VMs, prefixes, an incident per device marked failed, optional import into Hosts | NetBox 4.7.8 (2026-12-24, retested 2026-12-30) |
| **Hetzner Cloud** | Servers, volumes, load balancers, traffic quota | Never ran against a real system |
| **Infomaniak** | Products, expiry, locked or in maintenance | Never ran against a real system |
| **Exoscale** | Instances, SKS clusters, DBaaS, load balancers | Never ran against a real system |

---

## Quick start

### Install a release (recommended)

This README and `docs/` describe `main`, which can be ahead of the latest
release. `install.sh` installs the latest release; for exactly that version,
read the docs at its tag (branch menu → Tags, or the
[website](https://jubacch.github.io/Nodeglow/)'s "Installation guide" link).
A few differences that matter for a new installation are marked "Not in
2.0.0" here. Everything else that is new since 2.0.0, such as inbound events
and the integrations added since then, is listed under [Unreleased] in
[CHANGELOG.md](CHANGELOG.md).

Signed multi-arch images from GHCR, no build on your host:

```bash
curl -fsSLO https://github.com/jubacCH/Nodeglow/releases/latest/download/install.sh
sudo sh install.sh            # → /opt/nodeglow, prints the URL when ready
```

`install.sh` checks the prerequisites, generates `.env` with fresh secrets,
pulls and (with cosign installed) verifies the images, and starts the stack.
Air-gapped: `sudo sh install.sh --offline nodeglow-X.Y.Z-offline-amd64.tar.gz`.
A release candidate needs the `install.sh` of that release and `--version`
([Install (online)](docs/INSTALL.md#install-online)).
Then open `http://<host>:8000` and finish the setup wizard right away — it
creates the admin account.

The wizard asks for the **setup token**, so that only the person installing can create the admin account: `install.sh` prints it (it is `NODEGLOW_SETUP_TOKEN` in `.env`). Started without the installer, the backend logs it at start (`docker compose logs nodeglow | grep 'Setup token'`).

> **Not in 2.0.0.** The setup token comes with the next release. 2.0.0 prints
> no token and its wizard asks for none: whoever reaches port 8000 first can
> create the admin account, so finish the wizard right after the install.

Next, add the first host and set up a notification channel:
**[First steps](docs/INSTALL.md#first-steps)**. Notifications are off on a new
installation until you turn on **Send notifications** under Settings →
Notifications.

Requirements: Linux x86_64 or arm64, Docker Engine 20.10+ with Compose v2,
2 vCPU / 4 GB RAM / 20 GB SSD. Everything else — upgrades, backups,
signature verification — is in **[docs/INSTALL.md](docs/INSTALL.md)**.

### Run from source

For development, or if you want to build the images yourself:

```bash
git clone https://github.com/jubacCH/Nodeglow.git nodeglow
cd nodeglow

# Required: compose refuses to start without these two secrets.
cp .env.example .env
sed -i "s/^POSTGRES_PASSWORD=.*/POSTGRES_PASSWORD=$(openssl rand -hex 24)/" .env
sed -i "s/^UPDATE_SIDECAR_TOKEN=.*/UPDATE_SIDECAR_TOKEN=$(openssl rand -hex 32)/" .env
# Strongly recommended: the key that encrypts stored credentials.
# Back it up separately — no database backup contains it.
echo "SECRET_KEY=$(openssl rand -hex 32)" >> .env

APP_VERSION=$(head -n1 VERSION) docker compose up -d --build
```

Open **http://localhost:8000**. A checkout-based installation updates itself
from `main` (git mode of the updater); see
[OPERATIONS.md → Updating](docs/OPERATIONS.md#updating). Frontend development
with hot reload: [frontend/README.md](frontend/README.md).

### Install an agent

Create an install token under **Infrastructure → Agents & Probes**; the page
shows the ready-made command (tokens expire, default 24 h):

```bash
# Linux
curl -fsSL 'http://YOUR_SERVER:8000/install/linux?token=<INSTALL_TOKEN>' | sudo bash
```

```powershell
# Windows (PowerShell as Administrator)
irm 'http://YOUR_SERVER:8000/install/windows?token=<INSTALL_TOKEN>' | iex
```

The agent enrolls with its token, creates its host, reports every 30 s,
checks for updates every 5 minutes (SHA-256 plus an Ed25519 release signature
made in CI, see [docs/OPERATIONS.md](docs/OPERATIONS.md#agent-updates)) and can be switched into probe mode from the UI.

---

## Architecture

```
          browser ──► frontend (Next.js 15, :8000) ──► backend (FastAPI, :8000 internal)
agents / probes ──────────────┘                         │  API, scheduler, syslog receiver,
syslog senders ──► 514/udp, 1514/tcp ───────────────────┤  collectors, correlation, alerting
                                                        ├──► PostgreSQL 16  (config, hosts, incidents, patterns)
                                                        ├──► ClickHouse 26.8 (pings, metrics, syslog — TTL)
                                                        └──► updater sidecar (updates, scheduled dumps)
```

| Part | Directory | Stack |
|---|---|---|
| Backend | `backend/` | Python 3.12, FastAPI, SQLAlchemy 2 (async), Alembic, APScheduler |
| HA, AI, multi-tenancy, SSO | `backend/features/` | plugged into the core through `backend/extensions.py` |
| Frontend | `frontend/` | Next.js 15, React 19, TypeScript, Tailwind, TanStack Query, ECharts; Node 22 |
| Agent | `agent/` | Rust (Tokio, reqwest), Linux and Windows |
| Updater | `sidecar/` | Python, Docker socket; git mode (build from checkout) or image mode (signed releases) |
| Releases | `.github/workflows/release.yml`, `scripts/` | GHCR images, cosign, `install.sh`, offline bundle |

The backend is a single process that runs the API, the scheduler, the syslog
receiver and all collectors. Collectors write snapshots to PostgreSQL and time
series to ClickHouse; the correlation engine and alert rules turn them into
incidents; the UI reads everything through the REST API (`/api/v1`,
`/api/v2`) and a WebSocket. Design and API details: [docs/README.md](docs/README.md).

---

## Documentation

| | |
|---|---|
| [docs/INSTALL.md](docs/INSTALL.md) | Installing and upgrading a release, offline installs, verifying signatures |
| [docs/OPERATIONS.md](docs/OPERATIONS.md) | Sizing, ports, hardening, updates, backups, the encryption key, former license keys, AI, troubleshooting, **configuration reference** |
| [docs/API.md](docs/API.md) | REST API: authentication, v1 and v2 endpoints |
| [docs/README.md](docs/README.md) | Index of all documentation, current and historical |
| [CHANGELOG.md](CHANGELOG.md) | Changes per release |

---

## Contributing

Bug reports, fixes, integrations and docs are welcome. Every commit needs a
DCO sign-off (`git commit -s`), nothing else — see
[CONTRIBUTING.md](CONTRIBUTING.md). Security issues: please use GitHub's
private vulnerability reporting, not a public issue.

## License

Nodeglow is licensed under the [GNU AGPL-3.0-only](LICENSE), all of it.
Details: [LICENSING.md](LICENSING.md). Third-party licenses:
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
