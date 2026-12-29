# Operating Nodeglow

What you need to run this in production: updating, backing up, restoring, and
working out what is wrong when something looks off.

Installing a release: [INSTALL.md](INSTALL.md). Running from a git checkout:
[README → Run from source](../README.md#run-from-source). Everything below
applies to both unless a section says otherwise. All environment variables
are listed in the [Configuration reference](#configuration-reference).

---

## Before you go live

### System requirements and sizing

Nodeglow runs as **one backend process** (a single uvicorn worker running the
API, the scheduler, the syslog receiver and all collectors) next to
PostgreSQL, ClickHouse, the Next.js frontend and the updater. The numbers
below come from a load test of `main` after 2.0.0 (December 2026, scripts in
[tools/loadtest](../tools/loadtest/README.md), all results in the issue
"Load test results").

| | Minimum | Comfortable |
|---|---|---|
| CPU | 2 vCPU | 4 vCPU |
| RAM | 4 GB | 8 GB |
| Disk | 20 GB SSD | 50 GB+ SSD, depending on syslog volume |
| OS | Linux with Docker Engine 20.10+ and Compose v2 | |

- The Postgres defaults in `docker-compose.yml` (`shared_buffers` 512 MB,
  `effective_cache_size` 1.5 GB) assume a 4–8 GB host. Lower them via
  `POSTGRES_SHARED_BUFFERS` / `POSTGRES_EFFECTIVE_CACHE_SIZE` on smaller hosts.
- ClickHouse alone wants about 1 GB of RAM and is what grows with syslog
  volume. Its tables are TTL-reaped; plan disk for your retention × message
  rate.
- A git-mode update needs **2 GB free** (preflight check) for the image build.
- **Measured:** 500 hosts (ICMP, HTTP and TCP checks every 60 s), 100 agents
  (a report every 30 s) and 50 syslog messages/s, with the containers limited
  to 1 CPU / 1.5 GB (backend), 0.9 CPU / 1.5 GB (ClickHouse) and 0.6 CPU /
  1 GB (PostgreSQL). Peak memory: backend 150 MB, ClickHouse 425 MB,
  PostgreSQL 95 MB. Average CPU stayed below 15 % of one core for the backend
  and 25 % for ClickHouse. A check round of 500 hosts took about 3 s, with a
  fifth of them unreachable about 6.5 s; no round was skipped and every
  result was stored. Agent reports took 150 ms at the 95th percentile, the API
  calls behind the overview, hosts, logs and incidents pages under 130 ms
  (median) and 260 ms (worst). The frontend and the updater were not part of
  the test; the minimum above leaves room for them.
- **More than 500 hosts was not measured.** Checks run 50 at a time, and an
  unreachable host holds its slot for the full timeout (2 s ping, 3 s TCP,
  5 s HTTP), so many hosts down at once stretches a round towards the
  interval; from the round times above, about 1000 hosts at 60 s should still
  fit. Scheduled jobs are `max_instances=1`: a round that overruns is skipped,
  not stacked, and the self-check raises an incident when a job stops
  completing.
- **Syslog rate limits:** by default the receiver takes at most 500 messages
  per sender address and 10 000 messages in total per 10 s window (50 and
  1000 per second on average); more is dropped and counted in
  `nodeglow_syslog_messages_dropped_total{reason="rate_limit_ip"}` or
  `{reason="rate_limit_global"}`. A central syslog server or a relay that
  forwards for many devices is one sender: raise `NODEGLOW_SYSLOG_RATE_MAX`
  for it (see [Advanced backend settings](#advanced-backend-settings)). Above
  about 1000 UDP messages/s some datagrams can be lost in the kernel's socket
  receive buffer before Nodeglow sees them (measured with the old default
  buffer of 208 KB). Nodeglow asks for a 4 MB buffer
  (`NODEGLOW_SYSLOG_UDP_RCVBUF`), but the kernel grants at most
  `net.core.rmem_max`, often 208 KB; the backend logs the size it got at
  startup. For high UDP rates raise the limit on the Docker host, e.g.
  `sysctl -w net.core.rmem_max=4194304` (persist it in
  `/etc/sysctl.d/`), and restart the backend. Losses that still happen are
  counted in `nodeglow_syslog_messages_dropped_total{reason="socket_buffer"}`,
  logged as a warning at most every five minutes, and System status shows
  the Syslog receiver as degraded for ten minutes after one. TCP senders do
  not lose messages this way (TCP was not part of the test).
- <a id="syslog-from-unknown-sources"></a>**Syslog from unknown sources:**
  with the host allowlist on (the default of a new installation) only
  addresses of known hosts may send syslog. A device that sends before it is
  added as a host is refused, and that is never silent: each refused UDP
  message (and each refused TCP connection) is counted in
  `nodeglow_syslog_messages_dropped_total{reason="unknown_source"}`
  (`{reason="relay_not_allowed"}` for lines a probe relays), the backend logs
  a warning naming the source at most every five minutes per source, and the
  logs page lists the sources refused during the last day with a link that
  adds one as a host. A new host's address is accepted within two minutes
  (the host cache refresh). The list is kept in memory: a backend restart
  starts it again. The backend logs the allowlist state when the listener
  starts and whenever it changes.
- Scaling out is not supported out of the box. `REDIS_URL` makes the rate
  limiter multi-process safe; scheduler leader election across several
  backend processes (only one runs the jobs) runs whenever `REDIS_URL`
  reaches the backend. With leader
  election, jobs only run on the instance that holds the Redis lease: while
  Redis does not answer, an instance without the lease runs no checks and
  sends no alerts. After 30 s it logs an ERROR, System status shows
  Background jobs as "Stalled", and `/readyz` reports
  `"scheduler": {"state": "stalled", ...}` (still HTTP 200, so the UI stays
  reachable). Set up an external monitor ([heartbeat](#who-tells-you-when-nodeglow-itself-is-down)) or watch
  that field. Do not set `REDIS_URL` for a single backend process. The syslog listener and the shipped compose
  files assume a single backend either way, and they do not pass `REDIS_URL`
  to the backend — see [Advanced backend settings](#advanced-backend-settings).
- Features: every image includes HA, AI, multi-tenancy and SSO (see
  [LICENSING.md](../LICENSING.md)); `GET /api/v2/features` lists them. No key is needed; each feature stays off until it is
  configured (see [Former license keys](#former-license-keys)).

### Ports and firewall

| Port | Proto | Direction | Purpose | Expose to |
|---|---|---|---|---|
| 8000 | tcp | inbound | Web UI and API (frontend, proxies to the backend) | Users and agents; put TLS in front |
| 514 | udp | inbound | Syslog (mapped to container 1514) | Devices that send logs |
| 1514 | tcp | inbound | Syslog over TCP | Devices that send logs |
| 514 (configurable) | udp + tcp | inbound **on a probe host** | [Probe syslog relay](#probe-syslog-relay), only where switched on | Devices in the probe's network |
| 8000 (backend), 5432, 8123, 9100 | tcp | internal only | Backend, Postgres, ClickHouse, updater | Docker network only — never publish |
| varies | icmp/tcp/udp | outbound | Checks, integrations (HTTPS APIs), SNMP 161/udp | Monitored networks |
| 443 | tcp | outbound | Notifications (Telegram, Discord, Teams, Slack, ntfy, webhooks), the AI provider if AI is enabled, GeoIP updates, GitHub / GHCR for updates | Internet |
| 25/465/587 | tcp | outbound | E-mail notifications, if configured | Your SMTP server |

**Agents** connect *to* the server on the UI port (8000, or 443 behind a
reverse proxy) and need no inbound port on the agent host. Use the address
agents can reach in the install command — the server's own idea of its address
is wrong behind NAT or a proxy.

`UI_BIND` and `SYSLOG_BIND` in `.env` restrict which host address the ports
bind to — `UI_BIND=127.0.0.1` when a reverse proxy on the same host is the only
way in.

**Client addresses.** The sign-in limits and the audit log use the address of
the client. The frontend works it out and passes only that address on to the
backend: it starts with the address that connected to it, and as long as that
address is a trusted proxy, it takes the next address to the left in the
`X-Forwarded-For` header that proxy sent. The trusted proxies are set with
`TRUSTED_PROXIES` in `.env` (addresses or CIDR ranges, comma-separated). By
default that is loopback, the private ranges and the shared address space of
carrier-grade NAT and Tailscale/Headscale (`127.0.0.0/8`, `10.0.0.0/8`,
`172.16.0.0/12`, `192.168.0.0/16`, `100.64.0.0/10`, `::1`, `fc00::/7`), so a
reverse proxy on the LAN, on the Docker host or on a tailnet passes the real client on without configuration
in Nodeglow, and an IPv4 client reaching Nodeglow from a public address cannot
choose its address (for IPv6 clients see the list below). The proxy itself
has to set or append `X-Forwarded-For`. Caddy, Traefik and Nginx Proxy Manager
do that by default. Plain nginx does not: add
`proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;` next to
`proxy_pass`, otherwise every request seems to come from the proxy, all clients
share one sign-in limit and the audit log shows only the proxy's address.

What the default does not cover:

- Any client whose own address is in the trusted ranges (on your LAN, in a
  ULA range or on a tailnet) can name its own address, both when it connects
  to port 8000 directly and when it goes through the proxy: the proxy appends
  the client's real address, which is trusted, so the frontend takes the value
  the client sent left of it. Such a client can get around the per-address
  sign-in limits and put a made-up address into the audit log. Keeping port
  8000 reachable only from the proxy does not close this. Only setting
  `TRUSTED_PROXIES` to the proxy's own address does (for example
  `TRUSTED_PROXIES=192.168.1.10`).
- With rootless Docker or Docker Desktop, and for connections through
  `docker-proxy` from the Docker host itself, every client reaches the frontend
  from the Docker network gateway, which is a private address. There a client
  can write any address into the header, which defeats the per-address sign-in
  limits and puts a made-up address into the audit log. A reverse proxy is
  required there, not just recommended: run it on the same host and set
  `UI_BIND=127.0.0.1`, so the proxy is the only way in.
- IPv6 clients, when the published port accepts IPv6 connections but the
  Docker network has no IPv6 (the default of the shipped compose files):
  Docker's `docker-proxy` carries these connections, so they too arrive from
  the network gateway and can name any address, from anywhere on the internet.
  The remedy is the same: a reverse proxy on the host and `UI_BIND=127.0.0.1`.
  Narrowing `TRUSTED_PROXIES` instead does not help here: all IPv6 clients
  would then share the gateway's address and one sign-in limit. To check your
  installation, sign in over IPv6 and look at the audit log: an address like
  `172.18.0.1` there means the connection came through the gateway.
- A proxy whose address is outside these ranges (a public address such as a
  CDN edge, or a link-local address) is taken as the client itself: all its
  clients then share one sign-in limit, a few wrong passwords from anyone lock
  everybody out for a while, and the audit log shows only the proxy. Add the
  proxy to `TRUSTED_PROXIES`. If you set `TRUSTED_PROXIES`, it replaces the
  default list, so include every proxy in front of Nodeglow.

### Hardening checklist

- [ ] `POSTGRES_PASSWORD` and `UPDATE_SIDECAR_TOKEN` are random
      (`openssl rand -hex 32`), not the `.env.example` values.
- [ ] `SECRET_KEY` is set in `.env` and escrowed separately
      ([The encryption key](#the-encryption-key)); the backend logs no
      SECRET_KEY warning on start.
- [ ] TLS terminates at a reverse proxy (Caddy, nginx, Traefik, NPM) in front of
      port 8000; plain 8000 is not reachable from untrusted networks
      (`UI_BIND=127.0.0.1` or a firewall rule).
- [ ] `TRUSTED_PROXIES` is set to the reverse proxy's own address
      ([Client addresses](#ports-and-firewall)), so clients on the LAN cannot
      choose the address the sign-in limits and the audit log use.
- [ ] Syslog ports are reachable only from the networks that send logs
      (`SYSLOG_BIND` or a firewall rule); keep the syslog host allowlist on
      (Settings, Monitoring, "Host allowlist"; new installations start with it
      on). See [Syslog from unknown sources](#syslog-from-unknown-sources).
- [ ] Backups are copied off the host
      ([Get the backups off the host](#get-the-backups-off-the-host)), and a
      restore has been tried once.
- [ ] The updater port (9100) is not published, and nothing but the backend
      can reach it.
- [ ] Agents are enrolled with per-install tokens;
      `NODEGLOW_ALLOW_SHARED_ENROLLMENT` is unset.
- [ ] Optional: `NODEGLOW_NO_NEW_PRIVILEGES=true`, after confirming ICMP checks
      still work (see the comment in `docker-compose.yml`).
- [ ] `DEBUG` is unset (it exposes the OpenAPI docs).
- [ ] The app runs as its own database user with row-level security on
      (`POSTGRES_APP_USER`, `NODEGLOW_RLS=on`; new installs have it, older
      ones: [Switching an existing install on](#switching-an-existing-install-on)).

---

## Updating

There are two kinds of installation, and the updater sidecar handles each in
its own mode (`NODEGLOW_UPDATE_MODE`, set by the compose file):

| Installation | Compose file | Updater mode | Updates to |
|---|---|---|---|
| **Release install** — customers, on-prem, air-gapped; made by `install.sh` | `docker-compose.release.yml` (copied as `docker-compose.yml`) | `image` | the newest signed **release** from GHCR |
| **Git checkout** — development, the project's own production | `docker-compose.yml` | `git` (default) | `origin/main`, built on the host |

Release installs are documented in **[INSTALL.md](INSTALL.md#upgrading)**:
the UI update there verifies the cosign signatures (fail closed), dumps the
database, pulls, installs the release's compose file, migrates and restarts;
air-gapped installs upgrade with `install.sh --offline <bundle>`. The rest of
this section describes the git mode.

### From the UI

**Administration** (gear icon at the bottom of the side rail) **→ System status →
Software updates → Update now.**

The update runs as an observable sequence and the page shows each step live:

| Step | What happens | If it fails |
|---|---|---|
| `preflight` | Checks free disk, Docker socket, database container, clean working tree, `HEAD` on `main`, and that `/data` would stay the same host directory | Nothing has been changed yet |
| `backup` | `pg_dump` of the whole database, gzipped, retention 5 | Nothing has been changed yet |
| `pull` | Fast-forwards the repo to `origin/main` | Repo updated, containers untouched — rerunning is safe |
| `build` | Builds the new images | Old containers keep serving |
| `migrate` | Applies migrations using the *new* code, before it goes live | Old containers keep serving; the backup name is shown |
| `restart` | Recreates the application containers | Shown as failed; the backup is available |
| `health` | Waits up to five minutes until the new containers run and report healthy | Release installs: the previous version is started again (below). Git installs: shown as failed with the last log lines |

**A failed step stops the chain.** Everything up to `restart` leaves the
running installation serving as before.

**If the new version does not come up** (release installs): the updater puts
the previous compose file and `.env` back and starts the previous version,
whose images are still on the host. The run is shown as failed and says
whether the previous version is running again. The database is not rolled
back: the previous version runs against the migrated schema, which is why
migrations only add in one release and remove in a later one. If the
previous version does not come up either, the message says so, and the
pre-update dump from the `backup` step is the recovery path
([Restoring](#restoring)).

### ClickHouse 26.8 on a git checkout

`docker-compose.yml` names ClickHouse 26.8, which cannot open data that only
24.8 to 25.8 have opened. The compose file refuses that start, the stack stays
down, and `docker compose logs clickhouse` shows `nodeglow: not starting.
ClickHouse 26.8 cannot open this data directly` once a minute. Nothing is
lost. In git mode neither `install.sh` nor the updater moves the data, so do it
by hand in the checkout:

1. Set the `image:` of the `clickhouse` service in `docker-compose.yml` to
   `clickhouse/clickhouse-server:25.3-alpine` and run
   `docker compose up -d --no-deps clickhouse`. Wait until
   `docker compose exec clickhouse clickhouse-client -q 'SELECT version()'`
   answers.
2. Do the same with `25.8-alpine`, then with `26.3-alpine`.
3. Put the file back (`git checkout -- docker-compose.yml`, so the updater's
   clean-tree preflight passes) and run `docker compose up -d`.

Start with the version after the one the checkout ran before: a checkout that
never changed the image is on 24.8 and starts with 25.3. Never start a version
older than one the data has seen. Syslog messages arriving during these
restarts are lost.

### Common preflight failures

**`Working tree is dirty: ...`** — a file was changed or added inside the
installation directory. The message names the files. Editing `docker-compose.yml`
or `.env` in place is the usual cause; `.env` backups are already ignored.
Move the file out of the directory, or commit it if it is a deliberate local
change.

**`HEAD is not on refs/heads/main`** — the checkout is on a branch or detached.
`git checkout main` in the installation directory.

**`The updater's Docker CLI has no buildx plugin`** — the updater image predates
the plugin, and `docker compose build` needs it.
Rebuild the updater once by hand in the installation directory:
`docker compose build updater && docker compose up -d --no-deps updater`.

**`Not enough free disk space`** — under 2 GB free. The build needs room for new
images; old ones can be reclaimed with `docker image prune`.

**`Refusing to update: compose would mount X as /data, but the running container
uses Y`** — the updater could not work out the host directory of the stack,
and recreating the containers would have attached them to a different (empty)
data directory. Nothing has been changed. Set `HOST_PROJECT_DIR` in `.env` to
the directory the stack was started from (see below), then
`docker compose up -d --no-deps updater` and retry.

### Updater: host paths

The updater sees the repository at `/opt/repo`, but the stack runs from some
other directory on the host (e.g. `/opt/nodeglow`). Compose turns relative bind
sources such as `./data` into absolute paths *before* handing them to the
Docker daemon, which then reads them as **host** paths. Older updater versions
therefore recreated `nodeglow` with `/opt/repo/data` — a directory that only
existed because Docker created it, empty — instead of the real `./data`.

The updater now:

1. takes the host directory from `HOST_PROJECT_DIR` if set, otherwise from the
   `com.docker.compose.project.working_dir` label of the running `nodeglow`
   container (written by compose when you ran `docker compose up` there);
2. links that path to `/opt/repo` inside its own container, so compose can
   read the compose file, `.env` and build contexts under the host path;
3. runs every compose command (`build`, the migration `run --rm`, `up`) with
   `--project-directory <host dir>`, so bind sources and `.env` resolve as on
   the host;
4. refuses the update in `preflight` if the `/data` that compose would mount
   differs from the one the running container uses.

A label that points at `/opt/repo` itself is ignored: it means the running
container was created by an old updater with the broken paths. In that case
set `HOST_PROJECT_DIR` explicitly, and recreate the backend once by hand from
the installation directory (`docker compose up -d --no-deps nodeglow`) so it is attached
to the real `./data` again.

**Cleaning up:** if a directory `/opt/repo` exists on the *host* and your
installation lives elsewhere, it is a leftover of that bug (typically holding
only an empty `data/geoip`). Check that no running container uses it —
`docker ps -q | xargs docker inspect -f '{{.Name}} {{range .Mounts}}{{.Source}} {{end}}' | grep /opt/repo`
must print nothing — then delete it.

### From the command line

```bash
cd /path/to/nodeglow
git pull --ff-only
APP_VERSION=$(head -n1 VERSION) docker compose build nodeglow frontend
docker compose run --rm --no-deps nodeglow python migrate.py   # optional: verify first
docker compose up -d --no-deps nodeglow frontend
```

`APP_VERSION` carries the release number from `VERSION` into the image (the
backend build context does not contain that file). Without it the build still
works, but the UI and API report the version as `0.0.0+unknown`. The UI update
does this automatically.

Migrations also run automatically on every container start, so the explicit
`migrate.py` call is only there if you want to see the result before restarting.
`SKIP_MIGRATIONS=1` in the environment bypasses it — for emergencies only, since
running new code against an old schema is what it exists to prevent.

### Upgrade policy

- **Two channels.** Git installs follow `main`: the updater only ever
  fast-forwards to `origin/main`. Release installs follow tagged releases
  (`vX.Y.Z`, cut with `scripts/release.sh`, built and signed by
  `.github/workflows/release.yml`); `VERSION` and the tag must agree, and
  [CHANGELOG.md](../CHANGELOG.md) is the release note. Pre-releases
  (`X.Y.Z-rc.N`) are offered only with `NODEGLOW_UPDATE_CHANNEL=prerelease`.
- **Updates are forward-only.** Migrations have no tested downgrade path. The
  way back from a bad update is restoring the `pre-update-*` dump together with
  the previous commit (`git checkout <old sha>` + rebuild) — or, for a release
  install, the previous `NODEGLOW_VERSION` (the updater keeps the old `.env`
  and compose file as `*.bak-<run>`) — not a downgrade migration.
- **ClickHouse never goes back.** ClickHouse cannot open data that a newer
  version has written: an older server exits during start-up and restarts in
  a loop, and `nodeglow` waits for it, so the whole stack stays down. The
  `pre-update-*` dump covers PostgreSQL only and does not help. When you go
  back, keep the ClickHouse image the data is on. For a release install,
  restore the `*.bak-<run>` `.env` and compose file, then set the `image:` of
  the `clickhouse` service in the restored compose file to the one
  `docker compose ps clickhouse` shows before you start it. For a git
  install, do the same in `docker-compose.yml` after `git checkout <old sha>`.
  This applies in particular to going back to 2.0.0 (ClickHouse 24.8) after
  an update to a release with ClickHouse 26.8; 2.0.0 runs on 26.8. Do not run
  2.0.0's `install.sh` again for that: it puts the 24.8 compose file in place
  and starts it. Never remove the ClickHouse volume to get it running: that
  loses all of its data.
- **Update regularly rather than in big jumps.** Every migration runs on every
  deploy path, so skipping releases works, but a small step is easier to
  diagnose if something fails.
- **Before updating:** check that the last scheduled backup is recent
  (`docker compose logs updater | grep "scheduled backup"`), and read the
  commit list (git mode) or the [changelog](../CHANGELOG.md) (releases) for
  anything marked as needing an `.env` change.
- **Agents** update themselves from the server after the server is updated;
  see [Agent updates](#agent-updates).

### Agent updates

Every 5 minutes an agent compares its own SHA-256 with
`GET /api/agent/version/<platform>`, downloads the new binary, checks the
hash and then requires a signature according to its **trust mode**:

| Mode | When | Accepted |
|---|---|---|
| release only | the server ever reported multi-tenant mode, or `"require_release_signature": true` in the agent's `config.json` (the multi-tenant installer writes it) | a valid **release signature** only |
| probe | the agent is or ever was a probe (single-tenant) | release signature, or the server-key signature verified with the local `update_public_key` |
| standard | every other agent of a single-tenant installation | as probe, plus — only when `config.json` has no `update_public_key` — the SHA-256 check alone (pre-P2a behaviour) |

- The **release signature** is made in CI with the release key
  (`tools/agent-release-key/README.md`); the public keys are compiled into the
  agent (`agent/src/release_keys.rs`). The server only relays the `.sig` file
  committed next to the binary in `backend/static/`; it cannot produce one,
  and nothing it sends can add or replace a release key.
- The mode is latched in `update-trust.json` next to `config.json`: a server
  that once said "multi-tenant" or "probe" cannot relax it later. Deleting the
  file (as root on the agent host) resets it.
- Multi-tenant mode means: the installation holds, or once held, more than
  one tenant, or `NODEGLOW_MULTI_TENANT=on` is set. Creating the second tenant
  stores the marker `multi_tenant_since` in the installation settings; from
  then on the mode stays on, also after that tenant is deleted and after a
  restart (agents latch it anyway). Every server process re-reads it at start
  and once a minute. In this mode the installers no longer hand out the
  server-held key, `GET /api/agent/update-public-key` answers 404, and
  `NODEGLOW_SSH_DEPLOY=auto` turns SSH deploy off. An installation with one
  tenant is single-tenant, although the tenancy code ships with every image.
  On an HA cluster a peer node can lag up to a minute behind a tenant created
  on another node; set `NODEGLOW_MULTI_TENANT=on` on every node of a
  multi-tenant HA cluster to close that gap.
- **Transition.** Agents from before release signing (no release key compiled
  in) keep updating as before: the server still signs with its own key
  (`DATA_DIR/agent_update_ed25519.key`), in every mode, so they can reach a
  release-signed build. From that build on, the table above applies.
  Single-tenant installs keep the server-key path (self-built agents); the
  release signature is preferred whenever the agent knows the key.
- A **self-built agent** (no release key, or another one) on a probe or a
  multi-tenant installation refuses every update it cannot verify against its
  own compiled keys — reinstall it with an official build.
- Not covered yet: rollback protection (a server could offer an older
  release-signed build).
- **Failed updates are reported.** When an update check fails (download
  error, hash mismatch, refused signature, the binary cannot be replaced), the
  agent logs it and sends the last error, when the failures began and how many
  checks failed with every heartbeat until a check succeeds. The agent list,
  the agent page and the host's agent card show "Self-update failing since …";
  after a day of failures a warning incident **Self-update failing** opens,
  counted from the server's first failing report, so a host clock that is
  behind cannot make it open early. It resolves once a check succeeds, the
  agent runs a new version, or the agent is disabled or removed. Restarting the agent or switching its host
  off for hours or days does not clear the failure or restart the day: the
  server keeps what it knew until the agent's next check. Only when the agent
  keeps sending heartbeats without a report for an hour (it was replaced by a
  build that cannot report) is the failure dropped. Agents older than this
  change do not report failures. Each agent has its own incident, but when
  three or more open or resolve in the same run (a broken agent binary on the
  server fails all of them at once) the channels get one message, "N agents
  cannot update themselves" or "N agents update themselves again".

### Agent clocks

Agent metrics are stamped with the server's time. Agent log lines keep the
time the agent logged them, so the server checks the agent's clock on every
log batch:

- **More than 5 minutes ahead** of the time the batch arrived, with even the
  oldest line of the batch, in two batches in a row that agree, or in one
  while that offset is already known. A single future line among lines in
  time, e.g. a forwarded Windows event from a machine whose clock is ahead,
  does not count; such a line alone is stored at the time it arrived. Such a
  batch says nothing about the clock: it keeps an offset already known and
  does not count as a batch in time (see the hold below). A batch
  made only of such forwarded events looks like a clock ahead, which is why
  one batch is not enough. A collector that only forwards events (e.g.
  `log_channels = ForwardedEvents`) from one machine whose clock is ahead is
  reported as ahead itself; fix the source machine's clock.
- **Behind**: lines can be old for good reasons. With a long report interval
  (`interval`) a line can be written right after the previous collection, and
  forwarded Windows events (`ForwardedEvents`) keep the source machine's time
  and can arrive many minutes late. So a batch counts as behind only when its
  newest line is more than **30 minutes older than the agent's previous
  heartbeat**, and only once a second such batch agrees with it, or one batch
  while that offset is already known. A single late batch is stored with its
  own times and changes nothing.
- **Hold after a batch in time**: for **6 hours** after a batch within the
  tolerance, no batch counts as off, neither ahead nor behind. A Windows Event
  Forwarding collector sends its own lines rarely and forwarded events in
  bursts, so several batches of only forwarded events can come in a row; as
  long as a batch in time (its own lines, or a source in time, and no line
  more than 5 minutes ahead) arrives at least every 6 hours, a collector with
  a correct clock is never reported. A clock that is off sends no batch in
  time, so it is still found by two batches once the 6 hours have passed. A
  collector that goes longer than 6 hours without a batch in time can be
  reported until the next one arrives.

An agent whose clock is off:

- shows **Clock off** in the agent list, "Clock is 3 h behind the server" on
  the agent page and the host's agent card (also `clock.offset_seconds` in
  `GET /api/v1/agents/{id}`), and the backend logs a warning;
- gets the lines of its batches shifted by the offset, so they land at the time
  they arrived, in their order and spacing, and show up in recent log views
  and log alert rules. The agent's own times are not kept.

A clock less than about 30 minutes behind is not detected (the bound is the
previous heartbeat, so up to one report interval more), and neither is a clock
ahead in a batch that also carries an older line (e.g. a late forwarded
event); such a batch keeps an offset already known, and otherwise the next two
batches of only its own lines detect it. A clock that
goes off within 6 hours of a batch in time is detected only once those 6
hours have passed. Until a clock
is confirmed (the first batch off), its lines are handled as before the
check: lines ahead are stored at the time they arrived, lines behind keep
their own times.
The next batch within the tolerance clears the warning. An agent that sends no
logs is not checked. The fix is time sync (NTP, `systemd-timesyncd`, Windows
Time) on the agent's host. Lines a probe relays for other devices are not
affected: their times are the devices', not the probe's.

### Agent disks

Every agent reports the use of its volumes with each heartbeat. Two limits in
**Settings → Monitoring → Agent disks** judge them (0 turns a limit off):

- **Warning**, default 85 % used: the volume shows under **Needs a look** on
  the overview ("backup-srv · / 94.7 % full", several volumes fold into one
  row), linking to the agent.
- **Critical**, default 95 % used: a critical incident **Disk almost full:
  agent mount** opens and is notified like other incidents. It is resolved
  once the volume is below the critical limit again, once the agent did not
  report the volume for three reports in a row, or once the agent is disabled
  or removed.

Both take three reports in a row by default (the setting
`agent_service_fail_reports`, shared with watched services), so a short peak does not alert, and recovery
takes as many reports below the critical limit, so a volume around the limit
does not open and close incidents. While the agent's host is in maintenance no
new incident opens; one already open stays. An agent whose hosts are all
disabled opens no disk incidents, and its open ones are resolved, as for agent
silence. Of one agent, at most 64 volumes are judged: those with an open
incident first, then the fullest. A host with more mounts (bind mounts of a
Docker or Kubernetes node) gets a warning in the backend log naming how many
were left out. Volumes with an open incident and the fullest are kept
first, so a full volume is left out only when more than 64 are full at once. One agent opens at most five
disk incidents, for the fullest volumes; the summary names the others that are
at the critical limit too. When several volumes cross the limit in the same
run (a storage backend behind many hosts fills up), the channels get one
message ("12 volumes nearly full") instead of one per volume; each volume keeps
its own incident. Optical media, disk images,
squashfs (snaps), memory filesystems and volumes reported with size 0 are
left out. A volume missing from a report (unmounted, reported with size 0, or
a network share the agent could not read this time) is dropped; if it has an
open incident, it is kept until it was missing for as many reports in a row,
so one busy NFS or SMB share does not resolve the incident and open a new one
a few minutes later. A heartbeat without any disk list keeps what is stored. A
volume that keeps growing below the limits shows up earlier, as the "full
within 30 days" forecast, once two weeks of history exist.

---

## Backups

A complete recovery needs **three** things. The automatic backups cover only
the first:

| What | Where it lives | Backed up automatically? |
|---|---|---|
| PostgreSQL database | `pgdata` volume | Yes — daily, and before every update |
| The encryption key (`SECRET_KEY`) | `.env`, or `./data/.secret_key` | **No — by design, see below** |
| `.env` (passwords, tokens) | installation directory | No |

Without the encryption key a restored database is still usable, but every
stored credential (integration passwords, API tokens, SNMP communities, SMTP
password) is unreadable and has to be re-entered.

### What is backed up automatically

The updater sidecar writes gzipped `pg_dump` files into the `backups` Docker
volume:

| File | When | Kept |
|---|---|---|
| `scheduled-<timestamp>.dump.gz` | Daily at 02:30 UTC (`BACKUP_SCHEDULE`) | `BACKUP_RETENTION` (5) |
| `pre-update-<timestamp>.dump.gz` | Before every update, prior to migrating | `BACKUP_RETENTION` (5) |

The two kinds are pruned separately, so daily dumps never push the last
pre-update dump out. A scheduled dump is skipped while an update runs (the
update takes its own), and an update requested during a dump is refused with
409 until the dump is done.

```bash
docker compose exec updater ls -lh /backups/
docker compose logs updater | grep "scheduled backup"   # ok / FAILED per run
```

`GET /api/update/backups` (admin session) lists the dumps and, under
`schedule`, the last scheduled result and the next slot.

`BACKUP_SCHEDULE` accepts `HH:MM` (daily, container clock = UTC),
`every 6h` / `every 90m` (minimum 15 minutes), or `off`. An invalid value
disables scheduled backups and says so in `docker compose logs updater`.

PostgreSQL holds configuration, hosts, rules, incidents and learned patterns —
everything that cannot be recomputed. ClickHouse holds the time series (ping
results, syslog, metrics) and is **not** included: it is reaped by TTL anyway
and would dominate the dump size. Losing it loses history, not configuration.

### Get the backups off the host

The `backups` volume lives on the same disk as the database. It protects
against a bad migration or an operator mistake, **not** against losing the
host. Copy the dumps somewhere else on a schedule — a NAS, object storage,
another machine:

```bash
# on the Docker host, e.g. from cron after 02:30 UTC
docker run --rm -v <project>_backups:/backups:ro -v /mnt/nas/nodeglow:/out alpine \
  sh -c 'cp -n /backups/*.dump.gz /out/'
```

(`<project>` is the compose project name — `docker volume ls | grep backups`.)
Off-host copying is not built in; it is the most important thing to add
yourself.

### Taking one manually

```bash
docker compose exec -T db pg_dump -U nodeglow -Fc nodeglow | gzip > backup.dump.gz
```

### Restoring

Paste the block as a whole. Each step runs only if the one before it
succeeded, so the databases are swapped only after a clean restore:

<!-- restore-block: tested by backend/tests/restore_fresh_host.sh -->
```bash
# Stop everything that uses the database, the scheduled backup in `updater` included
docker compose stop nodeglow frontend updater

# Check the file, restore into a new, empty database next to the current one,
# and swap the two only if every step succeeded, keeping the current one
gunzip -t backup.dump.gz \
  && docker compose exec -T db dropdb -U nodeglow --if-exists nodeglow_restore \
  && docker compose exec -T db createdb -U nodeglow nodeglow_restore \
  && gunzip -c backup.dump.gz | docker compose exec -T db \
       pg_restore -U nodeglow -d nodeglow_restore --no-privileges --exit-on-error \
  && docker compose exec -T db psql -U nodeglow -d postgres -1 -v ON_ERROR_STOP=1 \
       -c 'ALTER DATABASE nodeglow RENAME TO nodeglow_before_restore' \
       -c 'ALTER DATABASE nodeglow_restore RENAME TO nodeglow' \
  && echo restore-ok

docker compose start nodeglow frontend updater
```

The current database stays untouched until the swap. If the backup path is
wrong, or the file is truncated or corrupt, `gunzip -t` or `pg_restore` fails,
nothing after it runs, `restore-ok` is not printed and `nodeglow` still holds
the current data: fix the cause and run the block again.

A `pg_restore` that stopped part-way (a truncated dump, a full disk) leaves a
half-filled `nodeglow_restore` behind. The block drops it on its next run, but
if you do not run it again soon, or the disk is full, remove it now. Until
then it takes up the space it was given, and on a full disk the restarted
installation cannot write:

<!-- restore-cleanup: tested by backend/tests/restore_fresh_host.sh -->
```bash
docker compose exec -T db dropdb -U nodeglow --if-exists nodeglow_restore
```

The swap runs in one
transaction, so it either renames both databases or neither; it fails with
`database "nodeglow" is being accessed by other users` while anything still
connects to it. The `db` health check connects for a moment every few seconds,
so this error can show up even with every service stopped; it is harmless, run
the block again. If a `nodeglow_before_restore` is left over from an earlier
restore, the swap fails too: drop that database first (below).

Only once `restore-ok` was printed and the restored installation looks right,
remove the previous database:

```bash
docker compose exec -T db dropdb -U nodeglow nodeglow_before_restore
```

Until then it holds the data from before the restore. To go back, stop the
services again and rename the databases the other way round. The restore needs
free disk space for a second copy of the PostgreSQL database until
`nodeglow_before_restore` is dropped (ClickHouse is not part of it); if the
disk fills up, `pg_restore` fails before the swap and the current data stays,
but remove the partial `nodeglow_restore` (above) to free the space again.

Do not restore over the existing tables with `pg_restore --clean` instead.
It drops only the objects that are in the dump: tables and foreign keys that a
newer version added stay, the restore fails half-way, and the database is left
with current and restored rows mixed. This is the usual case when going back to
a dump taken before an update.

Into an empty database, restoring an older dump onto newer code is safe: the
container applies any outstanding migrations on start. `--no-privileges` skips
the dump's grants to `nodeglow_app`, which may not exist yet (a new host or a
new PostgreSQL cluster); the backend grants them again on every start, so do
not start it with `SKIP_MIGRATIONS=1` right after a restore.

Apart from `NOTICE: database "nodeglow_restore" does not exist, skipping`
from the `dropdb`, a successful restore prints only the two lines
`ALTER DATABASE` of the swap and `restore-ok`. Check the backend log
afterwards: `row-level security enabled and forced on N tenant tables; app
role nodeglow_app` (or `prepared, switched off` with `NODEGLOW_RLS=off`), and
the line `Encryption key fingerprint: …` must match the fingerprint you
escrowed with the key (next section), otherwise the restored credentials will
not decrypt. Without `--no-privileges` (and without `--exit-on-error`), errors
`role "nodeglow_app" does not exist` on `GRANT` statements and exit code 1 are
harmless; any other error is not.

---

## The encryption key

`SECRET_KEY` encrypts every stored credential (Fernet) and peppers API-key
hashes. It is the one piece of state that no backup in this stack contains —
deliberately: a backup that holds both the ciphertext and the key protects
nothing once it leaks.

### Where it is

- **`SECRET_KEY` in `.env`** (recommended). The backend then logs nothing
  about it.
- **Not set:** the backend uses `./data/.secret_key` in the installation
  directory, creating one on first start. It logs a warning banner on every
  start, and an ERROR banner when it had to *generate* a new key — that is the
  moment to stop if you expected an existing key, because credentials in a
  restored database are now unreadable.

Move a file-based key into `.env` (the value must be identical):

```bash
cat ./data/.secret_key            # copy this value
# add SECRET_KEY=<value> to .env, then:
docker compose up -d --no-deps nodeglow     # the warning banner must be gone
rm ./data/.secret_key
```

### Escrow it

Store the key **separately** from the database backups: a password manager or
secrets vault, or a sealed printout. Store its fingerprint next to it, so you
can later prove that a key belongs to an installation or a backup without
showing the key:

```bash
docker compose logs nodeglow | grep "Encryption key fingerprint"
# or
docker compose exec nodeglow python -c "from config import secret_key_fingerprint as f; print(f())"
```

To compute the fingerprint of an escrowed key on any machine with Python
(the key is read from the terminal, not from the command line):

```bash
python3 -c "import getpass,hashlib; k=getpass.getpass('key: ').encode(); \
  print(hashlib.sha256(b'nodeglow-secret-key-fingerprint:'+k).hexdigest()[:16])"
```

The JSON export (`POST /api/v1/backup` with `{"passphrase": "…"}`) records the
fingerprint of the key it was made with; a JSON restore under a different key
logs an error and returns a `warning` field.

The export contains password hashes, API key hashes, settings and the stored
credentials, so it is always encrypted with a passphrase chosen at export time
(at least 12 characters; scrypt + AES-256-GCM). Keep the passphrase with the
escrowed `SECRET_KEY` — without it the file cannot be restored. Restore with
`POST /api/v1/backup/restore` and `{"backup": <file>, "passphrase": "…"}`.
Unencrypted exports from older versions are still accepted, but only with
`"allow_unencrypted": true` in the body.

### Tenant keys (envelope encryption)

Since revision 046 the credentials of a tenant (integration configs, SNMP /
WinRM / SSH credentials, notification channel secrets, SMTP and phpIPAM
passwords) are encrypted with that **tenant's own data key**. The data keys
are random, stored only wrapped (encrypted) by a key derived from
`SECRET_KEY` in the table `tenant_keys`. Installation secrets (LDAP bind
password, AI provider keys, licence, GeoIP key) keep the `SECRET_KEY`
directly. Nothing changes for escrow: `SECRET_KEY` still opens everything,
and a `pg_dump` contains the wrapped keys.

- The migration 046 rewrites no credential: the old backend keeps serving
  while the updater migrates, and it can read only the old format. The new
  backend moves every credential to the tenant key when it starts, and does
  so again on every start for anything written in the old format later.
  Values that do not decrypt with the current `SECRET_KEY` are left exactly
  as they are.
- **Going back to an older version after the new one has started** needs
  the downgrade first, while the new version still runs:
  `docker compose exec nodeglow python -m alembic downgrade 044` (back to
  2.0.x; this also undoes 047 and 045: the probe syslog relay settings,
  support grants and tenant lifecycle columns are dropped). It puts every
  credential back under `SECRET_KEY`. Switching `NODEGLOW_VERSION` back alone
  leaves the credentials under tenant keys, which the old version cannot
  read (integrations fail, notifications do not go out). Restoring the
  updater's pre-update dump works as well.
- Check the state at any time (read-only, prints counts, never a secret;
  exit code 1 when something does not decrypt):

  ```bash
  docker compose exec nodeglow python -m services.tenant_keys verify
  ```

  `upgrade` moves remaining old-format values, `rotate --tenant N` gives a
  tenant a new data key and re-encrypts its secrets (the old key stays
  readable as "retired").
- Purging a deleted tenant (after its 30 days) destroys its data keys
  first, before any row is deleted: its credentials are then unreadable in the database, replicas and every dump or export taken
  afterwards, even with `SECRET_KEY` (crypto-shred). A dump or JSON export
  taken **before** the deletion contains the wrapped keys along with the
  data, so it stays readable with `SECRET_KEY` until it is deleted: keep
  backup retention within what you promise customers for deleted data.
- The JSON export decrypts nothing. It carries the credentials as stored
  and the `tenant_keys` rows (data keys wrapped by `SECRET_KEY`), so opening
  a credential from it needs the escrowed `SECRET_KEY` as well as the
  passphrase. Holding an operator API key and choosing a passphrase is not
  enough. A restore into an installation with a different `SECRET_KEY`
  warns, and its credentials do not decrypt until the original key is
  configured. To enter credentials again there instead, give each tenant a
  new key with `rotate --tenant N`.
- A backup holds no `tenants` table. Rows of a tenant that the target
  installation does not have are restored as they are, and no key is
  created for that tenant. The restore result names those tenants in
  `warning`.

### Changing it

There is no re-encryption tooling for `SECRET_KEY` itself. Setting a different
`SECRET_KEY` makes all existing credentials unreadable (the wrapped tenant keys
included); they then have to be entered again. Treat the key as permanent for
the life of the installation.

### Recovering after losing the host

1. Install Nodeglow on the new host (README, Quick start), but before the
   first `docker compose up` put the **original** `SECRET_KEY` and
   `POSTGRES_PASSWORD` into `.env`. Generate a new `UPDATE_SIDECAR_TOKEN`.
2. `docker compose up -d db` and wait until it is healthy.
3. Restore the newest off-host dump with the block in
   [Restoring](#restoring). Its stop and start lines have nothing to act on
   yet (`nodeglow`, `frontend` and `updater` were never started) and may say so. After `restore-ok`, drop
   `nodeglow_before_restore`: on a new host it is the empty database the `db`
   container created.
4. `docker compose up -d`.
5. Compare `Encryption key fingerprint` in the backend log with the escrowed
   one, then spot-check an integration that uses a stored password.

Syslog and metric history (ClickHouse) start empty; configuration, hosts,
rules and incidents are back.

---

## Row-level security

Every customer's rows carry a `tenant_id`, and two independent layers keep
them apart. The application filter (always on) adds the tenant to every ORM
query and refuses queries without one. PostgreSQL **row-level security**
(RLS) is the net under it: a policy on every tenant-owned table lets a
connection see and write only the rows of the tenant the application set
for the current transaction — also for raw SQL and for any query the filter
missed. A connection that set no tenant sees nothing.

| | New install (`install.sh`, from 2026-10) | Existing install |
|---|---|---|
| Database users | `POSTGRES_USER` owns the schema and migrates; the app runs as `nodeglow_app` | one user for everything, as before |
| `NODEGLOW_RLS` | `on` | `off` — nothing changes |
| What the migrations did | created `nodeglow_app`, its grants, the policies, RLS on | created `nodeglow_app` (cannot log in), its grants and the policies; RLS stays off |

`migrate.py` (run on every start and by every update) brings the database in
line with `.env`: it creates the app role and sets its password from the app
URL, grants it SELECT/INSERT/UPDATE/DELETE on every table, keeps a policy
`tenant_isolation` on every tenant-owned table, and enables + forces RLS when
`NODEGLOW_RLS=on` — or disables it again when it is `off`. The app role owns
nothing and cannot `TRUNCATE`, change the schema or switch RLS off; the
backup restore therefore uses the owner connection.

### Switching an existing install on

Do it in two steps, so a problem is easy to place. Take a backup first
([Taking one manually](#taking-one-manually)).

1. **Separate app user, RLS still off.** Add to `.env`:

   ```bash
   POSTGRES_APP_USER=nodeglow_app
   POSTGRES_APP_PASSWORD=<openssl rand -hex 24>
   NODEGLOW_RLS=off
   ```

   then `docker compose up -d --no-deps nodeglow`. The start (migrate.py, as
   `POSTGRES_USER`) lets `nodeglow_app` log in with that password; the app
   now connects as it. Check that the UI works as before and that the log
   shows `app login nodeglow_app` and no `nodeglow.rls` warning:

   ```bash
   docker compose logs nodeglow | grep -E "row-level security|nodeglow.rls"
   ```

2. **RLS on**, after a few days without surprises: set `NODEGLOW_RLS=on`,
   `docker compose up -d --no-deps nodeglow`. The log says
   `row-level security enabled and forced on N tenant tables` (migrate) and
   `row-level security active on N tenant tables (app role nodeglow_app)`
   (backend). In the database:

   ```bash
   docker compose exec db psql -U nodeglow -c "SELECT relname, relforcerowsecurity FROM pg_class WHERE relrowsecurity"
   ```

**Back out** at any point: set `NODEGLOW_RLS=off` in `.env` and run
`docker compose up -d --no-deps nodeglow` (RLS is switched off again, the policies stay
and do nothing); to return to one user remove `POSTGRES_APP_USER` /
`POSTGRES_APP_PASSWORD` as well. A plain `docker compose restart` keeps the
container's old environment and changes nothing.

Apply changes to these variables with `docker compose up -d --no-deps nodeglow`. An
update started from the UI does not switch RLS **on** in its migrate step
(the old backend is still serving then); the new backend switches it on when
it starts.

Turning RLS on while the app still connects as `POSTGRES_USER` protects
nothing in the Compose stack: that user is a superuser, and superusers bypass
RLS. The backend logs a warning saying so.

### What the backend checks at start

| Log (`nodeglow.rls`) | Meaning |
|---|---|
| `... NODEGLOW_RLS is off: the app sets no tenant and those tables look empty` (error) | RLS is enabled in the database but the flag is off — e.g. `SKIP_MIGRATIONS=1` after switching. Set the flag back or run migrate.py |
| `... enabled/forced on only x/y of N tenant tables — run migrate.py` (error) | Flag on, database not (yet) in line |
| `... connects as <user>, which is a superuser / BYPASSRLS` (warning) | RLS cannot apply to this connection; use the app user |
| `cannot create role nodeglow_app (needs CREATEROLE)` (warning, migrate) | The owner may not manage roles (managed PostgreSQL). Not fatal: have a DBA run `CREATE ROLE nodeglow_app LOGIN PASSWORD '...' NOBYPASSRLS;` and restart; migrate.py does the grants |

### Limits

- RLS is defence in depth against a *forgotten tenant predicate*, not against
  SQL injection: cross-tenant work (token lookups, installation jobs) sets a
  system bypass (`nodeglow.system`) that the app role can set itself.
- The owner's password is in the backend container's environment, because
  the container runs the migrations before the app starts.
- A dump references `nodeglow_app` in its grants. The documented restore
  uses `pg_restore --no-privileges` and the next start creates the role and
  the grants ([Restoring](#restoring)). Restored without that flag into a
  **new** PostgreSQL cluster, `pg_restore` reports those statements as errors;
  harmless, for the same reason.

### The audit log is append-only

With two database users the app role can add audit entries and read them,
but not change or delete them (`UPDATE`, `DELETE` and `TRUNCATE` on
`audit_logs` are revoked on every start). Rows are removed only over the
owner connection: when a tenant is purged, and by a backup restore.

This does not hold for an installation with a single database user (no
`POSTGRES_APP_USER`): there the app is the table owner, and an owner cannot
be bound by a grant. It is also not tamper-proof against somebody who has
the owner's password, which is in the backend container's environment (see
Limits above); for that, forward the audit log to a system the backend cannot write.

---

## Deploying agents from a probe

A probe can install the Nodeglow agent on Linux hosts in its network, and in
containers of a Proxmox node, when its own machine allows it. Nothing is
enabled by default, and the server cannot enable it.

Create `/opt/nodeglow/deploy.json` on the probe (next to `config.json`),
owned by root, mode 600 — a file others can read, or that root does not own,
is ignored:

```json
{
  "allow_deploy_agents": true,
  "credentials": {
    "lab-root": {"username": "root", "private_key_file": "/root/.ssh/id_ed25519",
                 "hosts": ["10.0.20.0/24", "*.lab.example"]},
    "pve":      {"username": "deploy", "password": "…", "hosts": ["pve1.lab.example"]}
  }
}
```

```bash
sudo install -m 600 -o root -g root deploy.json /opt/nodeglow/deploy.json
```

- **`hosts` is required** per credential: host names, `*.domain`, IP
  addresses or CIDR networks the login may be used for. The probe refuses any
  other address, also for reading a host key. This is what keeps a
  compromised server from sending a login (a password above all) to a host of
  its choosing; keep the lists tight. A name matches only as written: the
  probe does not resolve it for the check.
- The probe reports only the credential **names**; the logins stay on the
  probe. A key file needs no passphrase, or set `"passphrase"`. Use an
  ed25519 or ecdsa key: RSA keys are not supported for deploy logins.
- Not with `allow_insecure_tls`: an installed agent would not accept the
  server's certificate. Targets need systemd.
- A user other than root needs passwordless sudo (`sudo -n`); for Proxmox
  containers, for `pct`.
- The probe re-reads the file every interval; removing it (or setting
  `allow_deploy_agents` to false) switches the feature off.
- What runs on a target is fixed in the agent: it checks `uname -m` (x86_64
  only for now), copies the agent binary it downloaded from its server and
  verified against the release key, writes `/opt/nodeglow/config.json`
  (bound to the probe's server, release-signed updates only) and the systemd
  unit, and starts the service; for a container through `pct push` and
  `pct exec`. It then waits up to 45 s for the new agent to enrol.
- The first deploy to an address asks for its host key in the UI; after
  that only that key is accepted. Each run is in the probe's log and in the
  audit log.

## Probe syslog relay

Syslog from network devices normally goes straight to the server (514/udp,
1514/tcp). When the devices cannot reach the server — a remote site, a
customer network, a hosted (SaaS) installation — a **probe** can receive it
instead: the probe listens for syslog inside that network and forwards the
lines over its own agent connection (HTTPS to the UI port, nothing inbound on
the server). Every relayed message belongs to the probe's tenant and site; the
sending device's address travels with each message and is matched against the
hosts **of that site**.

### Setting it up

1. Enrol an agent in the network the devices are in and make it a probe
   (**Infrastructure → Agents & Probes**, or `PATCH /api/v1/agents/{id}` with
   `{"is_probe": true}`).
2. Switch the relay on (admin):
   `PATCH /api/v1/agents/{id}` with `{"syslog_relay_enabled": true}`, and
   optionally `"syslog_relay_port": 1514` (default 514, the same port for UDP
   and TCP). The probe picks it up with its next heartbeat (≤ its report
   interval) and starts listening on all interfaces of the probe host.
3. Point the devices' syslog at the probe's address and port. UDP (one message
   per datagram) and TCP (newline-terminated or octet-counted, RFC 6587) both
   work; at most 64 KiB per message, 64 TCP connections.
4. Check `GET /api/v1/agents/{id}` → `syslog_relay.status`: `listening`,
   `received`, `forwarded` (stored by the backend), `rejected` (refused by the
   backend: not on the allowlist, invalid, oversized), `dropped` (lost in the
   probe's buffer), `buffered`, `send_failures` and, if the port could not be
   opened, `error`. Without step 1 the backend drops what a probe relays
   (`relay_disabled`), whatever the probe does.

Ports below 1024 need privileges on Linux: the agent installed by the install
script runs as root and can use 514. An agent running as an ordinary user
reports `cannot listen on port 514: permission denied` in `status.error` and
retries every minute — use a port ≥ 1024 then. Open the port in the probe
host's firewall for the devices (Windows: an inbound rule for the agent's
executable or the port).

While the server is unreachable the probe keeps listening and buffers up to
20 000 messages / 16 MiB in memory, then drops the oldest (counted in
`dropped`); a restart of the agent loses what is buffered. Switching the relay
off (or the probe role) closes the port within one heartbeat.

### How messages are attributed

- Tenant and site come from the probe's token. Nothing in a message — its
  host name, any field the probe sends — can move it into another tenant.
- The device's host is looked up among the hosts of the probe's site first
  (host name, then address). Outside the site only a **host name** or a
  **public address** is matched, and only when exactly one site of the tenant
  knows it: `192.168.1.1` at branch A is never branch B's `192.168.1.1`.
  Reverse DNS is not used for relayed addresses — the server's resolver knows
  nothing about the customer's network.
- The per-tenant "only accept syslog from known hosts" setting applies with
  the same site rule.
- An agent that is not a probe cannot relay; it only sends its own logs, which
  are attributed to its own host by name.

### The direct listener

`NODEGLOW_SYSLOG_LISTENER` (backend environment, see [Advanced backend
settings](#advanced-backend-settings)) controls the server's own syslog ports:

| Value | Behaviour |
|---|---|
| `auto` (default) | Listens. Messages go to the default tenant as long as the installation has **one** tenant — every community install, nothing changes. With more than one tenant it refuses messages (it cannot tell whose a datagram is), logs a warning every five minutes and counts them as `nodeglow_syslog_messages_dropped_total{reason="listener_disabled"}`; use probe relays. Until the server has counted its tenants once (the database unreachable at startup) it refuses as well. |
| `on` | Listens and always files messages under the default tenant. |
| `off` | Does not open the ports at all. Hosted (SaaS) installations: syslog is probe-only. Agent logs and probe relays keep working. |

With `off` you can also remove the 514/1514 port mappings from the compose
file.

---

## Metric rollups

Ping, agent and bandwidth history is also kept as 5-minute, 1-hour and 1-day
aggregates in nine ClickHouse tables, filled by materialized views. They are
created by the `rollup_maintenance` job once the tenant rebuild is done, and
backfilled from the raw tables once. `/api/system/status` (admin) shows
the state per source under `rollups` (`ready`, `deferred: rebuild <state>`,
`created, backfill pending`, `not created`). Until a source is `ready`,
long ranges read the raw tables and reach back only as far as raw retention.

If a view or table of a backfilled source disappears, the job fails (and the
self-check raises an incident): the rollups would silently stop filling.

**Restricted tenant user.** With `CLICKHOUSE_TENANT_URL` set, Nodeglow grants
the tenant user `SELECT` on the rollup tables and adds the row policies
itself. If you manage ClickHouse access yourself
(`NODEGLOW_CLICKHOUSE_PROVISION_TENANT_USER=0`), do it for the new tables as
well, with the same grant and row policy as the raw tables, or tenant reads
fail with `ACCESS_DENIED` once a source is ready. The job logs a warning
naming them when it creates them:

`ping_checks_5m`, `ping_checks_1h`, `ping_checks_1d`, `agent_metrics_5m`,
`agent_metrics_1h`, `agent_metrics_1d`, `bandwidth_metrics_5m`,
`bandwidth_metrics_1h`, `bandwidth_metrics_1d`

**Known gap at rollout.** Each source's views start at a midnight (UTC) cutoff
and the backfill runs 10 minutes after it. A row with a timestamp before the
cutoff that reaches the raw table later than that (a delayed probe batch) is
in neither the views nor the backfill, so it is missing from the rollups. This
affects only the rollout window of each source, once.

## When something looks wrong

### Nodeglow tells you first

A `self_check` job runs every five minutes and raises **ordinary incidents**
when Nodeglow stops working properly:

- a data source that is in use stops receiving data
- a scheduled job stops completing successfully
- a probe goes quiet
- a notification channel loses an alert: still not delivered after its
  retries (5, 30 and 120 seconds). The incident names the channel, the alert
  and the error, and goes out on every other channel. It stays open, also
  on a quiet installation where the next alert is weeks away, until the next
  successful delivery or "Send test", or until the channel is removed from
  the settings. A failed test alone opens none (its answer shows the
  reason), nor does a failed weekly digest or daily AI summary: those are
  sent once, without retries

Each problem is its own incident. Those appear in the incident list like any
other alert. This exists because silent failure is the worst outcome for a
monitoring product: the UI keeps rendering while nothing is collected. Check
the incident list before assuming the platform is healthy.

### Who tells you when Nodeglow itself is down

> **Not in 2.0.0.** The external monitor, its setting and the warning
> incident without one come with the next release. On 2.0.0, watch the
> instance from outside yourself, for example `/health` from another monitor.

Nothing above helps when the scheduler has stopped, the database is gone or
the host is off: the self-check runs inside the thing that failed. Under
**Settings, System, External monitor** enter the check URL of a dead-man
service (healthchecks.io, an Uptime Kuma push monitor, another Nodeglow) and
let that service alert you when the requests stop. "Send a test request"
tries it at once. The URL is stored encrypted and not shown again.

The same can be set in `.env`, for an installation that is provisioned
without the UI. A value saved in the UI wins:

```bash
NODEGLOW_HEARTBEAT_URL=https://hc-ping.com/your-uuid
```

Without a monitor Nodeglow says so: a warning incident ("Nobody is told
when Nodeglow itself stops") and the line "External monitor" on the System
status page. Choose "run without a monitor" in the settings (or set the
variable to `off`) to accept that. When
five requests in a row fail, that is a critical incident; the error is shown
without the URL, which is the credential of the monitor.

Nodeglow requests the URL once a minute, and only while Postgres answers.
Give the service a grace time of five minutes or so; an update restarts the
backend. `/readyz` reports `scheduler_last_tick_seconds_ago` for a quick
look (`null` on an instance that is not the scheduler leader), and
`scheduler.state`: `running` for a single process; with leader election
`leader`, `standby`, `waiting` or `stalled` (Redis has not answered for more
than 30 s and this instance runs no jobs). `/readyz` needs no session, so it
leaves out the Redis error text; the backend log has it, and System status shows
it to the operator (other users only see the state).

### Host down, and when you hear about it

> **Not in 2.0.0.** 2.0.0 opens no `host_down` incident for a plain single
> host that is down; it sends a "Host offline: …" notification. Incidents
> open only when the offline host also has syslog errors
> (`host_down_syslog`) or a failing integration on it (`integration_host`),
> for hosts behind a failed parent (`upstream_failure`), and for three or
> more hosts down at once, in one subnet or across subnets
> (`multi_host_down`).

A host that fails its checks opens a `host_down` incident, whether the core,
a probe or an agent watches it. It opens after the offline grace period
(Settings, Notifications; five minutes by default) and resolves when the host
answers again; both notify. Hosts behind a parent that is down are listed in
one `upstream_failure` incident, and three or more hosts down at once in one
subnet in one `multi_host_down` incident, instead of one incident each.

That incident is titled "Network issue" only when at least half of the hosts
checked in the /24 are down. A few hosts down in a subnet that otherwise
answers are "Multiple hosts down in …". Both are critical, like a single host
down, and notify once when the incident opens. If the outage spreads to half
of the subnet (or shrinks again), the same incident changes its title and adds
a timeline entry with the new count; it does not notify again. A host whose
address answers is never counted as part of a network outage: another host on
the same address is up, or its failing checks got an answer (connection
refused, an HTTP status, a missing keyword, a certificate error). It gets its
own `host_down` incident. Every failed check needs such an answer, and only
the core's own checks count: hosts checked by a probe or an agent are always
part of the outage when they are down.

### Health at a glance

```bash
docker compose ps                    # all containers should be healthy
curl -s localhost:8000/health        # backend liveness
```

### Are the collectors actually collecting?

```bash
# Scheduler jobs: divide sum by count for the average duration
docker compose exec nodeglow python -c \
  "import urllib.request;print(urllib.request.urlopen('http://localhost:8000/metrics').read().decode())" \
  | grep -E "job_runs_total|job_duration_seconds_sum"
```

A job with only `status="failure"` and no `status="success"` has never worked.
A `last_success_timestamp` far in the past means it has stopped.

### Database load

`pg_stat_statements` is enabled, so the expensive queries are visible:

```bash
docker compose exec db psql -U nodeglow -d nodeglow -c \
  "SELECT round(total_exec_time) ms, calls, left(query,80)
     FROM pg_stat_statements ORDER BY total_exec_time DESC LIMIT 10"
```

Sequential scans on large tables usually mean a missing index:

```bash
docker compose exec db psql -U nodeglow -d nodeglow -c \
  "SELECT relname, seq_scan, seq_tup_read, n_dead_tup,
          pg_size_pretty(pg_total_relation_size(relid)) AS size
     FROM pg_stat_user_tables ORDER BY seq_tup_read DESC LIMIT 10"
```

### Disk usage

ClickHouse keeps its own telemetry under TTL, and Postgres reclaims space
through autovacuum, which is tuned more aggressively on the churn-heavy tables.
If a table is far larger than its live row count suggests, it is bloated from
past deletions and needs a one-off compaction:

```bash
docker compose exec db psql -U nodeglow -d nodeglow -c 'VACUUM FULL <table>'
```

This takes an exclusive lock for the duration — seconds for a small table, but
plan for it on a large one.

### Logs

```bash
docker compose logs nodeglow --tail 200
```

Prefer `--tail` over `--since` on a long-running container: `--since` still
scans the entire log and can take minutes.

`LOG_LEVEL` (`DEBUG`, `INFO`, `WARNING`, `ERROR`; default `INFO`) and
`LOG_FORMAT` (`text` or `json`) in `.env` control the backend log; restart the
`nodeglow` container after changing them. `json` writes one object per line
(`ts`, `level`, `logger`, `msg`, `request_id`, extras, `exc`) for Loki, Elastic
and similar. `DEBUG` also shows why integrations skipped optional data and
re-enables the per-run chatter of APScheduler and httpx.

Every HTTP request carries an ID: the `X-Request-ID` from your reverse proxy if
it sends one, otherwise a generated one. It is returned in the `X-Request-ID`
response header and appears in every log line written while handling that
request, so an error a user reports can be found with
`docker compose logs nodeglow | grep <id>`.

---

## Former license keys

Up to 2.0 these features (HA scheduler, Glow, AI postmortems, the AI
daily summary, multi-tenancy, single sign-on) needed a license key. Since 2.1
no key is needed and there is no license check: each feature is usable by
everybody and stays off until it is configured (AI: the opt-in and a
provider; HA: `REDIS_URL`; a second tenant; an identity provider).

An installation updated from 2.0 needs no change. A key installed under
Settings → License stays in the `settings` table (`ee_license`) and is
ignored; `NODEGLOW_LICENSE` and `NODEGLOW_DISABLE_EE` in `.env` are ignored as
well and can be removed.

If `REDIS_URL` reaches the backend (only through a
`docker-compose.override.yml`), scheduler leader election now runs, also
without a key. Scheduled jobs then wait until Redis answers; see
[System requirements and sizing](#system-requirements-and-sizing) for how a
stalled scheduler is reported. A single backend
process does not need `REDIS_URL`: remove it.

---

## Tenants

Multi-tenancy lets an installation hold several customers (tenants) whose
data never meets. It is off until a second tenant is created. Installation
operators manage tenants under Administration → Tenants (`/tenants`).

- **The second tenant** is refused until the ClickHouse tenant rebuild has
  completed (System → Status, `clickhouse_tenant_rebuild`) and PostgreSQL
  row-level security protects the app's connection
  ([Row-level security](#row-level-security): `NODEGLOW_RLS=on`, the app as
  `nodeglow_app`). An install that knowingly runs without RLS sets
  `NODEGLOW_TENANTS_WITHOUT_RLS=1`; the application filter is then the only
  isolation layer.
- **Suspending** stops monitoring of the tenant and every login, API key,
  agent and install token of it; nothing is deleted. **Deleting** suspends
  the tenant for 30 days (cancellable), then a background job purges every
  PostgreSQL and ClickHouse row of it, its memberships and the users who
  belong to no other tenant (audit entry `tenant.purged`). The purge
  destroys the tenant's data keys first ([Tenant keys](#tenant-keys-envelope-encryption)). The default
  tenant (id 1) cannot be suspended or deleted.
- **Plans** (Standard 30 / Professional 90 / Enterprise 365 days) cap every
  retention setting of a tenant; its admins choose within the plan. A plan
  below the tenant's stored retention lowers it after a confirmation, and
  the nightly cleanup then deletes the older history for good. The default
  tenant gets no plan; "No plan" takes a tenant back to the installation
  caps.
- **Operators see no tenant data.** A tenant's admin grants time-limited
  support access under Settings → Support access; every access is in that
  tenant's audit log (`acting_via = support`). Support access cannot manage
  users, passwords, API keys or install tokens of the tenant, and never
  makes anyone an operator.
- **Users are global.** A tenant admin can reset the password only of users
  who belong to that tenant alone; for a user who also reaches another
  tenant, the provider or the installation, only the user or an operator
  can. The AI provider, its endpoint and keys (Settings → AI) are
  installation settings: only operators change them.

---

## AI features

Glow (the chat), automatic incident postmortems and the daily AI summary send
data to a language model. They are **off until an admin opts in** under
Settings → AI. While they are off nothing is sent: Glow and the postmortem
button answer `409 {"code": "ai_disabled"}`, automatic postmortems and the
daily summary are skipped, and the UI says how to enable AI.

The switch is per installation today. All AI settings are read through one
function (`services/ai_config.load_ai_config`), so when tenants arrive the
scope changes there and not in every feature.

### Upgrading an installation that already used AI

Before the opt-in existed, configuring a Claude API key was the opt-in. On the
first start after the upgrade, an installation that **already has a Claude API
key** gets `ai_enabled=1` once, so Glow, postmortems and the summary keep
working. This is logged as a warning and written to the audit log as
`settings.ai_enabled` by `system: upgrade (existing Claude API key)`. The marker
`ai_optin_migrated` makes sure it never runs again: if you switch AI off
afterwards, it stays off. A new installation has no key at that point and
starts with AI off. Disable it under Settings → AI if you did not want it.

Every later change of the switch is recorded with who and when
(`ai_enabled_by`, `ai_enabled_at`, audit actions `settings.ai_enabled` /
`settings.ai_disabled`); provider changes are audited as `settings.ai_update`
with the names of the changed settings, never the values.

### What is sent, and where

| Feature | Sent to the model |
|---|---|
| Glow | Host counts and names of offline hosts, up to 10 active incidents (severity, title, rule), syslog counts of the last hour with up to 3 example error messages, unhealthy integrations — plus the question and the last 10 chat messages |
| Postmortem | Incident title, rule, severity, times, event timeline, up to 5 syslog patterns (one example message each, up to 3 hostnames) |
| Daily summary | 24 h of incidents, down hosts, syslog error patterns, unhealthy integrations, expiring certificates |

The destination is the provider you choose:

| Provider | Base URL | Notes |
|---|---|---|
| Anthropic | — (api.anthropic.com) | API key; model defaults to `claude-haiku-4-5-20251001` |
| Azure OpenAI | `https://<resource>.openai.azure.com` | Set the **API version** (e.g. `2024-10-21`); the model field is the **deployment name**; API key required. Pick a resource in the region you need (e.g. Switzerland North) |
| Ollama | `http://<host>:11434/v1` | No key needed; model e.g. `llama3.1:8b` |
| vLLM / LM Studio / other OpenAI-compatible | `http://<host>:8000/v1`, `http://<host>:1234/v1` | Key optional |

Keys are stored encrypted with the installation's `SECRET_KEY`, like every
other credential, and are never returned by the API. **Test connection** sends a
fixed "Reply with OK" prompt (no infrastructure data), so it works before AI is
enabled.

The base URL may point at `localhost` or a private (RFC1918/ULA) address —
local models are a primary use case and only admins can set it. Cloud metadata
endpoints, link-local, multicast, `0.0.0.0` and Nodeglow's own services (`db`,
`clickhouse`, `updater`, …) are refused, and redirects are not followed.
Note that `localhost` is the Nodeglow container itself; for a model on the
Docker host use the host's LAN address.

Only plain text completion is used (no tool/function calling), so every
provider supports every feature. Token cost in the usage card is estimated for
Anthropic only.

### Redaction

On by default. Before anything is sent, Nodeglow replaces with placeholders
such as `<IP_1>`, `<USER_2>`, `<SECRET_1>`:

- IPv4 and IPv6 addresses (not `0.0.0.0` / loopback), MAC addresses
- e-mail addresses
- usernames in common log formats: sshd (`Failed password for X`,
  `Invalid user X`, `Accepted publickey for X`), PAM (`for user X`, `user=X`),
  sudo, Windows Security events (`Account Name:`, `DOMAIN\user`, SIDs,
  `Workstation Name:`), nginx/Apache access logs (remote user), home directories
- secrets: `password=` / `token=` / `api_key:` and similar, `Bearer …`,
  credentials in URLs, Anthropic/OpenAI/AWS/GitHub/Slack/JWT token formats
- optionally hostnames and FQDNs, including the names of monitored hosts and
  integrations (Settings → AI → "Also redact hostnames")

The same value gets the same placeholder throughout one request (context, your
question and the chat history), so the model can still correlate. A value found
once is replaced wherever else it appears in that request. Built-in accounts
such as `root` or `admin` are kept, because they are not personal data and
matter for the analysis. With "Show real values in answers" on, placeholders in
the answer are mapped back inside Nodeglow; the mapping itself is never sent.
Secrets are never mapped back.

**Redaction is best effort, not a guarantee.** It recognises the patterns above;
a name in an incident title, free text in a log message, a username in a format
it does not know or a short hostname that is not in the inventory passes
through. If data must not leave your network at all, use a local model
(Ollama, vLLM, LM Studio) or keep AI off.

### Settings keys

`ai_enabled`, `ai_enabled_by`, `ai_enabled_at`, `ai_provider`
(`anthropic` | `openai_compatible`), `claude_api_key`, `ai_anthropic_model`,
`ai_openai_base_url`, `ai_openai_api_key`, `ai_openai_model`,
`ai_openai_api_version`, `ai_redact_enabled`, `ai_redact_hostnames`,
`ai_restore_placeholders`, `ai_optin_migrated`. They live in the `settings`
table and are changed through the UI (`POST /settings/ai/save`).

---

## Speedtest

The Speedtest integration measures the uplink of the machine the backend (or
a probe) runs on, once an hour by default. It uses one of two tools:

- **Ookla CLI**, when the image was built with `BUNDLE_OOKLA=1`. It measures
  download, upload and latency. The Ookla licence does not allow
  redistribution, so the release images never contain it; build your own
  image if you want it.
- **`speedtest-cli`** 2.1.3 otherwise, which is every release image. It has
  been unmaintained since 2021. Against the public speedtest.net servers it
  often cannot test latency: it then reports a fixed 1800000 ms, which
  Nodeglow discards, so the detail view shows the ping as not measured and
  says why.

Without a latency test `speedtest-cli` picks the server by distance only, and
in practice often one several hundred kilometres away. Download and upload
then depend on a long path. The detail view shows the server's ID and
distance. For more meaningful readings, pin a server close to you:

```bash
docker compose exec nodeglow speedtest-cli --secure --list | head
```

prints the servers nearest first (`ID) operator (city, country) [distance]`).
Enter an ID as **Server ID** in the integration's settings. Use `--secure`:
without it the list can differ from the servers the integration tests
against. Results differ a lot between servers; if a pinned server reports a
download of 0 or an implausible value, try the next one in the list.

## Configuration reference

Required in `.env` — the stack refuses to start without them:

| Variable | Purpose |
|---|---|
| `POSTGRES_PASSWORD` | Database password |
| `UPDATE_SIDECAR_TOKEN` | Shared secret between backend and updater. Generate with `openssl rand -hex 32` |

This is the one list of environment variables; the other documents link
here. Everything in this first table goes into `.env` next to the compose file
and is read by both `docker-compose.yml` (git checkout) and
`docker-compose.release.yml` (release install) unless the last column says
otherwise. `install.sh` generates `.env` for release installs; for a checkout,
start from `.env.example`.

| Variable | Default | Purpose | Used by |
|---|---|---|---|
| `POSTGRES_DB`, `POSTGRES_USER` | `nodeglow` | Database name and the user that owns the schema and runs the migrations | both |
| `POSTGRES_APP_USER` | `POSTGRES_USER` | Database user the app runs as; `install.sh`: `nodeglow_app`. Created by the migrations ([Row-level security](#row-level-security)) | both |
| `POSTGRES_APP_PASSWORD` | `POSTGRES_PASSWORD` | Its password; `install.sh` generates it | both |
| `NODEGLOW_RLS` | `off` | `on` enables PostgreSQL row-level security on every tenant table; `install.sh` sets `on` ([Row-level security](#row-level-security)) | both |
| `CLICKHOUSE_PASSWORD` | `POSTGRES_PASSWORD` | Separate ClickHouse password, if wanted | both |
| `POSTGRES_SHARED_BUFFERS` | `512MB` | Raise on hosts with plenty of RAM, lower on small ones | both |
| `POSTGRES_EFFECTIVE_CACHE_SIZE` | `1536MB` | Planner hint; about half the host RAM | both |
| `POSTGRES_WORK_MEM` | `8MB` | Per-operation sort/hash memory | both |
| `POSTGRES_MAINTENANCE_WORK_MEM` | `128MB` | Memory for vacuum and index builds | both |
| `SECRET_KEY` | unset (file in `./data`) | Encryption key for stored credentials. Strongly recommended; `install.sh` generates it — see [The encryption key](#the-encryption-key) | both |
| `NODEGLOW_TENANTS_WITHOUT_RLS` | unset | `1` lets multi-tenancy create a second tenant without PostgreSQL row-level security ([Tenants](#tenants)) | both |
| `NODEGLOW_ALLOW_SHARED_ENROLLMENT` | unset | `1` re-enables the legacy shared agent enrollment key; leave unset | both |
| `UI_BIND` | `0.0.0.0` | Host address for the UI port 8000 (`127.0.0.1` behind a local reverse proxy) | both |
| `SYSLOG_BIND` | `0.0.0.0` | Host address for the syslog ports 514/udp, 1514/tcp | both |
| `TRUSTED_PROXIES` | loopback, private ranges, `100.64.0.0/10` | Reverse proxies whose `X-Forwarded-For` the frontend believes (addresses or CIDR ranges, comma-separated); replaces the default list — see Client addresses under [Ports and firewall](#ports-and-firewall) | both |
| `NODEGLOW_NO_NEW_PRIVILEGES` | `false` | `true` enables no-new-privileges for the backend; verify ICMP checks afterwards | both |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` | both |
| `LOG_FORMAT` | `text` | `json` for one JSON object per line | both |
| `SKIP_MIGRATIONS` | unset | `1` skips the schema upgrade on start — emergencies only | both |
| `BACKUP_SCHEDULE` | `02:30` | Scheduled dumps: `HH:MM` (UTC), `every 6h`, or `off` | both |
| `BACKUP_RETENTION` | `5` | Dumps to keep, per kind (scheduled / pre-update) | both |
| `DB_CONTAINER` | auto | Only if the database container cannot be resolved from the compose project (e.g. `nodeglow-db-1`) | both |
| `HOST_PROJECT_DIR` | auto | Host directory the stack runs from; only if the updater cannot read it from the compose labels ([Updater: host paths](#updater-host-paths)). `install.sh` sets it | both |
| `APP_VERSION` | from `VERSION` | Build arg: the version shown in UI and API; set automatically by the UI update | checkout |
| `BUNDLE_OOKLA` | `0` | Build arg: `1` bundles the proprietary Ookla speedtest CLI — own installations only, never redistribute | checkout |
| `NODEGLOW_VERSION` | — (required) | Image tag of all Nodeglow images; changed by updates | release |
| `NODEGLOW_BACKEND_IMAGE` | `nodeglow-backend` | Only for an image of your own; the 2.0.0 values `nodeglow-backend` and `nodeglow-backend-community` are removed by the next update ([Backend image](INSTALL.md#backend-image)) | release |
| `NODEGLOW_REGISTRY` | `ghcr.io/jubacch` | Registry/namespace to pull from (mirror) | release |
| `NODEGLOW_UPDATE_CHANNEL` | `stable` | `prerelease` to be offered release candidates | release |
| `NODEGLOW_RELEASES_URL` | GitHub Releases API | `off` disables update checks (air-gapped) | release |
| `NODEGLOW_VERIFY_SIGNATURES` | `1` | `0` lets the updater install unsigned images (self-built mirrors only) | release |

`NODEGLOW_UPDATE_MODE` (`git` / `image`) is fixed by the compose file and is
not meant to be changed in `.env`.

### Advanced backend settings

The backend and the updater read a few more variables that the shipped compose
files do **not** pass through. To use one, add it to the service's
`environment` in a `docker-compose.override.yml` (merged automatically by
`docker compose` and `install.sh`; the UI updater in image mode does not read
it — see [INSTALL.md](INSTALL.md#customising-the-compose-file)).

| Variable | Service | Default | Purpose |
|---|---|---|---|
| `REDIS_URL` | `nodeglow` | unset | Shared rate-limit state across processes; also scheduler leader election (HA) |
| `DATABASE_URL`, `DATABASE_OWNER_URL` (alias `MIGRATION_DATABASE_URL`) | `nodeglow` | built from `POSTGRES_*` | The app's and the schema owner's connection. Compose builds `DATABASE_URL`; the owner is `POSTGRES_USER` on the bundled `db` only when `POSTGRES_APP_USER` is set, otherwise `DATABASE_URL`. **If you point `DATABASE_URL` at another server and use two users, set `DATABASE_OWNER_URL` too** — the backend logs an error when the two name different databases |
| `SECURE_COOKIES` | `nodeglow` | auto | `1` always marks session cookies `Secure` (otherwise only when the request or `X-Forwarded-Proto` is HTTPS) |
| `CORS_ORIGINS` | `nodeglow` | unset | Comma list of origins allowed to call the API cross-origin; not needed for the bundled UI |
| `DEBUG` | `nodeglow` | unset | `1` serves the OpenAPI docs at `/api/docs` — never in production |
| `OTEL_EXPORTER_OTLP_ENDPOINT`, `OTEL_SERVICE_NAME` | `nodeglow` | unset | OpenTelemetry tracing export (OTLP/HTTP) |
| `NODEGLOW_SETUP_TOKEN` | `nodeglow` | generated | Not in 2.0.0. Token the first-run setup wizard asks for. `install.sh` writes it to `.env` and prints it; otherwise it is generated at start, logged, and stored in `/data/setup-token` until setup is done (passed through by the shipped compose files) |
| `NODEGLOW_HEARTBEAT_URL` | `nodeglow` | unset | Not in 2.0.0. Dead-man check URL, requested once a minute (passed through by the shipped compose files). Unset raises a warning incident; `off` accepts running without a monitor |
| `NODEGLOW_INTEGRATION_CONCURRENCY` | `nodeglow` | `8` | Integrations collected in parallel |
| `NODEGLOW_INTEGRATION_TIMEOUT` | `nodeglow` | `60` | Seconds per integration collect |
| `NODEGLOW_SPEEDTEST_TIMEOUT` | `nodeglow` | `180` | Seconds per speedtest run |
| `NODEGLOW_METRICS_FLUSH_INTERVAL` | `nodeglow` | `30` | Seconds agent and bandwidth metrics are collected before they are written to ClickHouse in one go. Lower values show up in charts sooner and cost disk writes; `0` writes every report on its own. A killed backend loses at most this much |
| `NODEGLOW_PING_LOOKBACK_HOURS` | `nodeglow` | `24` | How far back the "latest check" lookup searches |
| `NODEGLOW_SYSLOG_LISTENER` | `nodeglow` | `auto` | The server's own syslog listener: `auto` (default tenant while there is one tenant), `on`, `off` (probe-only, SaaS) — [Probe syslog relay](#the-direct-listener) |
| `NODEGLOW_SSH_DEPLOY` | `nodeglow` | `auto` | Install agents over SSH from the server: `auto` (on, except in [multi-tenant mode](#agent-updates)), `on`, `off` — see the API reference, "Install over SSH" |
| `NODEGLOW_MULTI_TENANT` | `nodeglow` | unset | Not in 2.0.0. `on` puts the installation into [multi-tenant mode](#agent-updates) before its second tenant exists (installers hand out no server-held key, SSH deploy `auto` is off). There is no `off`: once a second tenant existed, the mode stays on |
| `NODEGLOW_SYSLOG_RATE_MAX` | `nodeglow` | `500` | Syslog messages one sender address may send per window; more is dropped and counted (`reason="rate_limit_ip"`) |
| `NODEGLOW_SYSLOG_RATE_WINDOW` | `nodeglow` | `10` | Length of the syslog rate-limit window in seconds |
| `NODEGLOW_SYSLOG_UDP_RCVBUF` | `nodeglow` | `4194304` | Receive buffer in bytes the syslog UDP socket asks for; the kernel caps it at `net.core.rmem_max`. `0` keeps the kernel default. Datagrams that overflow it are counted (`reason="socket_buffer"`) |
| `NODEGLOW_SYSLOG_GLOBAL_RATE_MAX` | `nodeglow` | `10000` | Syslog messages from all senders together per window (`reason="rate_limit_global"`) |
| `NODEGLOW_SYSLOG_CLOCK_SKEW_HOURS` | `nodeglow` | `24` | How far a sender's clock may lag and its messages still show up in time-window queries |
| `NODEGLOW_SYSLOG_TCP_IDLE_TIMEOUT` | `nodeglow` | `0` | Seconds a syslog TCP sender may stay silent before its connection is closed; `0` keeps it open. Persistent senders (rsyslog, syslog-ng) lose a message on every server-side close |
| `NODEGLOW_CLICKHOUSE_COMPRESSION` | `nodeglow` | `lz4` | ClickHouse client compression |
| `DNS_CACHE_TTL` | `nodeglow` | `60` | Seconds DNS lookups of check targets are cached; `0` disables |
| `LDAP_CA_CERTS_FILE` | `nodeglow` | unset | CA bundle for LDAPS when not set in the LDAP settings |
| `GEOIP_DB_PATH` | `nodeglow` | `/data/geoip/GeoLite2-City.mmdb` | Alternative GeoLite2 database file |
| `NODEGLOW_COSIGN_IDENTITY_REGEXP`, `NODEGLOW_COSIGN_OIDC_ISSUER` | `updater` | this repository's release workflow | Signing identity accepted in image mode — only for your own signed builds |

Retention is configured in the UI under Settings, not through the environment:
integration snapshots (7 days), incident events (30 days) and log templates
(90 days). Ping results and other ClickHouse time series expire by a fixed
TTL.

---

## Security notes

**The updater sidecar is host-root-equivalent.** It holds the Docker socket and
can rebuild the stack, so anyone who reaches it with the token can execute code
as root on the host. It is exposed only on the internal Docker network — never
publish its port, and treat `UPDATE_SIDECAR_TOKEN` like a root password.

**Run behind TLS.** The application sets HSTS, CSP and frame-denial headers, but
it does not terminate TLS itself; put a reverse proxy in front of it. The full
list is the [hardening checklist](#hardening-checklist).
