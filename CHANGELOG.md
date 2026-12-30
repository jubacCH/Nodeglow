# Changelog

All notable changes to Nodeglow are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html) for its releases.

Each release's section becomes its GitHub Release notes. Cut a release with
`scripts/release.sh X.Y.Z` (see [docs/INSTALL.md](docs/INSTALL.md#for-maintainers-cutting-a-release)).

## [Unreleased]

### Added
- A nearly full agent volume is no longer silent. Before, only the 14-day
  trend forecast looked at agent disks, so a volume already at 95 % that did
  not grow showed up nowhere. Now every volume an agent reports is judged
  against two limits in Settings → Monitoring → Agent disks: above the warning
  limit (default 85 %) for three reports in a row it shows under "Needs a look"
  on the overview, above the critical limit (default 95 %) a critical incident
  opens and is notified, resolved once the volume stays below the limit again
  ([Agent disks](docs/OPERATIONS.md#agent-disks)).
- A host can be deleted from its own page: "Delete" in the header asks
  once, naming the host, and warns when an integration may add it again on
  its next sync or when an agent keeps running on it. The bulk delete on the
  hosts list now names up to five selected hosts in its confirm dialog.
- The Logs list shows the program (app name) of every message in its own
  column, and the search finds it: searching "sshd" lists sshd's messages,
  whose text rarely names the program. A new App filter, or a click on the
  app in a row, shows only that program's messages, also in the live tail.
  The `/api/v1/syslog` endpoint takes `app=` for an exact program name, and
  `/api/v1/syslog/sources` lists the programs of the time range.

### Fixed
- Pi-hole 6 with two-factor authentication on: the web interface password
  ended with "HTTP 400 from …/admin/api.php" and a generic login hint, as if
  it were a Pi-hole 5. It now says that two-factor authentication needs an
  app password and where Pi-hole creates one. Tested against Pi-hole 6
  (FTL 6.9.1) over HTTPS with its self-signed certificate.
- Updating from 2.0.0 no longer closes an open network or upstream incident
  and opens a new one for the same hosts a minute later. 2.1 keys these
  incidents by subnet or failed parent instead of by their hosts, and the
  first check after the update did not find the old incident under the new
  key, so it sent "resolved" for an outage that had not ended. Such an
  incident is now carried over to the new key and stays open.
- Proxmox VE nodes imported as hosts are pinged at an address, not only by
  their name. A node name that does not resolve from Nodeglow (common for a
  homelab node) made the node read as "Host down" minutes after the first
  collection, while the integration was collecting from it. A standalone
  node now gets the address of the integration's URL (when that is an IP
  address), cluster nodes the address each reports in `/cluster/status`.
  Nodes imported earlier get their address on the next collection. The
  address a node reports in `/cluster/status` only fills a blank and no longer
  overwrites one, so a node that reports an address Nodeglow cannot reach
  can be corrected by hand. A standalone node's address follows the
  integration's URL when that changes.
- Changing a host's "Hostname or IP" changes the address its checks use.
  An address stored earlier by an integration's host import or the DNS pass
  kept being pinged, so the edit had no effect. An IP entered there is now
  the address, and a name is resolved anew. An edit through
  `PATCH /api/v1/hosts/{id}` records the address change in the host
  timeline. Hosts whose address comes from a Proxmox guest's config
  or from the UniFi controller get that address back from the integration
  on its next collection.
- A refused login or permission of Home Assistant, phpIPAM or NUT no longer
  ends with "No connection. Check the address …" on the integrations page
  and in its incident. Only a refused connection gets that hint now.
- The alert rules list says what a rule watches: "Ping · printer-2og",
  "Prometheus · exporter01 node", "Syslog · all", instead of "ping #4".
  In the rule dialog the notify channels carry the names from Settings →
  Notifications, channels that are not set up say so, and a warning shows
  when the rule would alert nobody (only channels that are not set up, none
  set up at all, or notifications switched off).
- An alert rule's incident names the rule and leads to what it matched. It
  showed "Alert rule 2" instead of the rule's name, no host, and no way to
  the log lines. The Rule field and the subtitle now show the rule's name,
  linked to its editor on the Alert rules page. A syslog rule's incident
  lists the hosts whose messages matched, so it also shows on their host
  pages, and "Show matching messages" opens the Logs page with the rule's
  search and a time range from shortly before the incident opened. The Logs
  page takes `search`, `hostname`, `app`, `severity` and `minutes` from its
  URL, and the Alert rules page opens a rule's editor from `?edit=<id>`.
- Integration incident titles no longer name the same thing twice. A proxy
  host nginx rejected read "npm: Proxy host offline in NPM: a.example – proxy
  host: a.example"; now the suffix is left out when the title already names
  it. This applies to every integration, and open incidents stay the same.
  A name made of plain words only keeps its suffix, because it cannot be told
  apart from the title's own wording: the Veeam job "Backup" reads "Backup job
  failed – Backup" and the domain entry "domain" reads "Invalid domain entry –
  invalid domain: domain", instead of dropping which job or entry is meant.
- The alert rule dialog shows real data. "Current value" under Field was
  fixed sample data for Ping and Syslog rules ("true" for a host that is
  down); it is now the selected host's latest ping result, or the totals over
  all hosts when no host is chosen, and Syslog rules show no value, since
  they count matching messages. The result of "Test against current data"
  is scrolled into view and focused instead of appearing below the fold.
  Ping rules for all hosts now offer the fields they are checked against
  (`total_hosts`, `online`, `offline`, `offline_pct`).
- An integration can no longer be saved with a required field left empty.
  The add dialog marked fields such as "Host URL" as required, but nothing
  checked them: an instance without an address was created and then failed
  every collection with a bare "UnsupportedProtocol while requesting". Create
  and edit now refuse it, name the missing fields and mark them in the form.
- Log messages are readable on a phone. The Logs page and the Syslog tab of
  a host showed the desktop table, where the message started at the right
  edge with one word visible and opened details ran off the screen. Below
  760 px every message is now a card: time, severity, host and app on the
  first line, the message wrapped over up to three lines below, all of it
  with its details when tapped. The Logs filters other than the search fold
  behind one "Filters" button that counts the active ones, and the host's
  Syslog tab shows the time alone for today and a short date otherwise
  instead of the full date.
- RFC 5424 syslog messages without structured data no longer start with
  "- ". Most senders (rsyslog, systemd, switches, firewalls) put the "-"
  placeholder there; it stayed in the message, so the Logs page showed it and
  Log patterns counted the same event twice. Messages with several
  structured data elements lose all of them, not only the first. Messages
  stored before the update keep their text, so their patterns change once.
- The title of a syslog error spike incident keeps up with the spike: it
  used to keep the count of its first minute ("17 errors in 5min") while the
  summary and the timeline already said 31. Title and summary now show the
  same, current count.
- When some hosts of a multi-host incident come back, the timeline says so:
  "Hosts recovered" with "Recovered: pve-03, backup-01 · 3 hosts offline …"
  instead of another "Host down" entry that only listed the hosts still
  down. A growing outage names the hosts that joined ("Also down: …"), and a
  host that left the group while still offline (now explained by its
  upstream device, in maintenance, disabled or deleted) is listed as "No
  longer counted", not as recovered. Applies to network issue, multiple
  hosts down and upstream failure incidents.
- Incidents acknowledged, resolved or labeled in the browser name the user
  ("Acknowledged by admin") instead of an internal key name
  ("session:admin"), on the incident page, in the list, in the timeline, in
  the resolve notification and in the API's `acknowledged_by` and
  `feedback_by`. An API key is named as "API key <name>". The upgrade
  corrects incidents acknowledged before.
- Long incident titles are readable again. In the incident list a title
  takes up to two lines instead of one cut line ("Network issue: 5 hosts down
  in 172.2…" lost the subnet), the Incident column gets more of the width, and
  hovering a title shows it in full. Page titles (incident, host and other
  detail pages) wrap instead of being cut, also on a phone.
- The error analysis on an incident page no longer lists syslog errors of
  hosts the incident is not about. An incident with hosts shows only the
  errors those hosts sent (matched by host, source address or hostname);
  log incidents without hosts ("Syslog error spike" and similar) show every
  error of the period and say that it comes from all hosts; other
  incidents without hosts, such as the self check, show no error analysis.
  A message without a hostname is named by its source address there
  instead of leaving the host empty.
- "Discovered ports" on a host page no longer says "No open ports found"
  before any scan ran. Until the first scan it says "Not scanned yet" with
  the time of the next automatic scan; afterwards the card header shows when
  the host was last scanned. Hosts with earlier scan results take the time
  of their newest result on upgrade; the others show "Not scanned yet" until
  their next scan.
- Proxmox VE clusters: a node that was offline, or sent no status, when
  Nodeglow first imported it was added as a disabled host, and a disabled host
  silences its alerts: "Node offline" never opened for that node, even when it
  later went down for real. Node hosts are now always imported enabled. A
  node that is a cluster member but sends no status (its `pvestatd` is not
  running) is no longer reported as offline: it gets the warning "Node sends
  no status" and shows "No status" on the detail page. Node hosts that an
  earlier version imported disabled stay disabled after the update, because
  Nodeglow cannot tell them from hosts an operator disabled: check Hosts for
  disabled Proxmox nodes and enable them to get their alerts back.
- An HTTP(S) host added with a URL (`https://…`) can be edited and saved
  again: the edit form refused the URL it was created with, and its hint
  asked for the address "without protocol". When all of a host's checks are
  HTTP(S), the form now takes a hostname, IP or URL; a host that also runs a
  ping, TCP or DNS check keeps the bare host, which those checks need. A URL
  with an upper-case scheme (`HTTPS://…`) is requested as a URL, instead of
  getting a second scheme in front. An empty latency threshold shows the global
  value it falls back to ("Global: 300 ms") or "No threshold", instead of a
  grey 200 that was never in effect; the host's Details card names it too.
- The latency chart on a host page no longer draws its time labels on top
  of each other on a phone: ticks are at least a minute apart, fewer of them
  are used on a narrow screen, and a label without room is left out.
- TrueNAS collects again from current TrueNAS versions. The integration used
  the REST API, which TrueNAS deprecated in 25.04 and removed since, so it
  could not collect at all from a current system. It now uses the WebSocket
  API of TrueNAS 25.04 and later and falls back to REST on older systems.
  Enter the user the API key belongs to under "API key user" (needed from
  TrueNAS 28 on). The key is only sent over HTTPS, since TrueNAS revokes keys
  sent over plain HTTP. A wrong, expired or revoked key, a missing role and
  an unreachable system are named; disk temperatures are now read, and an
  alert list TrueNAS does not hand out is a warning instead of silence.
- An expanded incident on the overview no longer shows an empty latency
  chart when its hosts are down: without any latency in the window it says
  in one line since when the hosts do not answer, and below a chart with
  earlier samples it names the minute the answers stopped. The "Rule-based"
  and "Confirmed" tags appear once, in the row header only while it is
  closed.
- Proxmox VE: standalone nodes were all given the same cluster name and
  grouped as one cluster, so a second, unrelated node became a passive
  member ("Standby") of the first and its data and alerts were dropped. Only
  nodes of a real cluster are grouped now, and the default group of
  standalone nodes is cleared on the next collection.
- Proxmox VE: a wrong token or secret and a token that lacks a privilege
  are named (the privilege and path Proxmox reports, and that the PVEAuditor
  role on / is enough) instead of the raw HTTP error, and a stopped node
  names its address instead of "unknown error".
- Proxmox VE: on two standalone nodes, guests with the same VMID or the
  same name were imported as one host, which was renamed to the other
  node's guest and moved to its address on every collection. Each
  standalone node, and each cluster, now keeps its own hosts, also when
  its address is edited or it joins or leaves a cluster; a host imported
  before is matched by name and taken over by one node only.
- Proxmox VE: a guest whose newest backup run failed showed "No backup" on
  the detail page, or the age of an older backup; it now shows "Failed" with
  the time and the reason from the task log. Tested against Proxmox VE 9.3.1.
- "Needs a look" on the overview words hosts with issues plainly: "7 hosts
  with issues" while no incident is open, "7 hosts with issues, not in an
  incident" otherwise, instead of "outside every incident". The card no
  longer counts its items "besides the open incidents" when there are none.
- "Hosts by checker" and "Hosts by site" on the overview cut the label
  after a few letters ("Checked by this Nodeglow instance" read "Checked b"
  on a phone). The label column now takes the width the longest label needs
  and a long description wraps onto a second line.

## [2.1.0-rc.1] - 2026-12-29

Nodeglow is now fully open source: everything, including high availability,
the AI features, multi-tenancy and single sign-on, is licensed under the
AGPL-3.0-only, with no edition, no license key and nothing locked. For an
installation of 2.0.0 the update needs no manual step, apart from the cases
named below:

- There is one backend image, `nodeglow-backend`. Installations of either
  2.0.0 image switch to it on their next update; `nodeglow-backend-community`
  is kept as a signed alias of the same image through 2.x and dropped in
  3.0.0. Only installations that pull from their own mirror need both names
  there until they are switched.
- A stored license key, `NODEGLOW_LICENSE` and `NODEGLOW_DISABLE_EE` are
  ignored. The former enterprise features stay off until they are
  configured.
- If `REDIS_URL` reaches the backend, scheduler leader election now always
  runs; see "No license keys any more" under Changed.
- Release installations move ClickHouse from 24.8 to 26.8 by themselves
  during the update (from the UI or with the current `install.sh`); there is
  no way back to 24.8 afterwards. Installations run from a git checkout step
  through the versions by hand, and operators who manage ClickHouse access
  themselves grant the new rollup tables; see Changed and Added.
- An update from 2.0.0 runs 2.0.0's updater, which leaves ClickHouse on
  24.8; the new updater moves it up in a run of its own once it has started.
  Until that run has finished, do not run `docker compose up -d`, or
  ClickHouse refuses to start. If 2.0.0's update page says the updater was
  not recreated, run
  `docker compose up -d --no-deps --force-recreate updater`. See "Release
  installations run ClickHouse 26.8 LTS as well" under Changed.
- Contributions need a DCO sign-off (`git commit -s`) instead of the CLA.

### Added
- "Alerts go nowhere" under "Needs a look" on the overview (admins) as soon
  as something is monitored while no notification channel is set up.
- Syslog messages refused by the host allowlist (which setup turns on) are
  no longer dropped silently: they are counted
  (`nodeglow_syslog_messages_dropped_total{reason="unknown_source"}`), logged
  with the source at a limited rate, mentioned on System status, and the
  logs page lists the latest refused sources with a link that adds one as a
  host.
- Syslog UDP datagrams the kernel drops because the socket buffer is full are
  counted (`reason="socket_buffer"`), logged and shown on System status. The
  listener asks for a 4 MB receive buffer (`NODEGLOW_SYSLOG_UDP_RCVBUF`,
  capped by `net.core.rmem_max`) and logs what it got.
- An agent whose clock is wrong is no longer silent. Every log batch checks
  the agent's clock against the receive time. A clock counts as off when even
  the oldest line of a batch is more than 5 minutes ahead (so one forwarded
  event from a machine whose clock is ahead does not count), or the newest is
  more than 30 minutes behind the agent's previous heartbeat. It takes two
  such batches in a row, or one while that offset is already known, so a long
  report interval or forwarded events are not mistaken for a wrong clock. For
  6 hours after a batch in time nothing counts as off, so a Windows Event
  Forwarding collector is not flagged between its own lines. The agent list,
  the agent page and the host's agent card then show "Clock is 3 h behind the
  server", and the batch's log lines are stored at the time they arrived
  instead of hours in the past, where recent log views and log alert rules
  did not see them.
- Speedtest: when no latency was measured, the detail view says why instead
  of showing a bare dash. With `speedtest-cli`, the tool in the release
  images, it also shows the chosen server's ID and distance and how to pin a
  server close to you for more meaningful readings
  ([Speedtest](docs/OPERATIONS.md#speedtest)).
- phpIPAM: an **Import now** button on the detail page imports that
  integration's active addresses into Hosts and shows how many were added,
  merged and skipped, and any errors. The new field **Import into Hosts every
  N hours** in the integration's settings imports automatically after a
  collection; it is stored with the integration, so it survives a restart, and
  the time and result of the last import stay on the detail page. Tested
  against phpIPAM 1.9.5.
- A failing agent self-update is no longer silent. The agent reports the
  last update error, since when updates fail and how many checks failed with
  its heartbeat; the agent list, the agent page and the host's agent card show
  it, and after a day of failures a warning incident opens, resolved once an
  update check succeeds again. When many agents fail at once, the channels
  get one message for all of them. Agents need this version to report it.
- Kubernetes: a **CA certificate** field for the cluster's own CA (the
  `ca.crt` of the service account's token secret), so the API server can be
  verified without turning Verify SSL off. Tested against the k3s v1.37.4 API
  server with nodes and pods simulated by kwok: nodes, problem pods
  (CrashLoopBackOff, ImagePullBackOff, pending), stalled deployments, pending
  volume claims, pagination over 240 pods, the namespace filter, missing RBAC
  permissions, a node that stops reporting, and recovery.
- phpIPAM: the detail view lists every subnet with its description, section,
  used addresses, usage and phpIPAM's own threshold, and the address list
  shows each address's subnet. A subnet used up to its phpIPAM threshold opens
  a warning incident, which resolves when it falls below again; subnets
  without a threshold raise none. Tested against phpIPAM 1.9.5.
- phpIPAM: an installation without addresses collects instead of failing,
  and an address that does not point at the phpIPAM API fails with a worded
  error instead of passing with zero addresses.
- Home Assistant: the detail view lists unavailable entities (their device or
  integration does not answer) and pending updates (Home Assistant, add-ons,
  device firmware) with installed and latest version, and shows whether Home
  Assistant runs normally, in safe mode or in recovery mode. Recovery mode (the
  configuration could not be loaded, automations are not running) opens a
  critical incident, safe mode a warning. Unavailable entities and updates
  raise no incident. Tested against Home Assistant 2026.12.3.
- A warning when notification channels are set up but **Send notifications**
  is off, so alerts go nowhere: on the Overview under "Needs a look" (admins),
  in the Delivery section of Settings → Notifications, and in the result of
  **Send test**, which ignores the switch. The switch keeps its default (#146).
- Metric rollups. Ping, agent and bandwidth metrics are kept at 5-minute
  (90 days), hourly (400 days) and daily (5 years) resolution in nine new
  ClickHouse tables, filled by materialized views and a one-time backfill of
  the existing raw data. The job `rollup_maintenance` (every 10 minutes)
  creates them once the tenant rebuild of a raw table is done and reports a
  failed or broken setup as a self-check incident; `/api/system/status` shows
  the state per source. Retention plans do not cap the rollups. New routes
  `GET /api/v1/hosts/{id}/series` and `GET /api/v1/agents/{id}/series`
  (up to 5 years) pick raw or rollup resolution by range and fall back to raw
  data until the rollups are ready. The traffic total accepts ranges up to
  5 years; filtered bandwidth history beyond 7 days returns 422. Operators
  who manage ClickHouse access themselves must grant the new tables, see
  [docs/OPERATIONS.md](docs/OPERATIONS.md).
- Install an agent through a probe. "Add agent" and "Reinstall agent" offer
  "Through a probe" when a probe allows it: pick the probe, a host in its
  network or containers of a Proxmox node (`105, 107, 110-112`), and one of
  the probe's credentials. The SSH logins stay on the probe, in a root-only
  `/opt/nodeglow/deploy.json` that also switches the feature on and lists,
  per login, the hosts it may be used for; Nodeglow knows their names only,
  so this works on a hosted installation too. The
  probe asks for the host key first (you confirm its fingerprint), installs
  the release-signed agent binary it verified itself with a fixed procedure,
  binds it to its own server, and waits for it to enrol; progress shows per
  target. Linux x86_64 targets; logins with ed25519 or ecdsa keys or a
  password; non-root users need passwordless sudo. Needs the updated agent
  on the probe. New table `agent_commands` (migration 057), routes under
  `/api/probes/{id}/…`, agents report `deploy`. See docs/OPERATIONS.md,
  "Deploying agents from a probe".
- Install an agent over SSH. "Add agent" and "Reinstall agent" offer
  "Install over SSH": enter the host and a login (or pick an SSH credential
  from the store) and Nodeglow logs in and runs the Linux installer as root
  (directly, with `sudo -n`, or with a sudo password that only sudo sees).
  The installer goes over stdin with its own install token, so no secret
  ends up in a command line, and credentials entered once are not stored.
  The first connection to a host shows its host key fingerprint to confirm;
  after that only that key is accepted (the Credentials page lists the
  confirmed keys and can remove one after a host was rebuilt). Progress per
  target is shown live. SSH credentials in the store have a new optional
  field for the key passphrase.
  New routes `POST /api/agent-deploy`, `GET /api/agent-deploy/{run_id}`,
  `GET`/`DELETE /api/ssh-host-keys` (admin, audited), new tables
  `ssh_host_keys` and `agent_deploy_jobs` (migration 056), new dependency
  `asyncssh`. Switched by `NODEGLOW_SSH_DEPLOY` (`auto`/`on`/`off`). `auto`
  is on, and off only in multi-tenant mode: once the installation holds (or
  held) a second tenant, or with `NODEGLOW_MULTI_TENANT=on`.
- Reinstall an agent. "Reinstall agent" on an agent's page (and on a
  silent-agent incident) issues an install command bound to that agent: run
  on the agent's machine, it re-enrols the agent under its existing id, with
  its history, watched services and site, and the silent-agent incident
  resolves by itself. Before, a host that had lost its agent installation
  could only come back after the agent was deleted, as a new agent. The
  command works once, only on that host, and expires after 1 hour (up to
  24). New route `POST /api/agents/{id}/reinstall` (admin, audited); install
  tokens have a new column `agent_id` (migration 055).
- Evidence on incidents. Every incident now records how it is related to
  what, in one sentence with the numbers: "Rule-based" for the rule that
  fired, and "Confirmed" where a rule used a structural link — the topology
  parent all hosts of a network outage share, the failed upstream device of
  an upstream failure, the integration whose host is down. The shared object
  is stored as the incident's cause. Both appear in `GET /api/v2/dashboard`
  (`relations`, `cause` with its path from the topology root) and in the
  incident detail. New table `incident_relations` (migration 054), included
  in backups. Nothing about notifications changes.
- Suspected relations on incidents. For an incident in its first 30 minutes,
  the correlation run looks ten minutes around its onset for things with no
  structural link to its hosts: another incident that opened then, or a host
  logging at least three times its usual syslog volume for the hour. Each
  becomes a "Suspected" hint with its numbers ("opened 3 min before",
  "2520 messages/h, 4.2x its usual 600/h"), at most three per incident. They
  are shown, never notified, and change nothing about the incident.
- Latency and packet loss for any incident:
  `GET /api/v2/incidents/{id}/latency?hours=` returns the per-minute median
  and max latency and the share of failed checks of its hosts, with the
  medians before and since the onset. Only incidents about reachability have
  a chart (host down, network issue, upstream failure, integration host);
  the others answer 204. The dashboard's latency section uses the same
  builder, gains `loss_pct` and now always follows a reachability incident.
- Sites: group hosts and probes by location. New page **Infrastructure →
  Sites** (admins create, rename and delete), a site filter on the Hosts page
  (`?site=`), "Move to site" for selected hosts, a site field in the host
  dialog and a site per probe on the Agents page. A host takes the site of
  the probe that checks it unless it has its own. Shown only once there is
  more than one site. API under `/api/v1/sites`; no database migration.
- Sites on the overview and the topology: with two or more sites the
  overview shows "Sites" (hosts by site, its probes, a silent probe's hosts
  as no data) instead of the groups by checker, each row linked to the host
  list for that site. The topology page filters by site (`?site=`) and keeps
  uplinks from other sites as context. New dashboard section `sites`;
  topology nodes carry `site_id`.
- Silent agents are an incident. An agent or probe that has not reported
  for ten minutes opens "Agent silent: <name>" (rule `agent_silent`,
  warning) with the time of its last report, linked to its host, and
  resolves when it reports again. Not raised for agents that never
  reported, are disabled, or whose host is in maintenance, and not in the
  first ten minutes after a server start. Three or more in one run are one
  notification. Until now a stopped agent raised nothing: its host still
  answered a ping.
- Two-factor sign-in (TOTP). Every user can turn it on for their own account
  under the new **Account** page (account menu): scan a QR code with an
  authenticator app, confirm with a code, keep ten one-time recovery codes. Signing in then asks for
  the code after the password; LDAP accounts included. A code works once.
  Admins can turn it off for a user who lost their phone (Users page).
  Routes under `/api/account/mfa`; database revision 051.
- Account page: change your own password. Until now only admins could, on
  the Users page.
- Backup integrations (Proxmox Backup Server, Veeam, Synology) take per-job
  overrides of the "overdue" limit: one line per pattern, `weekly-* = 200`
  or `archive-vm = off`. A malformed line is reported, never silently
  ignored.
- PagerDuty, the way back: `POST /api/v1/events/pagerduty` applies an
  acknowledge or resolve done in PagerDuty to the Nodeglow incident.
- An integration's settings are checked when they are saved: a malformed
  Prometheus alert rule or backup override is refused with the line and the
  reason, instead of surfacing at the first collection.
- Certificate expiry incidents (`ssl_expiry`): a warning at 14 days left,
  critical at 3 days and when expired, resolved once the certificate is valid
  for longer again. Until now the days left were shown and never alerted on.
- Backup incidents (`backup`): a failed or overdue backup job opens an
  incident and resolves with the next successful run on schedule. The
  compliance job used to write its findings to the log only.
- Bulk "Maintenance for…" on the host list takes a duration
  (`maintenance_hours` on `PATCH /api/v1/hosts/bulk`).
- Host-down incidents. A host that fails its checks opens a `host_down`
  incident, for hosts the core checks, hosts behind a probe and agent hosts
  alike, after the offline grace period, and resolves when the host answers
  again. Before, a single host going down was a notification without an
  incident for core-checked hosts, and nothing at all for the others. The
  incident replaces the "Host offline" / "Host back online" notifications of
  the ping job and the rule `host_down_syslog` (syslog errors of the host are
  named in the summary).
- Heartbeat to an external monitor: with `NODEGLOW_HEARTBEAT_URL` set,
  Nodeglow requests that URL once a minute while its scheduler runs and
  Postgres answers. `/readyz` reports `scheduler_last_tick_seconds_ago`.
- A failed notification is retried after 5, 30 and 120 seconds. One alert
  that is still not delivered after its retries raises a self-check incident
  for the channel. It stays open, however long ago that was, until the next
  successful delivery or test, or until the channel is removed. A failed
  "Send test", weekly digest or daily AI summary alone opens none.
- The disk-space incident notifies when it opens and when it resolves.
- Incidents link to what they are about: "Open host" (one affected host) or
  "Open integration" in the header, and a link on every affected host. The
  incident API returns `integration` (id, type, name) for integration rules.
- Backups: every job says why it has its status (`status_reason`: overdue by
  how long, last run failed with which error, never ran).
- Thirteen integrations: Proxmox Backup Server, Veeam Backup & Replication,
  Synology Hyper Backup / Active Backup, Prometheus exporter scrape with
  alert rules, domain expiry (RDAP), Microsoft 365 / Entra ID, VMware
  vSphere, FortiGate, Kubernetes, NetBox (with optional host import),
  Hetzner Cloud, Infomaniak and Exoscale. They were built from the
  vendors' API documentation and tested against recorded-shape responses,
  not yet against live systems.
- On-call channels: PagerDuty (Events API v2), Opsgenie and Jira Service
  Management. One alert per incident (stable deduplication key), resolved
  when the incident resolves. A resolve reaches these channels regardless of
  the channel's minimum severity, so an alert is never left open there.
- Inbound events: `POST /api/v1/events` and an Alertmanager webhook receiver
  at `/api/v1/events/alertmanager` let other systems open, update and resolve
  incidents (rule `external_event`). See docs/API.md.
- API keys are also accepted as `Authorization: Bearer ng_…`, for senders
  that cannot set a custom header.
- Integration settings can have multi-line fields (alert rules, domain
  lists).
- Integration incidents. What an integration reports as a problem (a failed
  disk, a degraded RAID or pool, an expiring certificate, a UPS on battery, an
  unreachable DNS cluster node, ...) now opens an incident after two
  consecutive snapshots and resolves when it is gone (`integration_alert`).
  An integration that fails three collections in a row opens
  `integration_failed`, resolved by the next successful collection. Incidents
  of deleted or disabled integrations are resolved. Before, `parse_alerts()`
  was never called and these problems showed only on the detail page.
- Integration incidents name the affected ping host (the device an alert is
  about, else the integration's endpoint) and honour its maintenance window.
  Notifications go out after the commit, outside the snapshot write lock.
  `integration_failed` opens after two failed collections once the last
  success is ten minutes old.
- Alerts for UniFi (device disconnected, WAN down), Swisscom (connection
  down), Redfish (health, power off, temperature and fan sensors), Portainer
  (unreachable environment, restarting or unhealthy container), AdGuard
  (stopped, filtering off), Pi-hole (blocking off), firewalls (CPU, memory)
  and speedtest (minimum download/upload, off by default). Proxmox also
  checks the node root disk.
- Open integration incidents show on the integration's page (with links),
  as a count in the instance list and in the integration catalogue; the
  integration endpoints return them (`open_incidents`). Incident rules have
  plain names ("Integration not collecting").
- Integration alert limits per tenant (Settings → Monitoring → Integration
  alert limits): Proxmox node CPU/memory/disk, pool usage (Synology, TrueNAS,
  UniFi NAS), disk temperature (UniFi NAS), certificate expiry (NPM), UPS
  load, firewall CPU/memory, speedtest minimums.
- Release-signed agent updates: CI signs every agent binary with the agent
  release key (Ed25519; private key only in the vault and the GitHub secret
  `AGENT_RELEASE_SIGNING_KEY`), commits the signature next to the binary and
  attaches it to the GitHub Release. The release public key is compiled into
  the agent. Every agent of a multi-tenant installation accepts release-signed
  updates only; probes never apply an unsigned update (release signature or
  the local `update_public_key`); other single-tenant agents keep the pre-P2a
  paths. See docs/OPERATIONS.md#agent-updates.
- Multi-tenancy:
  operators create, suspend, resume and delete tenants under Administration →
  Tenants (deletion = 30 days suspended, then every PostgreSQL and ClickHouse
  row of the tenant is purged, its data keys destroyed first), assign
  retention plans (30 / 90 / 365 days),
  and see how many tenants exist. The second tenant needs the ClickHouse tenant
  rebuild and PostgreSQL row-level security (or
  `NODEGLOW_TENANTS_WITHOUT_RLS=1`). Migration 045.
- Tenant switcher in the top bar (only with more than one tenant).
- Support access: operators see a tenant's data only while its admin has
  granted time-limited access (Settings → Support access); every access is
  in the tenant's audit log and a banner shows it to every member. It
  cannot manage the tenant's users, passwords, API keys or install tokens.
- Per-tenant envelope encryption: every tenant's credentials (integration
  configs, credentials, notification channel secrets, SMTP/phpIPAM
  passwords) are encrypted with the tenant's own data key, wrapped by a key
  derived from `SECRET_KEY` (table `tenant_keys`, revision 046). Existing
  values move to the tenant key when the new backend starts, not during the
  migration, so the old backend keeps working while an update runs.
  Destroying a tenant's keys makes its secrets unreadable everywhere
  (crypto-shred). `python -m services.tenant_keys verify` reports the
  formats and decrypt failures without printing secrets. JSON backups carry
  the encrypted values and the wrapped keys, so restoring one needs
  `SECRET_KEY` as well as the passphrase. A channel secret that does not
  decrypt fails only its own notification channel.
- Probe syslog relay: a probe can receive syslog (UDP/TCP, port 514 by
  default) inside its network and forward it over its agent connection;
  messages land in the probe's tenant and site and are matched against the
  hosts of that site. Switched on per probe through the agent API
  (`syslog_relay_enabled`, `syslog_relay_port`); needs the updated agent.
  See docs/OPERATIONS.md "Probe syslog relay".
- `NODEGLOW_SYSLOG_LISTENER` (`auto` / `on` / `off`) for the server's own
  syslog listener; `off` for hosted installations where syslog is
  probe-only.

### Changed
- Every search field has one "Clear search" button in every browser (before,
  the hosts page showed two and Firefox none). Escape clears the field; inside
  a dialog a second Escape closes it.
- A dialog focuses its first text field when it opens instead of the close
  button, so typing right away no longer closes it.
- The setup page shows the full password rule under every password field and
  keeps the setup token, site name and user name after a rejected password.
- A few hosts down in a mostly healthy /24 are no longer titled a "Network
  issue": that title needs at least half of the checked hosts of the subnet
  down. Hosts whose address still answers get their own host-down incident.
  The TCP check names "connection refused" or a timeout.
- The backend image no longer contains pip.
- Multi-tenant mode (agents accept release-signed updates only, installers
  hand out no server-held key, SSH deploy `auto` is off) now follows the
  tenants: it is on once the installation holds a second tenant, and stays
  on (marker `multi_tenant_since`), or with the new `NODEGLOW_MULTI_TENANT=on`.
  In 2.0.0 it was on in every enterprise image, also with one tenant; such an
  installation is single-tenant again after the update. Agents that already
  latched release-only updates keep that (docs/OPERATIONS.md, "Agent updates").
- System status: the server's details (host name, platform, CPU, memory and
  disk, process, connection pool, background job list, database and table
  sizes, dashboard timing) are shown to admins only (in a multi-tenant
  installation, operators). Other users still see the installed version, the
  state of each component and their own counts of hosts, integrations,
  incidents, rules and messages.
- System requirements (docs/OPERATIONS.md) now rest on a load test: 500 hosts,
  100 agents and 50 syslog messages/s, with measured memory, CPU, check round
  and page times. The syslog rate limits (`NODEGLOW_SYSLOG_RATE_MAX`,
  `NODEGLOW_SYSLOG_RATE_WINDOW`, `NODEGLOW_SYSLOG_GLOBAL_RATE_MAX`) are
  documented. The load test scripts are in `tools/loadtest`.
- System status: the **Software updates** card, `GET /api/update/check` and
  `GET /api/update/status` are for admins only (in a multi-tenant
  installation, operators), like starting an update and listing its backups.
  Other users no longer see the update check result (the available releases)
  or the details of an update run. The installed version stays visible to
  everyone on the **Application** card.
- Alert rules with **Matches regex** / **Not matches regex** and the predictor
  blacklist use the RE2 syntax, the same as syslog rules (ClickHouse
  `match()`). RE2 has no backreferences and no lookaround; saving or testing a
  rule with such a pattern is refused with the reason, and so is saving such a
  blacklist entry in the settings. A rule stored earlier with a pattern RE2
  cannot read is skipped: the rules list marks it with the reason and the log
  has one warning per pattern, until the rule is edited. New backend
  dependency `google-re2` (BSD-3-Clause).
- HA, AI, multi-tenancy and SSO are part of the backend itself
  (`backend/features/`); the `ee/` directory, its plugin loader and the `ee`
  build context are gone. A source install builds the backend image from
  `backend/` alone, and `NODEGLOW_EE_PATH` is no longer read. Behaviour and
  database schema are unchanged (#152).
- The integration table in the README and on the website says per integration
  which version of the real product it was last tested against, and marks the
  ones that never ran against a real system. The AdGuard Home and Gitea rows now
  describe what is actually collected (AdGuard Home shows no filter lists).
  NetBox has been tested against NetBox 4.7.8 (v1 and v2 tokens, a token
  without some permissions, host import).
- One backend image. Releases publish `nodeglow-backend` only, labelled
  `AGPL-3.0-only`; the community build is gone. Installations of either 2.0.0
  image need nothing: the updater and `install.sh` switch them to
  `nodeglow-backend` on the next update and remove `NODEGLOW_BACKEND_IMAGE`
  from `.env` (data and `/data` untouched, the old `.env` kept as a backup).
  For the first update, which the 2.0.0 updater still does with the old name,
  every 2.x release also publishes `nodeglow-backend-community` as a signed
  alias of the same image; it is dropped in 3.0.0. `--edition` of
  `install.sh` and `scripts/make-offline-bundle.sh` is ignored with a
  warning. Installations that pull from their own mirror and ran the
  community image need both names in the mirror until they are switched. See
  [docs/INSTALL.md](docs/INSTALL.md#backend-image).
- No more edition wording. The About panel shows the license (AGPL-3.0-only)
  instead of "Edition: Enterprise/Community", and the notes for a feature the
  backend does not report no longer mention Nodeglow Enterprise. The
  `edition` field of `GET /api/v2/features` is deprecated: it stays
  `"enterprise"` for clients of 2.0 (#162).
- No license keys any more. HA scheduler leader election, Glow, AI
  postmortems, the AI daily summary, multi-tenancy and single sign-on work
  without a key and stay off until they are configured (AI: opt-in and a
  provider; HA: `REDIS_URL`; a second tenant; an identity provider). The
  license check, Settings → License, the license banner, the `max_tenants`
  limit and the `402` answers are gone, and so are `NODEGLOW_LICENSE` and
  `NODEGLOW_DISABLE_EE`. An installation updated from 2.0 needs no change:
  a stored key and both variables are ignored. `GET /api/v2/features` no
  longer has a `license` field; the SSO list no longer has `licence`, and
  the tenant list's `usage` is only `{"count": n}`.
  **One change for 2.0 installations without a key that set `REDIS_URL`:**
  scheduler leader election now always runs when `REDIS_URL` reaches the
  backend. Scheduled jobs (checks, alerts, notifications) start paused and
  run once this instance holds the Redis lease, so while Redis does not
  answer, no jobs run. This is reported: after 30 s without an answer the
  backend logs an ERROR, System status shows Background jobs as "Stalled",
  and `/readyz` has a `scheduler` field (`state: "stalled"`). For a single
  backend process, remove `REDIS_URL`.
- A log volume anomaly is shown, not sent. The `log_anomaly` incident opens
  with severity `info` (no status colour, no glow) and notifies no channel:
  not when it opens, not when it times out, not when it is resolved by hand.
  More log lines than usual is a hint, not an alarm; on a real instance the
  rule raised 158 incidents in 30 days, none of them a fault, mostly bursts
  of SSH sessions on hypervisors, backups and cron runs. Errors still reach
  the channels through their own rules (rising error trend, template
  diversity, alert rules).
- The refusal to enrol an already enrolled hostname (`409 agent_exists`) now
  points to "Reinstall agent", and the silent-agent incident names it as the
  way to bring an agent back.
- Certificates that Nginx Proxy Manager renews itself (Let's Encrypt) warn
  from 21 days instead of 30. NPM renews them hourly once fewer than 30 days
  are left, so 30 to 21 days is a renewal in progress, shown as "Renewing";
  below 21 the certificate page says "Renewal overdue" and the overview lists
  it. Uploaded certificates still warn at 30 days. The NPM snapshot carries
  `auto_renew` per certificate, `/api/ssl` adds `auto_renew` and `warn_days`.
- One typeface for the whole web UI: Figtree replaces Inter Tight (text),
  Sora (titles and big numbers) and JetBrains Mono (addresses, rule names,
  logs). No monospace web font is shipped any more; figures still line up in
  columns through tabular numerals. Install commands, API keys and the 2FA
  secret use the operating system's monospace face, so similar characters
  stay distinct. The font stays self-hosted, so builds need no network. The
  wordmark in the logo is unchanged.
- New overview (design concept F, phase 2). It answers "what needs me" in one
  sentence and shows every problem once: open incidents first, one line each;
  opening one shows the path from the network edge to the parent its hosts
  share, the evidence labelled Confirmed (topology) or Rule-based, the latency
  of its hosts and the actions. Everything else that wants a look (silent
  probes, failing integrations, hosts with issues outside every incident, disk
  and certificate forecasts, new hosts) is one list on the right, folded and
  capped at six rows, so the page keeps its size with 500 hosts. Figures carry
  sparklines; hosts are shown per checker as proportion bars. The topology,
  internet, syslog, availability and "since last visit" cards left the
  overview; the topology has its own page.
- Softer shapes and a labelled navigation rail (design concept F, phase 1).
  Cards, dialogs and fields are rounder, buttons and segmented controls are
  pills, and cards carry their edge as a light shadow instead of a border.
  From 1100 px the rail shows section names next to the icons; **Collapse**
  at its bottom brings back the slim icon rail and is remembered. The count
  badges on the rail and the mobile tab bar are now a soft red with red text,
  because white on red was hard to read.
- CI runs the backend suite a second time with the clock thirty days ahead
  (`tests/clockshift.py`). Tests whose fixtures carry fixed dates fail there
  before they are merged, instead of on their own days later.
- Backup incidents are grouped: from three failed or overdue jobs of one
  source on, they are one incident ("45 backups overdue (proxmox)") that
  names the jobs, instead of one incident and one notification per job. A
  backup server that stops makes every job overdue at once.
- `docker-compose.yml` (installations run from a checkout) uses ClickHouse
  26.8 LTS; 24.8 is end of life. **An installation that still runs 24.8
  must not jump in one step**: set the image to 25.3, start, then 25.8,
  26.3 and 26.8, one start each, and only then pull this change
  (docs/OPERATIONS.md, "ClickHouse 26.8 on a git checkout"). Each step
  takes a few seconds; syslog messages arriving during a restart are lost.
- Release installations run ClickHouse 26.8 LTS as well
  (`docker-compose.release.yml`), and the CI tests against 26.8. Both compose
  files refuse to start ClickHouse 26.8 on data that no 26.3 or newer has
  opened, whatever started it (2.0.0's `install.sh`, which only copies the
  new compose file and runs `docker compose up -d`, or a plain `docker
  compose up -d`): ClickHouse then logs `nodeglow: not starting` with the next
  step once a minute and leaves the data alone. The current `install.sh` and
  the updater's start-up check recognise this state and move the data from
  24.8. Upgrade with the current `install.sh`, not with the copy 2.0.0 put in
  the installation directory (docs/INSTALL.md, "Upgrading"). The
  updater moves an installation on 24.8 there by itself: a new step
  `clickhouse` pulls the images first, then starts 25.3, 25.8 and 26.3 once
  each on the data before 26.8 runs. `install.sh` does the same, and offline
  bundles carry the images it needs. A release whose ClickHouse is older than
  the data (for example a checkout on 26.8 moved to an older release) is
  refused before anything changes. Once a version has been started on the
  data, nothing older starts on it again: if a step or the new version fails,
  the previous release files come back, but ClickHouse stays on the newest
  version started, pinned in the restored compose file, and the error says
  what to check. That version is recorded in `.clickhouse-data-version` in the
  installation directory before it starts, so a move that is interrupted or
  fails (updater restarted, host rebooted, SSH session lost) starts it once
  more on the next attempt, removes step containers left behind, and goes on
  from there. An `install.sh` that is interrupted during the move (Ctrl-C,
  SSH session lost) removes its step container and pins the compose file to
  that version before it exits.
  An update from 2.0.0 runs 2.0.0's updater, which has no such step: it
  installs the 26.8 compose file but leaves ClickHouse on 24.8. The new
  updater notices this when it starts and moves ClickHouse up as an update
  run of its own, visible on the update page. If that run cannot finish, it
  pins the compose file to the version the data is on, so a later
  `docker compose up -d` cannot make the jump. Until the new updater has
  started and that run has finished, do not run `docker compose up -d`: the
  compose file already names 26.8. If 2.0.0's update page says the updater
  was not recreated, run
  `docker compose up -d --no-deps --force-recreate updater`. If the ClickHouse container
  was recreated in the meantime (a parallel `docker compose up -d`), the
  compose file names the new version and nothing else is started. The
  updater waits up to 15 minutes for ClickHouse to answer on the new version,
  as `install.sh` does. After a move, `install.sh` starts ClickHouse alone
  and waits until it answers on the new version before it starts the rest of
  the stack (with `--no-start` it stops there). The servers started for the
  steps in between run without a network. A docker command that hangs
  until its timeout, or cannot run at all, counts as a failed step like any
  other, and the real ClickHouse is started again only after the step
  servers are gone.
  To retry a failed move, the error says to run
  `docker compose up -d --no-deps --force-recreate updater`: a plain
  `up -d updater` leaves the unchanged updater running, and the catch-up
  never runs again. The single-service `docker compose up -d nodeglow` hints
  in the docs now use `--no-deps` as well, so that they cannot recreate
  ClickHouse on a newer version than the data is on. A failed update run
  keeps the start and the end of its error message when it has to be
  shortened. Without a ClickHouse container but with its data kept (after
  `docker compose down`), `install.sh` and the updater no longer start the
  new version on it: if the version would change, they refuse before
  anything changes and say to start ClickHouse on the old version first.
  **There is no way back to 2.0.0's ClickHouse 24.8** once 26.8 has run on
  the data: 24.8 exits on start and the stack stays down. That includes
  restoring the `*.bak-<run>` compose file the updater keeps without changing
  its ClickHouse image, and running 2.0.0's `install.sh` again. To go back to an older Nodeglow, keep the
  ClickHouse image the data is on, see
  [Upgrade policy](docs/OPERATIONS.md#upgrade-policy).
  The catch-up at updater start no longer gives up when a scheduled backup
  is running at that moment: it checks again every minute, for up to six
  hours, until it can start or an update run has moved ClickHouse itself.
- Updates wait until the new version runs and reports healthy (new step
  `health`). A release that does not come up is rolled back: the updater
  restores the previous compose file and `.env` and starts the previous
  version again. Before, `docker compose up` returning 0 counted as a
  successful update, and a release that crashed on start left the instance
  down. The database is not rolled back.
- Container logs are rotated (`local` driver, 5 files of 50 MB per service).
  They used to grow without limit.
- `multi_host_down` is keyed by subnet and `upstream_failure` by the failed
  parent, no longer by the exact set of hosts: an outage that spreads stays
  one incident, with its host list and count kept current. Incidents open
  under the old keys resolve once and reopen under the new ones.
- An incident's timeline gets an entry when something changed, not one per
  cycle. A day-long outage used to collect over a thousand identical lines.
- A backup job counts as overdue after its interval plus a quarter (at least
  two hours), not at the bare interval.
- The reason of an integration failure is cleaned of the web-reference link
  and followed by what the error usually means (login rejected, not
  reachable, certificate not trusted).
- Unfiltered `/api/bandwidth/history` returns the total over all interfaces
  per time bucket instead of the first 2000 raw samples.
- Telegram, Discord, webhook and e-mail notifications now carry a link into
  Nodeglow when the public URL is set (webhook payload field `url`). Before,
  only Teams, Slack and ntfy did. Host offline and back-online notifications
  link to the host list.
- Manual maintenance on a host defaults to two hours. "Until I end it" has to
  be chosen on purpose.
- The first-run welcome no longer prints install commands. Its links open the
  "Add host" and "Add agent" dialogs directly (`/hosts?add=1`, `/agents?add=1`).
- An agent's own log entries are attributed to its own host by name, no
  longer by the address the request came from (behind NAT that was the
  customer's router).
- Nodeglow is fully open source. All of it, including the former enterprise
  features (high availability, the AI features, multi-tenancy, single
  sign-on), is licensed under the AGPL-3.0-only; the draft Nodeglow
  Enterprise License no longer applies to any part of it. There is one
  edition and nothing to buy.
- Contributions need a DCO sign-off (`git commit -s`) instead of the
  contributor license agreement, which is gone. A CI check ("DCO") verifies
  the sign-off on every commit of a pull request; bot commits are exempt.

### Fixed
- The Logs live tail stayed at "0 messages" in browsers: the frontend
  compressed the event stream and held it in its buffer. Its times are now
  UTC like the list, so both show the same local time.
- An untrusted certificate, a name that does not resolve and a refused
  connection are named as such by integrations (Pi-hole, NetBox, Kubernetes) and host checks instead of a generic connection error, with a
  hint to "Verify SSL" or to the address and DNS. A down host shows the
  recorded reason instead of "Last check failed".
- Agents installed with a legacy SHA-256 token got HTTP 500 on every report
  since the tenant check; they are accepted again and their token hash is
  migrated.
- Speedtest: a direction `speedtest-cli` did not measure (0.0 Mbit/s, 0
  bytes) is stored as missing instead of 0, so it no longer draws a 0 into
  the history or hides a minimum alert; a run that measured nothing fails
  with a named error.
- Probe agents built HTTP/HTTPS check URLs differently from the server (port
  after the path, IPv6 without brackets); they now request the same URL.
- An open host page refreshes when a new host's first check result arrives,
  also when that result is a failure.
- Severity, facility and app name of an agent's own log entries are checked
  before they are stored, and log text UTF-8 cannot encode is stored with the
  bad characters replaced.
- Integration types are named by their display name ("NetBox", not
  "Netbox") on the list and detail pages.
- The public URL in the notification form is an installation setting: only
  the installation operator can change it; for tenant admins it is read-only.
- A card title on the overview is no longer cut for its subtitle on a phone
  ("Open in…"); the subtitle wraps below it.
- "Needs a look" opened the host list for an integration disk forecast or a
  failing integration; it opens the integration (and a silent probe its
  agent page).
- Alert rules on a field with `*` (such as `disks.*.temp` or
  `preview.*.value`) checked only the first list item, so a rule stayed
  silent when another disk, VM or series crossed the threshold. `*` now
  checks every item: the rule triggers when any item meets the condition,
  and for "Not equals", "Does not contain" and "Not matches regex" only when
  no item equals, contains or matches the threshold. The alert text and the
  rule test name the matching item (`preview.1.value = 5200000000.0 (greater
  than 1), 1 more item`), message templates gain `{path}`, and the rule
  editor says how `*` is read. `/api/rules/test` also returns
  `matched_path`, `matches` and `items_checked`. Check rules with `*` and a
  "not" condition: they used to fire as soon as the first item did not match.
- Ping and integration alert rules (for example a Prometheus series) open an
  incident when they fire, like syslog rules: with the rule's severity, the
  ping host as affected host, a "🔴 Incident" message and a "✅ Resolved"
  message once the condition no longer held for ten minutes. They used to
  send only a message titled "Rule: …", again after every cooldown for as
  long as the condition held, with nothing to acknowledge or resolve. While
  a rule's incident is open, every match keeps it open, also during the
  cooldown, which now only spaces out new incidents; its timeline keeps the
  value that opened it instead of a new entry per changed value. Messages of
  all alert rules, syslog ones included, go to the channels selected on the
  rule; a syslog rule's incident used to notify every channel.
- The Logs page searched only the newest 200 messages, so on a busy
  installation a line from an hour ago could not be found. Search, host,
  severity and a new time range (15 minutes to 30 days) are now applied by
  the server, older messages load page by page, and the host filter lists
  every sender of the range (`/api/v1/syslog` gained `minutes`, `hostname`,
  `before` and `skip`; new `/api/v1/syslog/sources`). The search box now
  matches the message text only, no longer the hostname: pick the sender in
  the Host filter instead. While older pages are shown, the list no longer
  refreshes itself every 10 seconds; use Refresh.
- Discovered ports, the Discovery page, the alert rule list ("last
  triggered"), the syslog template browser and the dashboard's recent
  incidents showed times off by the browser's UTC offset: east of UTC a port
  found a minute ago read "1h ago". These endpoints now send ISO 8601 times in
  UTC with a `Z`, like the rest of the API (`/api/v1/rules`
  `last_triggered_at` changes from `2026-10-10 08:30:00` to
  `2026-10-10T08:30:00Z`). A syslog template without a time now gives `null`
  instead of the text `"None"`.
- "Send test" on Settings, Notifications says why a channel failed (for
  example `telegram: HTTP 401 Unauthorized from api.telegram.org`) instead of
  "Check server logs". Error texts in the history, the logs and the
  self-check incident keep only the scheme and host of a URL, so webhook
  secrets and bot tokens in URLs are no longer stored there.
- Self-check incidents (a job that stopped completing, stale data, a failing
  notification channel, a quiet probe, the missing heartbeat) now resolve
  with a "resolved" entry on their timeline and a "✅ Resolved" notification,
  like agent and integration incidents. They used to close silently, so
  whoever was paged never learned the problem was over. A problem whose
  wording changes ("no data recorded" turning into "data is stale") stays
  one incident instead of being closed and opened again.
- HTTP and HTTPS checks ignored the host's port: a host with Port 8080 was
  checked on port 80 (or 443) and showed as down. They now use the port
  unless it belongs to a plain TCP check on the same host, as port discovery
  sets it up; a full URL with its own port still wins. A host with both an
  HTTP and an HTTPS check gives the port to one of them and the other keeps
  its default: 443 and 8443 go to HTTPS, any other port to HTTP. So "Monitor
  SSL" next to an HTTP check on 8080 checks the certificate on 443. On
  upgrade, such a host with a port moves that one check onto it; check the
  port field of hosts with both checks. IPv6 addresses are
  put in brackets. The certificate expiry check reads the certificate from
  the same port. Monitoring a discovered port on a host whose web check has
  a port adds a TCP check with its own port instead of taking that port.
  Unmonitoring a discovered port removes the port it had put into the host's
  port field, so the web check does not move onto it, and leaves a TCP check
  on another port in place (a host that had a port of its own before 2.0.0
  monitored a discovered port keeps its TCP check on that port). Removing
  the TCP check on the host page, or adding a second TCP port there, takes
  the TCP check's port out of the port field as well, through the API and
  bulk edits too, also on hosts without a web check (a web check added later
  would take it). On upgrade, ports that unmonitoring or removing the TCP
  check left behind in 2.0.0 are cleared where the audit log shows
  that origin; ports entered by hand stay. The certificate detail and
  refresh, and probe agents, follow the same port rule. A check change that
  would move a web check that keeps running onto another port is refused
  with the reason: turning on HTTP next to an HTTPS check on 8006, "Monitor
  SSL" next to an HTTP check on 8443, or adding a plain TCP check to a web
  check with a port. Removing the web check that has the port takes the port
  with it, so the other web check stays on its default. After a rollback to
  2.0.0, TCP checks of discovered ports monitored under this version can be
  removed on the host's checks card only, not from the discovered ports list.
- OPNsense: hostname, CPU, memory and uptime were always 0 or "unknown",
  because they were read from an answer that does not carry them, so the CPU
  and memory alerts could never fire; interfaces were fetched but never
  shown. They now come from the system, activity and interface endpoints of
  the OPNsense API, the detail page lists the assigned interfaces and the
  gateways, an interface without link raises an incident, a gateway the
  monitor reports down a critical one and packet loss or delay a warning. A
  wrong key or secret and a key whose user may not read a section are named,
  with the OPNsense privilege it needs (Lobby: Dashboard, Diagnostics: System
  Activity, Status: Interfaces, System: Gateways; a non-admin user is
  enough); the full package list is no longer downloaded on every
  collection. Tested against OPNsense 26.7; pfSense not yet.
- pfSense: every collection failed, because the integration asked the REST
  API package for `/api/v1/system/info`, an endpoint no version of the
  package has. It now reads the status, version, host name, interface and
  gateway endpoints of package v2 (`/api/v2`) and falls back to v1 for older
  installations; CPU, memory, uptime, interfaces and gateways are shown and
  alert like OPNsense's (v1 reports no CPU usage or uptime, shown as
  unknown). A missing REST API package, a wrong password, a section the user
  may not read and a timeout are named instead of an empty error. Tested
  against pfSense CE 2.7.2 with package v2.4.3 and v1.9.1. A wrong password
  or OPNsense API secret no longer gets the misleading hint "No connection"
  appended. With package v2, a user without the needed REST API privilege
  is told its name (e.g. `api-v2-status-gateways-get`).
  An assigned but disabled interface (a spare port) is listed by pfSense
  as down; it no longer raises "Firewall interface down". Package v2
  reads this from the interface configuration, which needs the privilege
  `api-v2-interfaces-get`. The detail page shows it as Disabled.
- Redfish: power supplies were never read, so a power supply the BMC reports
  as Warning or Critical stayed green; they are now listed on the detail page
  and raise an incident. A fault the BMC reports only in the health rollup
  (a failed DIMM under a system whose own health is OK) now marks the server
  degraded. A fan at 0 RPM showed no reading. A wrong password showed a raw
  401 for a fallback address the BMC does not have; it is now named, and so
  is an address without Redfish. BMCs without the older Thermal and Power
  resources now show fans, temperatures, power supplies and power draw from
  ThermalSubsystem, PowerSubsystem and EnvironmentMetrics. Tested against the
  DMTF Redfish Mockup Server 1.3.0 as a simulated BMC; not yet against real
  hardware.
- UniFi: a site without a UniFi gateway (the router is another make) raised a
  critical "WAN down" incident, because the controller reports its WAN as
  "unknown"; such a WAN is no longer shown or alerted on. A wrong password, a
  wrong site name (the controller answers 401, which read like a wrong
  password) and "UniFi OS (UDM/UDR)" turned on for a self-hosted Network
  Application are now named, the wrong site with the sites the user can open.
  The event list, which Network 10 no longer offers and Nodeglow never showed,
  is no longer fetched, so the detail page no longer reports it as missing.
  Tested against UniFi Network Application 10.6.111 with an access point and
  a switch simulated over the inform protocol.
- Domain expiry: a host name such as `www.example.com` raised a critical
  "Domain not found" incident (registries answer 404 for names below a
  domain), and for .org and .dev it was silently listed as unknown (those
  registries answer 400). Host names are now checked as the registered domain
  they lie below; a name below a public suffix such as `co.uk` that is not
  registered still counts as not found. A lookup that fails (HTTP error,
  timeout, bad answer) now raises a "Domain expiry not readable" warning
  instead of only listing the domain as unknown. Tested against the public
  RDAP servers of .com, .org, .dev, .uk, .fr, .nl and .swiss.
- Integration detail pages: when the latest collection failed, the page said
  "No data collected yet" and hid everything collected before. It now shows
  the last successful collection under the error, with its time.
- Speedtest: the tool ran with a fixed 180 s limit whatever
  `NODEGLOW_SPEEDTEST_TIMEOUT` said, so a raised limit still ended runs at
  180 s and a lowered one left the tool loading the uplink after the
  collection had been given up. It now ends just before that limit and says
  so. A tool that prints no result is named instead of showing
  "Expecting value: line 1 column 1". Tested against `speedtest-cli` 2.1.3
  and the public speedtest.net servers: values, download and upload minimum
  alerts, an unknown server ID, no connection, and recovery.
- Proxmox Backup Server: an API token that may not see the tasks of other
  users (no Sys.Audit on `/system/tasks`, e.g. only DatastoreAudit on
  `/datastore`) showed "0 failed tasks", because PBS answers with the token's
  own tasks only; failed backup and verify jobs never alerted. The tasks are
  now shown as not readable, naming the missing privilege. A token that may
  see no datastore at all (with privilege separation, its user has no ACL
  entry) fails with a worded error instead of passing with zero datastores,
  refused requests name the privilege they need, and a wrong token names what
  to check. Tested against Proxmox Backup Server 4.2.16: datastores,
  namespaces, verification, failed verify task, overdue group, wrong token,
  self-signed certificate, stopped server and recovery.
- Kubernetes: an API server certificate that is not trusted was reported as
  "ConnectError … No connection"; it is now named as a TLS verification
  failure with OpenSSL's reason and a pointer to the CA certificate field.
- The Hosts, Incidents and Agents pages, the Overview and the navigation
  badges open while ClickHouse is unreachable instead of failing with HTTP 500.
  Rows come from PostgreSQL without live values, hosts show "No data" with the
  reason "Metrics store unreachable", and a banner says that ClickHouse cannot
  be read. Charts that need ClickHouse answer 503 with that reason, and cards
  that need it show as failed. A hanging ClickHouse holds a page for at most
  5 s instead of 30 s per read, and reads are skipped for 15 s after a failure.
- Portainer: the detail view shows the environments, their containers and
  the stacks; it showed only dashes, because it read fields the
  collector never sent. Each environment lists its containers with state
  (unhealthy marked), status, stack and published ports; stacks show their
  environment and whether they are active. Tested against Portainer CE 2.45.6.
- Portainer: an environment Portainer cannot reach opens a critical
  "Environment unreachable" incident at once, with Docker's error, instead of
  showing zero containers until Portainer's own check marks it down (up to
  5 minutes later, and only then alerting). Kubernetes and Azure environments
  are listed without asking them for Docker containers, and a wrong API key
  fails with a message that says where to create an access token.
- Deleting a single sign-on provider removes the tenant membership of the
  users who reached that tenant only through it, also when they have a
  single sign-on identity in another tenant. That tenant's membership stays.
- UPS / NUT: the low-battery and replace-battery alerts fire again. Only the
  first status flag was read, so `OB LB` (on battery, battery low) raised
  "on battery" only and `OL RB` raised nothing. Overloaded (`OVER`) and
  forced shutdown (`FSD`) now open critical incidents too, and the detail view
  shows every flag and colours its status banner for them, also on mains power. Values the UPS does not report (many small units send no
  voltages or load) are shown as unknown instead of 0 V and 0 %. A UPS name
  upsd does not know, a driver that is not connected, stale data, a refused
  or dropped connection and a timeout fail with a worded error (the unknown
  name lists the names upsd has) instead of `ERR UNKNOWN-UPS` or an empty
  message, and a connection upsd closes no longer keeps the collector busy.
  The username and password fields say that reading needs none: upsd does not
  check them for reading. Tested against Network UPS Tools 2.8.2.
- Proxmox: the backup task logs kept in memory are kept per API token. Two
  integrations pointing at the same Proxmox with different tokens each read
  a log with their own token.
- The sign-in limits and the audit log no longer believe an
  `X-Forwarded-For` header that a client sent itself: the frontend now works
  out the client address and passes only that on. It believes the header only
  from trusted proxies, by default loopback, the private ranges and
  `100.64.0.0/10` (CGNAT, Tailscale/Headscale), so a reverse proxy on the LAN
  or on a tailnet keeps working unchanged. With this default, clients
  that themselves have a private or tailnet address can still name their own
  address, directly and through the proxy; set `TRUSTED_PROXIES` in `.env` to
  the proxy's own address to close that. A proxy outside these ranges (e.g. a CDN edge) must be added to
  `TRUSTED_PROXIES`, or all its clients share one sign-in throttle. With
  rootless Docker or Docker Desktop, and for IPv6 clients that Docker's
  `docker-proxy` carries into an IPv4-only network (the default), clients can
  still name their own address: put a reverse proxy on the host in front and
  set `UI_BIND=127.0.0.1`. See "Client addresses" in
  [docs/OPERATIONS.md](docs/OPERATIONS.md).
- The edit dialog of an integration shows the stored settings: address,
  checkboxes such as **Verify SSL**, text and number fields and the poll
  interval were empty or unchecked although they were stored. Secrets stay
  hidden ("unchanged"); saving sends only what was changed. A poll interval
  entered when creating an instance was dropped; it is now stored, and an
  invalid one is refused. New admin-only route
  `GET /api/integration/{type}/{id}/config` returns the stored values without
  secrets (#173).
- phpIPAM: addresses tagged "Offline" counted as active and were imported
  as ping hosts; phpIPAM 1.9 has no "active" flag, so "Inactive" always showed
  0. They now count as inactive and are not imported. "Subnets" counted the
  subnets that hold an address rather than all of them. A plain-HTTP address,
  the API being turned off, an unknown App ID, a wrong app code and a wrong
  username or password showed a raw HTTP error ("503 Service Unavailable",
  "401 Unauthorized"), as did a configuration with neither an App Secret nor
  a login; each is now named with what to change.
- Home Assistant: "Total entities" counted ten domains only (58 of 133 on the
  test instance); it now counts every entity, and "Entities by domain" lists
  every domain. A wrong access token and an address Home Assistant banned
  (`ip_bans.yaml`) are now explained instead of showing a raw HTTP error.
- Nginx Proxy Manager: a proxy host, redirection, stream or 404 host whose
  nginx configuration NPM could not load (NPM shows it as "Offline") was
  listed as enabled. It is now shown as offline with nginx's error, and a
  critical incident opens until it is fixed. A certificate valid for less
  than a day counted and alerted as expired. A wrong email or password, a
  user with two-factor authentication and a user without View permission on
  some items (listed by name) are now explained instead of showing a raw
  HTTP error. Tested against Nginx Proxy Manager 2.17.1.
- Technitium DNS: a wrong or expired API token and a token whose user lacks a
  permission showed only the raw API answer of whichever call failed first.
  They now say what is wrong and where to fix it (create a new token, or the
  Technitium permission sections the user may not view). "Domains on list"
  now also counts the zones blocked by hand, not only those from block lists.
  Tested against Technitium DNS Server 15.6.2, standalone and as a two-node
  cluster.
- Pi-hole: a Pi-hole 6 without a password could not
  be collected at all, the "Blocking disabled" incident never opened (the
  blocking state was not read), and clients and the last gravity update were
  always empty. A refused login now shows Pi-hole's reason (wrong password,
  two-factor on, or no password but reached by a name Pi-hole does not accept)
  instead of a Pi-hole 5 error, and Pi-hole 5 errors no longer show the API
  token from the request URL; a wrong Pi-hole 5 token is named as such. Tested
  against Pi-hole 6 (FTL 6.9.1) and Pi-hole 5.18.3.
- An integration's poll interval changed in the edit dialog was dropped
  without a word, and editing any other field of an instance removed an
  interval set when it was created. It is now saved; an empty field returns to
  the integration's default and an invalid value is refused.
- Integrations polled one scheduler tick later than configured: a 60 s
  integration ran every 120 s, a 300 s one every 360 s. A collection that
  takes up to half a tick no longer pushes the next one to the following tick.
- Integration detail pages for NetBox, FortiGate, Kubernetes, Hetzner Cloud and
  Exoscale showed the notice about what could not be read twice. The NetBox
  prefix table no longer shows an always empty utilisation column (NetBox does
  not report it).
- A failing integration shows the same explanation everywhere: the
  integration list and detail page, the Overview and System status now say
  what the error usually means ("The system rejected the login. Check the user
  name, password or token ...") like the failure incident does, instead of the
  raw HTTP client text with its link to a web reference (#171).
- Agent logs keep the time they were logged. The server parsed an agent
  log entry's timestamp in one format the agent never sends (journal and
  syslog file send `+00:00` with a fraction, the Windows event log seven
  fraction digits and `Z`) and stored the receive time for every entry. A
  timestamp more than 5 minutes ahead or older than 7 days, or one that
  cannot be parsed, still falls back to the receive time.
- System status → Operations showed "Notification channels: None configured"
  when the generic webhook was the only channel, although alerts were
  delivered through it. The webhook is now listed like the other channels.
- The documented database restore (INSTALL.md "Restore onto a fresh host",
  OPERATIONS.md "Restoring") now uses `pg_restore --no-privileges`. On a fresh
  host the app user `nodeglow_app` does not exist before the first start, so
  the previous command reported one error per grant and exited 1 although the
  restore had worked; the backend re-applies the grants on every start. Both
  documents now say what a successful restore looks like.
- Restoring an older dump over an installation that already ran, such as a
  backup from before an update, no longer leaves a half-restored database. The
  documented `pg_restore --clean` dropped only the tables in the dump; tables
  and foreign keys added by a newer version stayed, the restore failed with
  errors, and current and restored rows ended up mixed. The documented restore
  now checks the file with `gunzip -t`, restores into a new, empty database
  (`nodeglow_restore`) and swaps it in, all in one `&&` chain, so the swap
  runs only after every earlier step succeeded, even when the block is pasted
  as a whole. The previous database stays as `nodeglow_before_restore` until
  the operator drops it in a separate step. A wrong path, a damaged gzip file
  or a truncated dump leaves the current data in place; the docs say how to
  remove the half-filled `nodeglow_restore` such a restore leaves. The `updater`
  service, which runs the scheduled backups, is now stopped during a restore
  as well. A CI job takes the restore blocks from INSTALL.md and
  OPERATIONS.md and runs them unchanged against a fresh cluster, an existing
  database, a dump one migration older than the database, and missing,
  truncated, cut-short and damaged dumps.
- `install.sh` replaced its own running copy in place when run from the
  installation directory (`cd /opt/nodeglow && sudo sh install.sh`), so the
  shell read on in the new file and ended with a syntax error and exit status
  2 after a successful upgrade. It now writes the new copy next to it and
  renames it. This takes effect once this `install.sh` is in the installation
  directory. If the copy there is still the one from 2.0.0 (also after updates
  through the UI, which do not replace it), do not upgrade with it: fetch the
  current `install.sh` first (docs/INSTALL.md, "Upgrading"). 2.0.0's copy
  also ends with a syntax error and exit status 2.
  The closing hint names the right place for updates in the UI.
- The docs no longer end at the setup wizard: a "First steps" section in
  docs/INSTALL.md, linked from the README and the website, covers the first
  host, a notification channel, the "Send notifications" switch that is off
  on a new installation (and that "Send test" does not check), and how long
  it takes until a down host alerts.
- The website's "Installation guide" link points to the docs of the latest
  release instead of `main`, and the README, INSTALL.md and OPERATIONS.md
  mark what 2.0.0 does not have yet (setup token, `host_down` incident for a
  single host, external monitor, PagerDuty, Opsgenie and Jira Service
  Management), so a new installation matches the docs it is installed with.
- Proxmox backups no longer read as overdue when the API token is read-only
  (`PVEAuditor`). Proxmox hides backup files from such a token without an
  error. Nodeglow now also reads the results from the vzdump task logs, which
  the auditor role may see. If neither can be read, the jobs show as "not
  checked" instead of overdue, and the integration page names the cause.
- A guest whose backup fails inside a Proxmox job for many guests is now
  reported as failed. Before, only its missing file counted, a day later.
- The update from the UI (git installs) failed at "Build images" with "the
  classic builder doesn't support additional contexts": the updater's Docker
  CLI had no buildx plugin, and the backend image is built with the `ee`
  context. The updater image now ships buildx (and checks it when built), and
  the preflight refuses an update without it before the backup and the pull.
  An existing updater has to be rebuilt once by hand
  (`docker compose build updater && docker compose up -d updater`).
- The "Reinstall agent" dialog never offered "Through a probe". The agent and
  incident pages hand the dialog only the agent being reinstalled, so no probe
  was ever in its list. The dialog now reads the agent list itself.
- Agent memory, load and network counters never reached ClickHouse. The
  heartbeat handler only read the nested shape of the legacy Python agents
  (`memory.pct`, `load.load_1`, `network.rx_bytes`), while the Rust agent sends
  flat keys (`mem_pct`, `load_1`, `rx_bytes`), so every agent showed Memory
  as "-" and `mem_pct` was null in `/api/v1/agents`. Both shapes are read now,
  flat keys first. Rows stored so far keep their NULLs.
- A disabled host still raised incidents through integrations and agents.
  An integration alert about a device whose ping host is disabled (a UniFi
  bridge reported "Device disconnected" every working day) and a silent agent
  whose hosts are all disabled now open nothing, like a host in maintenance;
  an open integration alert for such a host is resolved on the next snapshot
  and a silent-agent incident on the next run.
- Proxmox "Install agent on all LXCs" never worked: it ran `/install/linux`
  without an install token (always refused) through an `ssh` binary the
  backend image does not contain. It now uses the SSH deploy above (one
  connection to the node, `pct exec` per container, a token per container,
  the node's host key confirmed first) and shows each container's result.
  Containers on other nodes of a cluster are listed as skipped instead of
  failing; without an SSH key it returns a script with a fresh install
  token. The
  integration has a new optional field "SSH Port (for deploy)".
- Integration alerts find their host without an address: a disconnected UniFi
  device often reports no IP, so the alert fell back to the controller's host
  and a disabled device still raised it. It is now matched by MAC address, then
  address, then name, and a MAC or name shared by several hosts matches none of
  them.
- "Rising error trend" kept firing for errors that had stopped. The trend was
  fitted to the hours a template occurred in, laid side by side, so the quiet
  hours between and after did not count: six scattered failures of a backup
  job, the last hour busiest, read as +27 %/h for two days after the cause
  was fixed. Quiet hours now count as zero from the template's first hour to
  the current one, and a template is rising only while it was logged in the
  current or the previous hour.
-- Ping checks could stop for good. A ping child process the event loop never
  reaped kept `run_ping_checks` waiting forever, and with one instance
  allowed every later run was skipped: no host got a result until the
  backend restarted (2026-10-29 for 2.5 days, again on 2026-11-18). A ping
  process now gets its reply timeout plus three seconds; after that it is
  killed, reaped and counted as a failed check, with a warning in the log.
- "Log volume anomaly" fired on ordinary bursts. The rule took ten minutes of
  syslog, multiplied by six and compared that with the learned hourly mean,
  so cron.daily, apt or an SSH session became a sixfold hourly rate. It now
  counts the last hour, and needs at least 2.5x the mean even where the
  learned spread is tiny. Replayed on one instance's last three days, 25 of
  30 incidents would not have opened.
 First-run setup page: it works without internet access and matches the
  current design. The page loaded Tailwind from a CDN at runtime and used
  classes that were defined nowhere, so on an offline or air-gapped install
  the first screen was unstyled; it also still showed the old logo and
  colours. It is now one self-contained page (inline CSS, the Puls-N mark,
  dark and light, system fonts) that requests nothing from the network. The
  form is unchanged. The backend's Content-Security-Policy no longer allows
  `https://cdn.tailwindcss.com` as a script source.
- Traffic: the total no longer adds up every interface. A download passes
  the gateway, several switch ports and the host, and the page showed the
  sum of all of them (5 Gbit/s for a 2 Gbit/s backup). The total is now the
  Internet link of a UniFi gateway, or else the combined traffic of virtual
  machines and containers, or else of hosts with an agent, and the page
  says which. `/api/bandwidth` carries `total_basis`,
  `/api/bandwidth/history` `basis`.
- Traffic: agents and Proxmox guests are recorded again. The agent's
  interface list was read in the format of its Python predecessor, and
  Proxmox guests under keys the snapshot never had; neither ever reached
  the traffic data.
- Dashboard, Internet card: a result measured at the gateway is flagged as
  old after 48 hours, not after three. Gateways test once a day, so every
  one of their results was shown dimmed with "Last test ... ago".
- UniFi: the gateway's speed tests are read again. Current Network
  versions answer the old report with an empty list; the results are now
  taken from the v2 API when it does.
- Dashboard, Internet card: it says where the speed was measured. A recent
  result of the gateway is shown in preference to a test run on the
  Nodeglow host, which measures through that host's own network link too
  (931 Mbit/s on a 10 Gbit/s line behind a 1 Gbit/s card); the other result
  is listed next to it, and a note explains a host result that is limited
  by its link. `/api/v2/dashboard` carries `measured_at`, `other` and
  `limit` in the Internet section.
- Heartbeat: the external monitor is set up under Settings, System
  ("External monitor"): the check URL, or running without one, and a test
  request. Stored encrypted, never shown again; it wins over
  `NODEGLOW_HEARTBEAT_URL`, which keeps working. The warning incident now
  points there instead of at a file on the server.
- Heartbeat: an installation without an external monitor says so. With
  `NODEGLOW_HEARTBEAT_URL` unset there is a warning incident and a line
  "External monitor" on the System status page; `off` accepts it. Five
  failed requests in a row are a critical incident. The error text and the
  log line no longer contain the check URL.
- Backups: a job is no longer "overdue" because its source cannot be read.
  With the integration down nobody knows whether a backup ran; jobs that
  were on schedule at the last reading now say "not checked" with the
  reason, and one incident per source says so ("Backups of ... cannot be
  checked") instead of one "overdue" per job. Jobs already overdue at the
  last reading stay overdue. `/api/backups/compliance` lists them under
  `unverified`.
- Traffic: an agent's `total` counts the host's own network cards only.
  The agent adds up every interface but loopback; on a Docker host that is
  the card, the bridge and each container's end of it, and the total was a
  multiple of the real traffic.
- Agent: `quinn-udp` 0.5.14 -> 0.5.16 (RUSTSEC-2026-0538, a receive loop
  that can spin after a truncated datagram). Lock file only.
- Proxmox backups: a cluster watched by two integrations (one collecting,
  one standing by) no longer has two backup jobs per guest. The jobs of the
  standby were never updated and read as overdue although the backup ran
  every night. Existing duplicates are folded into one on the next
  collection, their history included.
- Proxmox backups: the job of a guest that was deleted is removed instead of
  staying overdue for ever. Only when every node of the cluster is online.
- "Template diversity spike" no longer fires on every agent host after a
  release. An agent that updates itself logs a dozen lines it has not sent
  in the past week (update found, verified, applied, unit stopped and
  started); the agent's own log and the systemd lines about its unit no
  longer count as new templates.
- Log lines with terminal colour codes are grouped into templates like any
  other. The codes sat directly in front of the timestamp, which was then not
  recognised, so every such line became a template of its own (the Nodeglow
  agent's log among them). Templates of coloured lines are learned afresh
  once.
- A sign-in while the backend is down or restarting said "Invalid username
  or password". It now says the server is not responding.
- Resolving an incident by hand sends the resolve notification. Before, an
  on-call channel kept its alert open after the incident was closed.
- Prometheus: a rule whose label set has no series yet (an error counter
  before the first error) no longer warns "matches no series"; only a
  metric that is missing altogether does. Found against a live exporter.
- Synology: a failed API call no longer puts the session id into the error
  text and the log.
- The DNS job deleted manually added hosts whose address another host also
  has, every 30 minutes and without a trace, and renamed hosts to their
  reverse-DNS name even when the user had named them. It now merges only
  what the scanner found, and keeps a given name.
- Certificate expiry was only read for hosts whose sole check is HTTPS.
- The heartbeat's database check raised a NameError and always answered
  "down", so the heartbeat would never have been sent.
- Incidents resolved as "back online" while the host was still down
  (`host_down_syslog` looked for fresh syslog errors, which a dead host does
  not send), and `upstream_failure` and `disk_space` were resolved a minute
  after every time they were raised. Each rule now resolves on its own
  condition, and a rule without one is left open.
- Two open incidents for one key no longer make the rule fail on every cycle.
- Backups page: the summary tiles showed dashes, "Needs attention" never
  appeared and no job was marked overdue, because the page read fields the
  API did not send. Every daily job showed "Warning" in the hours before its
  next run.
- Traffic page: the chart and the interface list stayed empty although data
  existed (the page took the response envelope for the list), and "0
  reporting" came from timestamps without a time zone.
- "Add agent" crashed the Agents page: the dialog read an enrollment key the
  server no longer sends. It now creates a per-install token (valid 24 hours,
  7 or 30 days), shows the finished command once, and says when the new agent
  has reported in. The install commands on the first-run welcome had no token
  and were answered with 401.
- Self-check incidents no longer swallow each other. Every self-check problem
  shared one dedup key, so while one incident was open or acknowledged (say
  "syslog stale"), a second problem ("ping_checks not completing") only became
  an event on it: no incident, no notification. Each problem now has its own
  incident; incidents under the old key are closed and reopened under the new.
- One host whose check cannot run (a hostname that is not a valid name, a
  malformed check type) no longer stops the ping cycle for every host of the
  tenant. That host is recorded as failed with the reason; the rest are
  checked and written as usual.
- SMTP connections have a 15 second timeout. A mail server that accepted the
  connection and then went silent held the notifying job indefinitely.
- A webhook or Discord URL refused by the address guard is logged as a failed
  notification, not as sent.
- The Topology page showed degraded and warning hosts as OK, because it read
  the old up/down status instead of the host state the rest of the app uses.
  It now counts them under "Warning" and includes them in "Problems".
- "Root cause" on the log patterns page always answered "Not found" (wrong
  API path).
- "Log volume anomaly" no longer flaps on hosts at their normal volume. The
  volume baseline and the template diversity shared one sample counter, so a
  host's first real hour was folded in at a fifth of its weight and its
  baseline sat far below the real rate (a host steady at 570/hr alerted
  against "112/hr ± 224"). Each now counts its own samples
  (`template_sample_count`, migration 050). The migration starts the volume
  baselines of host-keyed sources over; volume detection for them resumes
  after three days.
- "Template diversity spike" no longer fires on a busy hour of templates the
  host sends anyway (hourly cron, apt, a batch job). Only templates the host
  has not sent in the past week count towards the spike, and the incident says
  how many there were. Docker veth names (`veth74c2188`) are masked in
  templates, so a container restart no longer mints a fresh set of templates
  on every guest that shares the node's kernel log.
- The syslog TCP listener no longer closes a connection after 60 seconds
  without a message. rsyslog and syslog-ng keep one persistent connection and
  only notice the close on their next send, which failed ("omfwd: remote
  server ... seems to have closed connection", thousands a day per quiet
  host), lost that message and forwarded the error back as new noise.
  Connections now stay open (TCP keepalive frees the slots of senders that
  vanished); `NODEGLOW_SYSLOG_TCP_IDLE_TIMEOUT` restores an idle limit.
- Log volume baselines are learned per host (`host:<id>`) when a message has
  one, like the template diversity, instead of per sender address. Agents
  deliver through the frontend container, so every agent host shared one
  Docker address and their summed volume raised "Log volume anomaly" on a
  `172.18.0.x` source, flapping open and resolved around its threshold.
- Incidents resolved after ten quiet minutes no longer all say "error rate
  returned to normal": log anomalies, predictions, fleet patterns, severity
  trends, content anomalies and alert rules each name their own reason.
- Agent logs of hosts configured by FQDN (`ipam.example.com`) while the agent
  reports its short name (`ipam`) had no host. The syslog host cache now also
  knows a host by the first label of its name, unless two hosts share it.
- Template diversity is learned and checked per host instead of per source
  address. Agent logs arrive through the frontend container, so all agent
  hosts shared its address — which moved with every Docker restart and raised
  "Template diversity spike" incidents for a container IP. Incidents now name
  the host.
- Every integration showed as "Stale" and the catalogue as "no data": the
  integration endpoints sent snapshot times without a time zone, which browsers
  read as local time, so each snapshot looked an hour (summer: two) old. They
  now send UTC with `Z`.
- All API timestamps are UTC with `Z` (incidents, agents, hosts, API keys,
  users, syslog, SNMP, notifications, digest, ...). Several pages read the bare
  values as local time and were an hour off. A test refuses new bare
  `.isoformat()` calls in routers.
- UniFi counted wired clients once per device on the path (gateway and every
  switch); the client totals now come from the controller's client list.
- UniFi NAS: a RAID without a reported state (UniFi OS 6) showed as down, and
  an empty drive bay counted as a disk error. A RAID volume now takes name and
  health from its storage pool (matched by size) and is no longer shown twice;
  an empty bay shows as "Empty" and does not count as a disk.
- Cloudflare analytics come from the GraphQL Analytics API (24 h, hourly
  groups); the REST dashboard endpoint was retired by Cloudflare and had been
  shown as 0 requests. When analytics are unavailable the values are empty
  and a warning is logged. The SSL/TLS mode is read from the zone setting
  (was always "unknown"). Blocked threats no longer count as an alert.
- Swisscom Internet-Box listed its telephony accounts as connected devices.
- Parts an integration could not fetch are named on its page ("Not available
  in the last collection") instead of showing as empty, and logged as a
  warning: Cloudflare firewall events (now from the GraphQL API; the REST
  endpoint answers 404 and the events had always been empty), Proxmox tasks
  and backup storages (an unreadable storage list showed "No backup" for every
  guest), Portainer containers per environment, UniFi events and speedtest.
- UniFi gateway speedtest: "latest" was the oldest result (the controller
  ignored the sort order), and an all-zero run next to every real one drew a
  dip to 0 into the chart. Results are sorted newest first and empty runs
  dropped; the page shows the age of the last test and says when there is no
  newer result.
- Speedtest: `server_name` is now the server's operator and `server_location`
  its city and country; both parsers had them the other way round. Migration
  049 swaps the two fields in stored speedtest snapshots. phpIPAM showed 1970
  as "last seen" for addresses never seen.

### Security
- Agent SSH deploys: russh 0.67.1. A deploy target can no longer grow the
  agent's memory by opening channels towards it (GHSA-m769-ww2m-fh88), and a
  host key that changes during a re-key is now refused instead of accepted
  (GHSA-2g9f-8rqf-xc75). The pinned host key check, the key exchange list and
  the timeouts are unchanged.
- Updater image: docker CLI 29.10.2, Compose v5.8.1, buildx v0.39.1 and
  cosign v3.1.7 replace older builds that carried 41 fixable high advisories
  in the Go standard library (crypto/x509, crypto/tls, net/http) and in Go
  modules (containerd, klauspost/compress, golang.org/x/net). pip, which the
  updater never used, is removed together with the old setuptools it vendored
  (1 high advisory). Compose, buildx and cosign are now built from source in
  the updater image with Go 1.27.5 and patched golang.org/x/net and
  moby/go-archive, instead of the upstream binaries built with Go 1.27.3/1.27.4:
  this removes the remaining 19 high advisories, and the image scans clean.
  Building the updater locally (git mode) takes a few minutes longer.
- Updater image: the docker CLI download is checked against a pinned SHA-256
  per architecture, and the build fails on a mismatch. The image now fetches
  the CLI-only archive (11 MB) instead of the full engine bundle (75 MB). The
  Python and Go base images are pinned by digest as well as by tag, so a
  re-pushed tag cannot change what a release bundles. CI also builds the
  updater image natively for arm64.
- Frontend image: the runtime stage now applies Alpine package updates
  (busybox 1.38.0-r13) and no longer ships npm, npx, corepack or yarn, which
  carried one critical and many high advisories in their own dependencies
  (cross-spawn, tar and others). Nodeglow never ran them; the image now scans
  clean and passes the release Trivy gate again.
- Dependency advisories of 2026-12-09, lockfiles only. Frontend: DOMPurify
  3.5.1 through isomorphic-dompurify 4.10.0 (GHSA-qm7q-q8h9-jg8q,
  GHSA-hrxw-jjj6-2g2j, SAFE_FOR_TEMPLATES bypass), cross-spawn and minimatch
  in the build tooling. Agent: serde_json 1.0.157 (RUSTSEC-2026-0649, -0650,
  -0659) and curve25519-dalek 5.1.0 (RUSTSEC-2026-0620).
- The audit log is append-only for the application. On an installation with
  its own app database user (`POSTGRES_APP_USER`, the default of
  `install.sh`), the app role can add and read audit entries but no longer
  change or delete them. The tenant purge removes a tenant's entries over
  the owner connection. Installations with a single database user are
  unchanged: there the app owns the table.
- The audit log records what it left out: users created, deleted and
  changed in role, passwords reset or changed, API keys and agent install
  tokens created and revoked, credentials created, changed and deleted,
  updates started, and failed sign-ins (with the name as typed, never the
  password). None of these wrote an entry before.
- The first-run setup asks for a setup token (`NODEGLOW_SETUP_TOKEN`, printed
  by `install.sh`; otherwise generated, logged and stored in
  `/data/setup-token`). Before, whoever reached the port first could create
  the admin account. The setup page now also shows why a submission was
  refused.
- Address guard at check time. A host on a loopback, link-local or cloud
  metadata address is not checked at all, whatever its check type, and HTTP
  checks connect through the guarded transport. Hosts added by the subnet
  scanner are validated like hosts added by hand. Before, a host could reach
  the scheduler on a path that skipped validation (scanner import, bulk
  edit), and an HTTP check with a keyword then read such an address.
- The agent installers write `config.json`, which holds the agent's token,
  readable by root only (Linux) and by SYSTEM and Administrators only
  (Windows). It used to be world-readable.
- CSV exports keep cells that start with `=`, `+`, `-` or `@` as text. A
  hostname or syslog message, which any device on the network can set, could
  otherwise run as a formula when the export is opened in a spreadsheet.
- Dependency updates for new advisories. Frontend: Next.js 15.5.29
  (GHSA-2464-fhr4-w9xw, remote code execution in the Image Optimization API
  with SVG files; GHSA-p3m5-59mp-jv5r), DOMPurify 3.4.17 and undici 8.12.4.
  Agent: quinn-proto 0.11.19, rustls 0.23.46, rustls-webpki 0.103.16 and
  webpki-roots 1.0.12 (RUSTSEC-2026-0338 to -0342, -0346 to -0349, -0381,
  -0382). Backend: OpenTelemetry 1.45.2 / 0.66b2 (CVE-2026-114603). The
  backend image now applies pending Debian security updates at build time,
  which brings in the fixed zlib1g (CVE-2026-76844, CVE-2026-85091).

## [2.0.0] - 2026-10-11

### Added
- Multi-tenancy foundation (single tenant for now, nothing to configure):
  tenants, providers and sites; `tenant_id` on every tenant-owned table and
  every ClickHouse row; a fail-closed tenant filter on all database access;
  tenant memberships as the source of roles; per-tenant settings, caches,
  WebSocket/SSE fan-out and notifications; per-tenant fair scheduling of the
  check jobs. See docs/specs/2026-10-10-multi-tenancy-design.md.
- A gating tenant-isolation test suite that walks every API route and every
  tenant job with two tenants (SQLite and PostgreSQL with RLS on); new routes
  must be classified there.
- linux/arm64 release images are back: every image is a multi-arch manifest
  list (linux/amd64 + linux/arm64), built per platform on native GitHub
  runners instead of QEMU. Signatures and attestations cover the manifest
  list. The attached offline bundle stays amd64; build an arm64 one with
  `scripts/make-offline-bundle.sh --platform linux/arm64`.
- PostgreSQL row-level security as the second tenant-isolation layer
  (`NODEGLOW_RLS`), with a separate app database user (`POSTGRES_APP_USER`,
  `POSTGRES_APP_PASSWORD`). New installs from `install.sh` get both; existing
  installs are unchanged until switched (docs/OPERATIONS.md, "Row-level
  security"). Migrations run on the owner connection (`DATABASE_OWNER_URL`,
  alias `MIGRATION_DATABASE_URL`, default `DATABASE_URL`).

### Changed
- **Ping history retention now takes effect.** "Ping history (days)" was
  stored but ignored: ClickHouse kept every ping result for its fixed 30-day
  TTL. The nightly cleanup now deletes a tenant's ping results older than the
  configured value. Installs that set a value below 30 lose the older ping
  history at the first cleanup after the upgrade; the default (30) changes
  nothing. Values above 30 cannot be honoured (the table keeps 30 days) and
  the setting is now limited to 1-30.
- ClickHouse tables carry a tenant id (multi-tenancy). Existing rows belong to
  the default tenant; a background job rebuilds each table once so the tenant
  leads its sort key (needs free disk of about twice the table's size; the
  old copy is kept for 24 h).
- Frontend build tooling moved to Tailwind CSS 4 (CSS-first `@theme` in
  `frontend/src/app/globals.css` instead of `tailwind.config.ts`, PostCSS via
  `@tailwindcss/postcss`). The UI looks the same (pixel-compared in dark and
  light at desktop and phone width). This clears the remaining `npm audit`
  findings of the dev toolchain (braces, micromatch, postcss-selector-parser
  via Tailwind 3; braces via `@next/eslint-plugin-next`'s fast-glob, now
  overridden with tinyglobby), and CI now fails on high findings in build
  tooling too.
- If you override `DATABASE_URL` (e.g. in docker-compose.override.yml) **and**
  enable a separate app user, also set `DATABASE_OWNER_URL`; otherwise the
  migrations would target the bundled `db`. The backend logs an error when
  the two URLs name different databases.

### Fixed
- Syslog lost its host mapping and allowlist after the tenancy schema
  upgrade (2026-10-11 hotfix).
- Backup/restore routes are installation-operator only; previously any tenant
  admin could export or replace the whole installation.
- System status listed expiring certificates of other tenants; host parents,
  alert-rule sources and SNMP credentials could reference another tenant's
  objects; twelve routes accepted foreign ids.
- Backup restore on PostgreSQL (sequence reset and timestamp handling).
- PostgreSQL: backup export skipped every table after the dropped legacy
  table `ping_results`, a restore of such an export failed, and
  `/api/system/status` lost its later sections for the same reason.

## [2.0.0-rc.6] - 2026-10-11

### Changed
- Release images are published for linux/amd64 only for now; the arm64
  frontend build under QEMU exceeded the 6 h job limit. arm64 will return with
  native arm runners.

## [2.0.0-rc.5] - 2026-10-10

### Fixed
- Release workflow: pin cosign-installer v4.1.2 (the action has no `v4` tag).

## [2.0.0-rc.4] - 2026-10-10

### Fixed
- Release workflow: cosign-installer v4 (v3 cannot install cosign 3).

## [2.0.0-rc.3] - 2026-10-10

### Changed
- Releases are signed with cosign 3.1.3; `SHA256SUMS` is verified with
  `cosign verify-blob --bundle SHA256SUMS.sigstore.json` (separate `.sig`/`.pem`
  files are no longer published).

### Fixed
- Updater image: cosign 3.1.3 (grpc-go CVE-2026-33186 in cosign 2.x).

## [2.0.0-rc.2] - 2026-10-10

### Fixed
- Updater image: cosign 2.6.5, Docker CLI 29.8.1 and Compose 5.5.1 replace
  binaries built with an outdated Go toolchain (Go stdlib crypto/tls
  CVE-2025-68121, grpc-go CVE-2026-33186) that failed the release Trivy gate.

## [2.0.0-rc.1] - 2026-10-10

### Added

- **Release pipeline.** Tagged releases build signed, multi-arch images
  (`ghcr.io/jubacch/nodeglow-backend`, `-backend-community`, `-frontend`,
  `-updater`) with SBOM and provenance, a Trivy gate on critical findings, and
  a GitHub Release with agent binaries, `install.sh`, `docker-compose.release.yml`,
  signed checksums and an offline bundle for air-gapped installations.
- **Installer.** `install.sh` installs or upgrades a release installation
  (online or `--offline BUNDLE`), generates `.env` with fresh secrets and
  verifies checksums and, with cosign installed, signatures.
- **Image-based updates.** With `NODEGLOW_UPDATE_MODE=image` the updater
  installs published releases: cosign verification (fail closed), pre-update
  dump, pull, migrate, restart. Git-based installs keep building from source.
- **Enterprise license keys.** Offline-verified Ed25519 license keys for the
  `ee/` features (no phone-home), installed under Settings → License or via
  `NODEGLOW_LICENSE`, with a 14-day grace period and an admin banner. Without
  a key the enterprise features stay inactive and the core works unchanged.
  `GET /api/v2/features` reports edition, installed and licensed features.
- **E3 redesign.** New design system with light, dark and system theme, app
  shell (icon rail, top bar, section sub-navigation, mobile tab bar, command
  palette) and every page migrated to it: hosts, incidents, alert rules,
  maintenance, logs, integrations, agents, topology, settings and more. Some
  pages were renamed (Logs, Log overview, Log patterns, Traffic, Weekly
  report, Discovery, Agents & Probes).
- **Dashboard v2.** The Overview route shows the new E3 dashboard on
  `/api/v2/dashboard` and `/api/v2/summary`, plus a change feed (`/changes`,
  `/api/v2/changes`) and the last dashboard visit per user
  (`/api/v2/me/seen`).
- **Remote probes:** agents can run the checks for hosts the server cannot
  reach; hosts behind a silent probe are `unknown`.
- **Incident API:** filters for status, severity, rule, host, time range and
  sort order, paging with an optional `{items, total, limit, offset, has_more}`
  envelope (`envelope=true`; the bare list stays the default, total in
  `X-Total-Count`), and the affected hosts of each incident (`host_ids`,
  `hosts`).
- **Bulk host edit** (`PATCH /api/v1/hosts/bulk`) and the probe toggle on the
  agents page now actually work and persist.
- The syslog live tail filters "severity N or worse", like the list; the SNMP
  page shows port, credential and last poll state.
- **Notification channels:** Microsoft Teams, Slack and ntfy, with settings,
  test button and rule-editor support.
- **Maintenance windows**, one-off and recurring, with a badge on affected
  hosts.
- **HTTP(S) checks** with status, keyword, method, path and redirect options,
  and recorded failure reasons.
- **Agent watched services:** the agent reports the state of configured
  services on every heartbeat; failures raise incidents. Editable on the agent
  detail page.
- **AI features are opt-in**, with a choice of provider, redaction of personal
  data and secrets before anything reaches a provider, and a settings tab with
  connection test.
- Daily scheduled Postgres backups and a key fingerprint for escrowing
  `SECRET_KEY`; structured logging with request IDs.

### Changed

- **Open core.** The core is licensed under AGPL-3.0-only; high availability
  and the AI features (Glow, postmortems, daily summary) moved to `ee/` under
  the Nodeglow Enterprise License, loaded as a plugin. The UI shows enterprise
  features only where they are installed. See [LICENSING.md](LICENSING.md).
- **Unified host state:** one probe-aware host state (`up`, `degraded`,
  `warning`, `down`, `unknown`, `maintenance`, `disabled`) for lists,
  dashboard, badges and topology, exposed as `state`, `state_reason` and
  `observed_at` on every host endpoint. The legacy `status` field is derived
  from it, so a host behind a silent probe now reads `unknown` instead of
  `online`.
- Frontend on Next 15.5 and React 19, image and CI on Node 22.
- **Fonts are self-hosted** (Sora, Inter Tight, JetBrains Mono via
  `@fontsource-variable`): the frontend build and the UI need no access to
  Google Fonts, which also makes air-gapped builds possible.
- Dependency majors: lucide-react 1, framer-motion 14, vitest 5,
  @types/node 22. clickhouse-connect stays on 0.8 (1.x needs the aiohttp
  extra for its async client and is not yet tested against a real ClickHouse).

### Removed

- The 3D "gravity well" dashboard view and with it three.js and
  `@react-three/*`; the old sidebar layout, the glass-card components and the
  previous dashboard widgets.
- Many performance fixes: concurrent integration collection, bulk ping job,
  cheaper syslog inserts and queries, ClickHouse-side aggregation for trend and
  anomaly passes.

### Fixed

- **Security:** CSRF token required for cookie-authenticated `/api/v1`
  mutations; Telegram, Discord and webhook secrets encrypted and write-only;
  SSRF guards for webhooks, notification channels, host targets created
  through the API and AI provider URLs; JSON backup export encrypted with an admin
  passphrase; an install token could hijack an enrolled agent; LDAP sent
  passwords over unverified TLS and could take over local accounts; alert rules
  were reachable without login; integration credentials could be redirected to
  another server; changing a password requires the current one; five wrong
  passwords no longer lock the admin out from every browser.
- Updates no longer recreate the backend on an empty `/opt/repo/data`; the
  sidecar finds the database without a hard-coded container name.
- Password hashing survives bcrypt 5's 72-byte limit.

[Unreleased]: https://github.com/jubacCH/Nodeglow/compare/v2.1.0-rc.1...HEAD
[2.1.0-rc.1]: https://github.com/jubacCH/Nodeglow/compare/v2.0.0...v2.1.0-rc.1
[2.0.0]: https://github.com/jubacCH/Nodeglow/compare/v2.0.0-rc.6...v2.0.0
[2.0.0-rc.6]: https://github.com/jubacCH/Nodeglow/compare/v2.0.0-rc.5...v2.0.0-rc.6
[2.0.0-rc.5]: https://github.com/jubacCH/Nodeglow/compare/v2.0.0-rc.4...v2.0.0-rc.5
[2.0.0-rc.4]: https://github.com/jubacCH/Nodeglow/compare/v2.0.0-rc.3...v2.0.0-rc.4
[2.0.0-rc.3]: https://github.com/jubacCH/Nodeglow/compare/v2.0.0-rc.2...v2.0.0-rc.3
[2.0.0-rc.2]: https://github.com/jubacCH/Nodeglow/compare/v2.0.0-rc.1...v2.0.0-rc.2
[2.0.0-rc.1]: https://github.com/jubacCH/Nodeglow/releases/tag/v2.0.0-rc.1
