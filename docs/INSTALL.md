# Installing Nodeglow

This guide is for running a **released** version of Nodeglow: signed images
from the GitHub Container Registry, no build on your host. It covers online and
air-gapped installation, upgrades, backups and how to verify what you install.

Running from a git checkout instead (development, or the project's own
production) is described in the [README](../README.md#run-from-source) and
[OPERATIONS.md](OPERATIONS.md#updating). Day-2 operation — sizing, ports,
hardening, backups, the encryption key, diagnosis — is in
[OPERATIONS.md](OPERATIONS.md) and applies to both.

- [Images](#images)
- [Requirements](#requirements)
- [Install (online)](#install-online)
- [First steps](#first-steps)
- [Install (offline / air-gapped)](#install-offline--air-gapped)
- [Upgrading](#upgrading)
- [Backup and restore](#backup-and-restore)
- [Verifying signatures](#verifying-signatures)
- [Configuration (.env)](#configuration-env)
- [Moving a git-based install to releases](#moving-a-git-based-install-to-releases)
- [Uninstalling](#uninstalling)
- [For maintainers: cutting a release](#for-maintainers-cutting-a-release)

---

## Images

Every release publishes three multi-arch images for `linux/amd64` and
`linux/arm64` (one manifest list per tag; Docker pulls the matching platform):

| Image | Contents | License |
|---|---|---|
| `ghcr.io/jubacch/nodeglow-backend` | backend, every feature included | AGPL-3.0-only |
| `ghcr.io/jubacch/nodeglow-frontend` | web UI | AGPL-3.0-only |
| `ghcr.io/jubacch/nodeglow-updater` | update and backup sidecar | AGPL-3.0-only |

Tags: `X.Y.Z` for every release, plus `X.Y` and `latest` for stable releases
(not for pre-releases such as `1.3.0-rc.1`). Installations always pin an exact
`X.Y.Z`; `latest` exists for trying things out.

### Backend image

There is one backend image. Up to 2.0.0 there were two, `nodeglow-backend`
and `nodeglow-backend-community`, picked with `NODEGLOW_BACKEND_IMAGE` in
`.env`. Nothing needs to be done about it:

- The updater (Administration → System status → Software updates) and
  `install.sh` switch an installation of either image to `nodeglow-backend` on
  the next update and remove `NODEGLOW_BACKEND_IMAGE` from `.env`. The
  database and `/data` stay as they are; the previous `.env` is kept as
  `.env.bak-*`. A value naming an image of your own is left alone.
- The first update of a 2.0.0 installation is done by its 2.0.0 updater, which
  still uses the old name. So every 2.x release also publishes
  `nodeglow-backend-community` as an alias: the same manifest list (same
  digest, same signature identity), not a separate build. The alias will be
  dropped in 3.0.0; update to any 2.x release before that.
- If you pull from your own mirror (`NODEGLOW_REGISTRY`, `--registry`) and
  ran `nodeglow-backend-community`, mirror both `nodeglow-backend` and
  `nodeglow-backend-community` for every 2.x release until the installation
  has been switched (its `.env` no longer has `NODEGLOW_BACKEND_IMAGE`). The
  first update, done by the 2.0.0 updater, asks the mirror for the old name;
  every later one asks for the new name. If a name is missing, the update
  stops with a signature or "manifest unknown" error before the installation
  is changed, and the running version stays as it is.
- `--edition` of `install.sh` and `scripts/make-offline-bundle.sh` is accepted
  and ignored, with a warning.

The image contains every feature (HA, AI, multi-tenancy, SSO). No key is
needed; each of them stays off until it is configured. See [LICENSING.md](../LICENSING.md) for the license terms.

The release images never contain the proprietary Ookla speedtest CLI
(`BUNDLE_OOKLA` is a build option for your own builds only).

---

## Requirements

- Linux host (ICMP checks need `NET_RAW`), x86_64 or arm64 (aarch64)
- Docker Engine 20.10+ with the Compose v2 plugin (`docker compose`)
- 2 vCPU / 4 GB RAM / 20 GB SSD minimum — details in
  [OPERATIONS.md](OPERATIONS.md#system-requirements-and-sizing)
- `tar`, `gzip`, `sha256sum`, and `curl` or `wget` (online install)
- Optional but recommended: [cosign](https://docs.sigstore.dev/cosign/system_config/installation/)
  — with it, `install.sh` also verifies the release signatures
- Ports: 8000/tcp (UI), 514/udp and 1514/tcp (syslog), see
  [Ports and firewall](OPERATIONS.md#ports-and-firewall). Devices that cannot
  reach the server (remote sites, hosted installations) send syslog to a
  probe in their network instead — [Probe syslog relay](OPERATIONS.md#probe-syslog-relay);
  a hosted installation sets `NODEGLOW_SYSLOG_LISTENER=off` and needs no
  syslog ports at all

---

## Install (online)

```sh
curl -fsSLO https://github.com/jubacCH/Nodeglow/releases/latest/download/install.sh
sudo sh install.sh                  # latest stable release into /opt/nodeglow
```

Options: `--version 1.2.0` (a specific release), `--dir /srv/nodeglow`,
`--registry mirror.example.com/nodeglow` (a mirror),
`--require-signature` (fail unless cosign verifies everything), `--no-start`,
`--yes`. `sh install.sh --help` lists them all.

**A release candidate** (or any release newer than the latest stable one):
take `install.sh` from that release, not from `latest`, and name the version.
Without `--version` it installs the latest stable release:

```sh
curl -fsSLO https://github.com/jubacCH/Nodeglow/releases/download/v1.3.0-rc.1/install.sh
sudo sh install.sh --version 1.3.0-rc.1
```

The `install.sh` from `latest` also accepts a newer `--version`, but it
writes the `.env` of its own, older release: the one of 2.0.0, for example,
prints no setup token (the wizard still asks for it; see below where to find
it). To be offered the next release candidates in the UI, set
`NODEGLOW_UPDATE_CHANNEL=prerelease` in `.env` (see [Upgrading](#upgrading)).

What it does:

1. checks the prerequisites (Docker, Compose v2, daemon access, disk, RAM);
2. downloads `nodeglow-X.Y.Z-deploy.tar.gz` (compose file, ClickHouse config)
   and `SHA256SUMS` from the GitHub Release, verifies the checksum and — if
   cosign is installed — the signature of `SHA256SUMS`;
3. writes `/opt/nodeglow/docker-compose.yml` and `clickhouse/`, and generates
   `.env` (mode 600) with fresh random `POSTGRES_PASSWORD`,
   `POSTGRES_APP_PASSWORD`, `UPDATE_SIDECAR_TOKEN` and `SECRET_KEY`;
4. pulls the images (and verifies their cosign signatures if cosign is there);
5. starts the stack, waits for the backend to report healthy, and prints the
   URL.

**First login:** open `http://<host>:8000`. The setup wizard runs on the first
visit and creates the admin account — do it right away, until then anyone who
reaches port 8000 can claim the instance.

The wizard asks for the **setup token**, so that only the person installing can create the admin account: `install.sh` prints it (it is `NODEGLOW_SETUP_TOKEN` in `.env`). Started without the installer, the backend logs it at start (`docker compose logs nodeglow | grep 'Setup token'`).

> **Not in 2.0.0.** The setup token comes with the next release. 2.0.0 prints
> no token and its wizard asks for none: whoever reaches port 8000 first can
> create the admin account, so finish the wizard right after the install.

Then:

- **Back up `.env`** off the host. `SECRET_KEY` decrypts every stored
  credential and is in no database dump ([The encryption key](OPERATIONS.md#the-encryption-key)).
- Put a TLS reverse proxy in front and set `UI_BIND=127.0.0.1`
  ([Hardening checklist](OPERATIONS.md#hardening-checklist)).
- Arrange off-host copies of the database dumps ([Backups](OPERATIONS.md#backups)).

Prefer to see the files first? Download and unpack the deploy archive and run
the `install.sh` inside it; it uses the files next to it instead of
downloading them.

---

## First steps

After the wizard, Nodeglow monitors nothing and sends nothing. These steps
take you to the first monitored host and an alert that actually arrives.

### 1. Add a host

On the **Overview** of a new installation, choose **Add host** under
"1. Add a host" (or **Infrastructure → Hosts → Add host**). Enter a name and
the hostname or IP address, without `http://`, and pick the check:

| Check type | Use it for |
|---|---|
| Ping (ICMP) | Servers and network devices that answer ping (the default) |
| HTTP / HTTPS | Websites and web UIs; the port is optional (empty means 80 or 443; with both HTTP and HTTPS it applies to HTTPS for 443 and 8443, else to HTTP), the HTTP check options are below the form |
| TCP port | A service that does not answer ping, e.g. a database; the port is required |
| DNS | A DNS server |

Nodeglow starts checking right after you save, once a minute by default
(Settings → Monitoring). Within a minute or two the host shows as Up.

> **Not in 2.0.0.** In 2.0.0, "Add Host →" on the Overview opens the host
> list; choose **Add host** there once more to open the form.

The other two ways in, an integration or an agent, are on the same Overview
card. An agent creates its host itself ([Install an agent](../README.md#install-an-agent)).

### 2. Set up a notification channel and switch notifications on

Channels are under **Administration → Settings → Notifications**, not under
"Incidents & Alerting".

1. Fill in one channel (Telegram, Discord, e-mail, Teams, Slack, ntfy, a
   webhook, or an on-call service: PagerDuty, Opsgenie, Jira Service
   Management, which are not in 2.0.0). Most cards have short setup steps.
   Teams, Slack, ntfy and the on-call channels also have their own switch on
   the card: turn it on.
2. Turn on **Send notifications** at the top of the page, under "Delivery".
   It is **off on a new installation**. While it is off, no alert goes out
   on any channel.
3. Save.
4. Choose **Send test** on the channel and check that the message arrives.
   The result is also listed in the notification history at the bottom of
   the page.

**Send test does not check the switch.** It goes to the channel even while
"Send notifications" is off, so a successful test alone does not mean that
alerts are delivered. Nodeglow points this out: while a channel is set up and
the switch is off, the result of Send test says so, the Delivery section shows
a warning, and the Overview lists "Alerts are not sent" under "Needs a look"
for admins. Before any channel is set up, the Overview lists "Alerts go
nowhere" there instead, as soon as something is monitored.

### 3. What happens when a host goes down

With the default settings (Settings → Notifications → Delivery):

- A host counts as offline after 3 failed checks in a row ("Min.
  consecutive ping failures"), so about 2 to 3 minutes at the default check
  interval of 60 s.
- It then has to stay offline for about the **grace period** (5 minutes);
  brief outages within it do not alert. After that a `host_down` incident
  opens and notifies you.
- In practice the first alert arrives about **7 minutes** after the host
  stops answering. The correlation that opens incidents runs every 60 s.
- When the host answers again, the incident resolves within a minute or two
  and you get a "Resolved" notification.

To try it, add a host you can switch off (or a TCP check on a port you can
close), stop it, and wait for the alert. Shorten the grace period for the
test if you like (with 0 the alert comes after about 4 to 5 minutes), and
set it back afterwards.

> **Not in 2.0.0.** 2.0.0 opens no incident for a single host that is down;
> it sends a "Host offline: …" notification once the grace period has
> passed since the first failed check (so about 5 to 6 minutes with the
> defaults), and a "Host back online: …" one when it returns. See
> [Host down, and when you hear about it](OPERATIONS.md#host-down-and-when-you-hear-about-it).

Nodeglow also tells you about its own problems, such as a channel that keeps
failing ([Nodeglow tells you first](OPERATIONS.md#nodeglow-tells-you-first)).
For the case that Nodeglow itself stops, set up an external monitor
([Who tells you when Nodeglow itself is down](OPERATIONS.md#who-tells-you-when-nodeglow-itself-is-down);
not in 2.0.0). Until you do, or choose to run without one, a new
installation keeps a warning incident "Nobody is told when Nodeglow itself
stops" open; it opens a few minutes after the start, so it is often the
first alert your new channel receives.

---

## Install (offline / air-gapped)

Each release attaches `nodeglow-X.Y.Z-offline-amd64.tar.gz` (when it fits the
release asset limit): every image the release needs (`docker save` of the
Nodeglow images with the default backend, plus the pinned Postgres and
ClickHouse), the compose file, the ClickHouse config, `install.sh`, a
`SHA256SUMS` of its contents and `VERIFY.md`.

arm64 hosts: build the bundle on any machine with
Docker and internet access (it pulls the images for `--platform`, whatever the
machine's own architecture):

```sh
git clone https://github.com/jubacCH/Nodeglow.git && cd Nodeglow
git checkout v1.2.0
sh scripts/make-offline-bundle.sh --version 1.2.0 --platform linux/arm64
# → dist/nodeglow-1.2.0-offline-arm64.tar.gz (+ its SHA-256 printed)
```

With cosign installed the script verifies the image signatures before saving
them (`--require-signature` makes that mandatory).

**1. Verify before transfer** (on the connected machine), see
[Verifying signatures](#release-files-installsh-archives-bundle):

```sh
cosign verify-blob --bundle SHA256SUMS.sigstore.json \
  --certificate-identity-regexp '^https://github\.com/jubacCH/Nodeglow/\.github/workflows/release\.yml@refs/tags/v.*$' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com SHA256SUMS
sha256sum --ignore-missing -c SHA256SUMS
```

**2. Transfer** the bundle, and ideally `SHA256SUMS` and
`SHA256SUMS.sigstore.json` with it, to the target.

**3. Install:**

```sh
tar -xzf nodeglow-1.2.0-offline-amd64.tar.gz --strip-components=1 \
  nodeglow-1.2.0-offline-amd64/install.sh     # or use any copy of install.sh
sudo sh install.sh --offline nodeglow-1.2.0-offline-amd64.tar.gz
```

`install.sh --offline` checks every file in the bundle against its internal
`SHA256SUMS`, the bundle itself against the release's `SHA256SUMS` if that file
lies next to it (and the signature, if cosign is installed — note that keyless
verification of the signature needs to reach Sigstore, so on a fully isolated
host it is step 1 that counts), loads the images with `docker load` and starts
the stack. It sets `NODEGLOW_RELEASES_URL=off`: an air-gapped installation
does not look for updates.

**Private registry instead of a bundle:** mirror the images including their
signatures (`cosign copy ghcr.io/jubacch/nodeglow-backend:1.2.0
registry.example/nodeglow/nodeglow-backend:1.2.0`, same for the others) and
install with `--registry registry.example/nodeglow`. Signatures copied with
`cosign copy` still verify, because they are bound to the image digest, not
the registry. During 2.x, also mirror `nodeglow-backend-community` while any
installation that used it is not switched yet (see
[Backend image](#backend-image)).

---

## Upgrading

Releases follow semantic versioning. Database migrations are **forward-only**:
neither the updater nor `install.sh` installs an older version over a newer
one (`install.sh --force` overrides it — only together with restoring the
matching database dump).

### From the UI (online installs)

**Administration** (gear icon at the bottom of the side rail) **→ System status → Software updates** lists newer releases
(stable only, unless `NODEGLOW_UPDATE_CHANNEL=prerelease`). **Update now**
runs, observable step by step:

| Step | What happens | If it fails |
|---|---|---|
| `preflight` | Docker socket, disk space, database running, `/data` unchanged, `.env` pins a version | Nothing changed |
| `resolve` | Picks the newest release above the running one | Nothing changed |
| `verify` | `cosign verify` of the backend, frontend and updater image: signed by this repository's release workflow for a tag | Nothing changed — **fail closed** |
| `backup` | `pg_dump` into the `backups` volume | Nothing changed |
| `pull` | Pulls the new images; their digests must equal the verified ones | Old containers keep serving |
| `stage` | Copies the release's compose file and ClickHouse config out of the new (verified) updater image | Old containers keep serving |
| `install` | Puts them in place and sets `NODEGLOW_VERSION` in `.env`; previous files kept as `*.bak-<run>` | Files restored |
| `migrate` | Applies migrations with the new backend image | Files restored, old containers keep serving |
| `clickhouse` | If the release moves ClickHouse to a newer version: pulls the images, then starts every LTS release in between once on the data (24.8 → 25.3 → 25.8 → 26.3 → 26.8) and ClickHouse on the new version. Refuses a release whose ClickHouse is older than the data | Files restored; ClickHouse stays on the newest version started on the data (even if that one failed), and the restored compose file pins it |
| `restart` | Recreates backend and frontend | Shown as failed; the backup is listed |
| `handoff` | A short-lived helper recreates the updater itself on the new version | Reported; run `docker compose up -d --no-deps --force-recreate updater` |

An updater older than the `clickhouse` step (2.0.0) installs a compose file
with a newer ClickHouse but leaves the running one alone. The new updater
checks this once when it starts and, if ClickHouse runs an older version than
the compose file names, runs the `clickhouse` step as an update run of its own
(shown on the update page). If a scheduled backup or another run holds the
stack at that moment, it checks again every minute, for up to six hours. If it
cannot finish, the compose file is pinned to
the version the data is on, so `docker compose up -d` cannot start the new
version on it; the error says how to retry.

Until that run has finished, the compose file names the new ClickHouse while
the data is still on the old one. Do not run `docker compose up -d` (or `up`
for `nodeglow` or `frontend` without `--no-deps`) in that time: it would start
the new version straight on the data. If 2.0.0's update page says that the
updater was not recreated, run
`docker compose up -d --no-deps --force-recreate updater` in the installation
directory; the updater depends on no other service, so this starts only the
new updater, which then runs the catch-up.

Once a ClickHouse version has been started on the data, the updater and
`install.sh` never start an older one on it again: a server may change the
data before it answers. If a step or the new version fails, ClickHouse is
left running (or restarting) on the newest version started, the compose file
pins it, and the error says to check `docker compose logs clickhouse`, fix
the cause and try again. If the ClickHouse container was recreated in the
meantime (for example by a `docker compose up -d` running in parallel), the
compose file names the new version, nothing else is started and the error
says so. The updater waits up to 15 minutes for each server to answer. The servers started for the steps in
between have no network; they are only reached with `docker exec`.

`NODEGLOW_VERIFY_SIGNATURES=0` disables the signature check (for images you
re-built yourself); without it a missing or invalid signature always stops the
update.

### With install.sh (online or offline)

Run `install.sh` again — it detects the existing installation:

```sh
cd /opt/nodeglow
sudo sh install.sh --version 1.3.0                     # online
sudo sh install.sh --offline nodeglow-1.3.0-offline-amd64.tar.gz   # air-gapped
```

It dumps the database to `/opt/nodeglow/backups/pre-upgrade-<old>-<time>.dump.gz`
first, keeps `.env` (only `NODEGLOW_VERSION` changes), replaces the compose file
and ClickHouse config (old copies kept as `*.bak-<time>`), loads or pulls the
images and recreates the containers. The backend applies migrations on start
and refuses to start if they fail.

If the release runs a newer ClickHouse, `install.sh` moves the data one LTS
release at a time, as the `clickhouse` step of the updater does: ClickHouse
does not support a jump over several releases and cannot go back to an older
one. From 24.8 to 26.8 that is three short extra starts (25.3, 25.8, 26.3);
syslog messages arriving while ClickHouse is stopped are lost. Offline bundles
carry these images. A release whose ClickHouse is older than the data is
refused before anything changes. `install.sh` then starts ClickHouse alone and
waits until it answers on the new version before it starts the rest; if it
never answers, it stops there with a message and starts nothing else. With
`--no-start` the move happens too, and ClickHouse is left running on the new
version; nothing else is started.

While the data is moved, `.clickhouse-data-version` in the installation
directory records the newest version started on it, written before that
version starts. If the move is interrupted (lost SSH session, host restart)
or fails, run `install.sh` again: it removes step containers left behind,
starts the recorded version once more, since nothing confirms that it
finished, and goes on from there, never with an older one. The updater reads and writes the same file.
If `install.sh` itself is interrupted during the move (Ctrl-C, the SSH session
drops), it removes the step container and pins `docker-compose.yml` to the
newest version started before it exits, so a plain `docker compose up -d`
starts that version, not the new one.
The file is removed when ClickHouse runs on the new version.
If ClickHouse cannot be stopped for the move, both tools start it again on
the version it ran, or say that it may be stopped and how to start it.

Without a ClickHouse container (after `docker compose down`, which keeps the
data volume) nothing tells which version last opened the data. If the
release names another ClickHouse version than the compose file in place (or
than `.clickhouse-data-version`) and the data is still there, `install.sh`
and the updater refuse before anything changes and ask you to start
ClickHouse on the old version first:
`docker compose up -d --no-deps clickhouse`, then run the upgrade again. A
fresh, empty volume starts on the new version directly.

**There is no way back to an older ClickHouse.** After an upgrade that moved
ClickHouse (for example from 2.0.0's 24.8 to 26.8), the older version cannot
open the data any more: it exits on start and the stack stays down. Do not
restore an old `docker-compose.yml.bak-<time>` as it is, and do not run an
older `install.sh` (for example 2.0.0's) on the installation. To go back to
an older Nodeglow, keep the ClickHouse image the data is on, see
[Upgrade policy](OPERATIONS.md#upgrade-policy).

**If `install.sh` in the installation directory is still the one from
2.0.0** (updates through the UI do not replace it, so this also applies after
any number of UI updates since 2.0.0), do not run it for an upgrade to a
release with ClickHouse 26.8. That copy knows nothing of the move: it puts the
new compose file in place and runs `docker compose up -d`. Fetch the current
`install.sh` first and run it from outside the installation directory; it
finds the installation in `/opt/nodeglow` (or give `--dir`):

```sh
curl -fsSLo /tmp/install.sh https://github.com/jubacCH/Nodeglow/releases/latest/download/install.sh
sudo sh /tmp/install.sh
```

If 2.0.0's copy (or a plain `docker compose up -d`) has started ClickHouse
26.8 on data that no 26.3 or newer has opened, the compose file refuses it:
a check in front of the ClickHouse entrypoint looks for
`access/masking_policies.list` in the data directory, which 26.3 and newer
create and 24.8 to 25.8 do not. ClickHouse then does not open the data, the
stack stays down, and `docker compose logs clickhouse` shows, once a minute:

```
nodeglow: not starting. ClickHouse 26.8 cannot open this data directly: it was last opened by a version older than 26.3. ...
```

Nothing is lost. Run the current `install.sh` as above, or recreate the
updater (`docker compose up -d --no-deps --force-recreate updater`), whose
start-up check does the same: both see that ClickHouse 26.8 has not opened
the data, take it for 2.0.0's 24.8 and move it 25.3 → 25.8 → 26.3 → 26.8. If
you set ClickHouse to a 25.x version by hand without either tool, set the
image back to that version first, since the data cannot tell 24.8 and 25.x
apart. 2.0.0's copy also overwrites itself while it runs and ends with one
syntax error and exit status 2; the current `install.sh` replaces itself by
rename.

### Customising the compose file

`docker-compose.yml` in the installation directory belongs to the release and
is replaced on every upgrade. Put local changes (resource limits, extra
networks, labels) into `.env` where a variable exists, or into a
`docker-compose.override.yml`, which `docker compose` merges automatically for
manual commands and `install.sh`. The UI updater does **not** read the
override file: if you depend on one, upgrade with `install.sh`.

---

## Backup and restore

Everything in [OPERATIONS.md → Backups](OPERATIONS.md#backups) applies: the
updater dumps Postgres daily at 02:30 UTC and before every update into the
`backups` volume, keeping 5 of each kind. In addition `install.sh` writes its
pre-upgrade dumps into `<install dir>/backups/`.

A complete backup of a release installation is:

| What | Where |
|---|---|
| Database dumps | `backups` volume (`docker volume ls \| grep backups`) and `<install dir>/backups/` |
| `.env` — contains `SECRET_KEY` | `<install dir>/.env` |
| `data/` (GeoIP files, file-based key if `SECRET_KEY` was ever unset) | `<install dir>/data/` |

ClickHouse (time series) is not backed up; losing it loses history, not
configuration.

**Restore onto a fresh host.** Postgres takes its password from `.env` when
its volume is first created, so put the saved `.env` in place *before* the
first start:

```sh
sudo sh install.sh --version 1.2.0 --no-start     # the version the dump came from, or newer
cd /opt/nodeglow
cp /safe/place/.env .env                          # your saved .env (SECRET_KEY!)
cp -a /safe/place/data/. data/                    # if you saved data/
docker compose up -d --wait db
```

Then restore the dump. Paste the block as a whole: each step runs only if the
one before it succeeded, and `restore-ok` comes last.

<!-- restore-block: tested by backend/tests/restore_fresh_host.sh -->
```sh
gunzip -t backup.dump.gz \
  && docker compose exec -T db dropdb -U nodeglow --if-exists nodeglow_restore \
  && docker compose exec -T db createdb -U nodeglow nodeglow_restore \
  && gunzip -c backup.dump.gz | docker compose exec -T db \
       pg_restore -U nodeglow -d nodeglow_restore --no-privileges --exit-on-error \
  && docker compose exec -T db psql -U nodeglow -d postgres -1 -v ON_ERROR_STOP=1 \
       -c 'ALTER DATABASE nodeglow RENAME TO nodeglow_before_restore' \
       -c 'ALTER DATABASE nodeglow_restore RENAME TO nodeglow' \
  && echo restore-ok
```

Only after `restore-ok`, drop the empty database that the `db` container
created on its first start, and start everything:

```sh
docker compose exec -T db dropdb -U nodeglow nodeglow_before_restore
docker compose up -d
```

Without `restore-ok` nothing was swapped: fix the cause (a wrong path, a
damaged file, a full disk) and run the restore block again. A `pg_restore`
that stopped part-way leaves a half-filled `nodeglow_restore` behind, which the
block drops on its next run. If you do not run it again, or the disk is full,
remove it yourself:

<!-- restore-cleanup: tested by backend/tests/restore_fresh_host.sh -->
```sh
docker compose exec -T db dropdb -U nodeglow --if-exists nodeglow_restore
```

If you are restoring into an installation that already ran, follow
[OPERATIONS.md → Restoring](OPERATIONS.md#restoring). It runs the same block,
but stops everything that uses the database first (`nodeglow`, `frontend` and
`updater`, which runs the scheduled backups), and keeps
`nodeglow_before_restore`, which then holds the data from before the restore,
until the restored installation looks right. Until the swap the current
database is not touched, so a wrong path or a truncated dump leaves the data as
it was. Do not restore over the existing tables (`pg_restore --clean`) instead:
that only drops what is in the dump, so tables and foreign keys that a newer
version added stay and the restore fails half-way, leaving current and restored
rows mixed. Into the empty database a dump from an older version is fine: the
backend applies outstanding migrations on start.

`--no-privileges` leaves out the dump's grants to the app user
`nodeglow_app`: on a fresh host that user does not exist until the backend
first starts, and the backend grants it everything it needs on every start.
A successful restore:

- The restore block prints nothing but the two lines `ALTER DATABASE` of the
  swap and `restore-ok` (the first `dropdb` may say that `nodeglow_restore`
  does not exist, which is fine).
- After `docker compose up -d`, `docker compose logs nodeglow` shows
  `row-level security enabled and forced on N tenant tables; app role
  nodeglow_app` (or `prepared, switched off` with `NODEGLOW_RLS=off`) and
  `Encryption key fingerprint: …`, which must match the fingerprint you
  escrowed. A different fingerprint means a different `SECRET_KEY`: stop and
  put the right `.env` in place.

Restored without `--no-privileges` and `--exit-on-error`, `pg_restore`
reports one error per grant, `role "nodeglow_app" does not exist`, and exits
with 1. Those errors are harmless — the data is restored and the next start
adds the grants — but any other error is not. Do not use `SKIP_MIGRATIONS=1`
for the first start after a restore; that start is what re-applies the grants.

---

## Verifying signatures

Everything a release publishes is signed **keylessly** with
[Sigstore cosign](https://docs.sigstore.dev/) by the release workflow. There
is no long-lived key to trust or to leak: the signing certificate names the
workflow and the tag that produced the artifact, and is logged in the public
Rekor transparency log. The identity to check is

```
issuer:   https://token.actions.githubusercontent.com
identity: https://github.com/jubacCH/Nodeglow/.github/workflows/release.yml@refs/tags/vX.Y.Z
```

### Images

```sh
cosign verify ghcr.io/jubacch/nodeglow-backend:1.2.0 \
  --certificate-identity-regexp '^https://github\.com/jubacCH/Nodeglow/\.github/workflows/release\.yml@refs/tags/v.*$' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

To pin the exact tag, use `--certificate-identity
https://github.com/jubacCH/Nodeglow/.github/workflows/release.yml@refs/tags/v1.2.0`.

The images also carry a GitHub build-provenance attestation:

```sh
gh attestation verify oci://ghcr.io/jubacch/nodeglow-backend:1.2.0 --repo jubacCH/Nodeglow
```

### SBOM and provenance

Every image has an SPDX SBOM and SLSA provenance (BuildKit, `mode=max`)
attached:

```sh
docker buildx imagetools inspect ghcr.io/jubacch/nodeglow-backend:1.2.0 --format '{{ json .SBOM }}'
docker buildx imagetools inspect ghcr.io/jubacch/nodeglow-backend:1.2.0 --format '{{ json .Provenance }}'
```

### Release files (install.sh, archives, bundle)

All release assets are listed in `SHA256SUMS`, which is signed; signature and
certificate are in the Sigstore bundle `SHA256SUMS.sigstore.json` (cosign 3,
or cosign 2.4+ with `--new-bundle-format`):

```sh
cosign verify-blob --bundle SHA256SUMS.sigstore.json \
  --certificate-identity-regexp '^https://github\.com/jubacCH/Nodeglow/\.github/workflows/release\.yml@refs/tags/v.*$' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com SHA256SUMS
sha256sum --ignore-missing -c SHA256SUMS
```

**Verify `install.sh` this way before running it as root**, if your policy
requires it — `curl | sh` is convenient, not auditable.

### Agent binaries (release key)

Agent binaries carry a second, independent signature: CI signs each one with
the agent **release key** (Ed25519), whose public half is compiled into the
agent and whose private half no Nodeglow server holds. The agent checks it on
every self-update (see [Agent updates](OPERATIONS.md#agent-updates)). Each
release attaches `nodeglow-agent-linux-x86_64.sig` and
`nodeglow-agent-windows-x86_64.exe.sig` (one line of JSON: `key_id`, `sha256`,
`signature` over `nodeglow-agent-binary:v1:<linux|windows>:<sha256>`), listed in
the signed `SHA256SUMS`. With the release public key (`agent/src/release_keys.rs`
at the tag) saved as SPKI PEM, a binary can be checked before installing it:

```sh
cp nodeglow-agent-linux-x86_64 nodeglow-agent-linux
cp nodeglow-agent-linux-x86_64.sig nodeglow-agent-linux.sig
sh tools/agent-release-key/sign.sh verify release-pub.pem nodeglow-agent-linux
```

---

## Configuration (.env)

`install.sh` writes `<install dir>/.env` (mode 600) with:

- `NODEGLOW_VERSION` (the installed release; updates change it),
  `NODEGLOW_REGISTRY`, `HOST_PROJECT_DIR`;
- fresh random `POSTGRES_PASSWORD`, `UPDATE_SIDECAR_TOKEN` and `SECRET_KEY` —
  **back up `.env`**;
- two database users: `POSTGRES_USER` owns the schema and runs the
  migrations, the app connects as `POSTGRES_APP_USER=nodeglow_app` (fresh
  random `POSTGRES_APP_PASSWORD`), and `NODEGLOW_RLS=on` switches on
  PostgreSQL row-level security
  ([OPERATIONS.md → Row-level security](OPERATIONS.md#row-level-security)).
  The first start creates the role. An upgrade with `install.sh` keeps the
  existing `.env`, so an older install stays on one user until you switch it;
- `NODEGLOW_UPDATE_CHANNEL=stable`, `NODEGLOW_RELEASES_URL` (`off` for offline
  installs) and `NODEGLOW_VERIFY_SIGNATURES=1`;
- commented examples for `UI_BIND`, `SYSLOG_BIND`, `BACKUP_SCHEDULE` and
  `BACKUP_RETENTION`.

What each variable does, its default, and the advanced ones that need a
`docker-compose.override.yml`: **[OPERATIONS.md → Configuration
reference](OPERATIONS.md#configuration-reference)**. After editing `.env`, run
`docker compose up -d` in the installation directory.

---

## Moving a git-based install to releases

A checkout-based installation (built with `docker-compose.yml`, updater in git
mode) keeps working and keeps updating from `main`. To switch it to releases:

1. Take a dump and save `.env` and `data/`
   ([Backups](OPERATIONS.md#backups)); note the encryption key fingerprint.
2. `sudo sh install.sh --version X.Y.Z --dir /opt/nodeglow --no-start` into a
   **new** directory, choosing the release that matches (or is newer than) the
   commit you run.
3. Copy `POSTGRES_*`, `UPDATE_SIDECAR_TOKEN`, `SECRET_KEY` and any settings
   from the old `.env` into the new one (keep the new `NODEGLOW_*` lines), and
   copy the old `data/` directory over.
4. Stop the old stack (`docker compose down` in the old directory — volumes
   stay), start the new one's database, restore the dump, then
   `docker compose up -d`. The volumes of the new installation have a new
   compose project name, which is why the restore is needed.

---

## Uninstalling

```sh
cd /opt/nodeglow
docker compose down          # keeps the volumes (database, ClickHouse, backups)
docker compose down -v       # ALSO deletes all data — irreversible
```

Then remove the directory.

---

## For maintainers: cutting a release

1. Make sure `main` is green and the `[Unreleased]` section of
   [CHANGELOG.md](../CHANGELOG.md) describes the release.
2. Run the helper — it bumps `VERSION`, turns `[Unreleased]` into
   `[X.Y.Z] - <date>`, updates the compare links, commits `release: vX.Y.Z`
   and creates the annotated tag. It does **not** push.

   ```sh
   scripts/release.sh 1.2.0        # or 1.3.0-rc.1 for a pre-release
   git show --stat HEAD
   git push origin main && git push origin v1.2.0
   ```

3. The tag starts [`.github/workflows/release.yml`](../.github/workflows/release.yml):
   `prepare` (VERSION must match the tag; notes from the changelog) → `test`
   (the whole CI workflow on the tag) → `build` (per image and platform on a
   native runner, amd64 on `ubuntu-24.04` and arm64 on `ubuntu-24.04-arm`:
   Trivy gate on CRITICAL fixable findings, push by digest with SBOM +
   provenance) → `images` (per image: manifest list with the version tags,
   cosign signature, build attestation) → `bundle` (amd64 offline bundle,
   verified signatures) → `release` (GitHub Release with all assets and signed
   `SHA256SUMS`). Pre-releases get no `X.Y`/`latest` tags and are marked as
   pre-release.
4. **First release only:** GHCR creates the four packages as *private*. Set
   each to *Public* (Package settings → Change visibility) so installations can
   pull without credentials; the link to the repository is set from the image
   labels.

A failed run can be re-run from the Actions tab; re-running replaces the
assets of an existing GitHub Release. To build a release by hand
(workflow_dispatch), start the workflow **on the tag** ("Use workflow from →
Tags"). Findings the Trivy gate should accept go into `.trivyignore`, each with
a comment saying why.

To test the image pipeline without releasing, run the workflow on a branch with
**dry_run** checked (Actions → Release → Run workflow). It runs CI, builds both
platforms of every image and pushes the manifest lists as `dryrun-<run id>`
only — no version tags, no bundle, no GitHub Release. Delete those tags from
the GHCR packages afterwards.

The agent binaries attached to a release are the ones `agent-build.yml`
committed to `backend/static/` — the same files the backend image serves to
agents for auto-update.
