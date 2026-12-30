"""Proxmox VE integration – cluster health, node metrics, VM/LXC status."""
from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import logging
import re
from collections import OrderedDict
from urllib.parse import urlsplit
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx

from utils.net_safety import safe_async_client

logger = logging.getLogger(__name__)

from integrations._base import Alert, BaseIntegration, CollectorResult, ConfigField, Threshold, backend_only


# ── API Client ────────────────────────────────────────────────────────────────


_NET_IP_RE = re.compile(r"\bip=([0-9]{1,3}(?:\.[0-9]{1,3}){3})/")


def extract_ipv4(net_config: str | None) -> str | None:
    """Pull the static IPv4 out of a Proxmox netN line.

    Reads e.g. "name=eth0,bridge=vmbr0,ip=192.0.2.70/24,..." -> "192.0.2.70".
    Returns None for DHCP or anything unparseable, leaving the caller to fall
    back to the hostname.
    """
    if not net_config:
        return None
    match = _NET_IP_RE.search(net_config)
    return match.group(1) if match else None


def node_address(value) -> str | None:
    """``value`` if it is an address a ping can reach a node at, else None.

    Only a literal: a name is what the host already carries, and whether it
    resolves from here is exactly what is in doubt. Loopback, unspecified and
    link-local addresses say nothing about where the node is from here.
    """
    try:
        ip = ipaddress.ip_address(str(value or "").strip().strip("[]"))
    except ValueError:
        return None
    if ip.is_loopback or ip.is_unspecified or ip.is_link_local or ip.is_multicast:
        return None
    return str(ip)


def url_address(url) -> str | None:
    """The host of an integration URL, if it is a usable IP literal."""
    try:
        return node_address(urlsplit(str(url or "").strip()).hostname)
    except ValueError:
        return None


# ── Backup task logs ──────────────────────────────────────────────────────────

_BK_BEGIN = re.compile(r"^INFO: Starting Backup of VM (\d+) ")
_BK_TIME = re.compile(r"^INFO: Backup started at (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)")
_BK_SIZE = re.compile(r"^INFO: archive file size: ([\d.]+) ?([KMGT]?i?B)")
_BK_DONE = re.compile(r"^INFO: Finished Backup of VM (\d+) \((\d+):(\d\d):(\d\d)\)")
_BK_FAIL = re.compile(r"^ERROR: Backup of VM (\d+) failed - (.*)")
_UNITS = {"B": 0, "K": 1, "M": 2, "G": 3, "T": 4}

# Only the newest multi-guest runs of a node are read. A log of this many
# lines is cut off, so nothing may be concluded from what is missing in it.
BACKUP_LOGS_PER_NODE = 5
BACKUP_LOG_LINES = 50_000

HIDDEN_FROM_TOKEN = "(hidden from this API token)"

# A finished task's log never changes: (API base, credential, upid) -> parsed
# runs. Keyed by the credential, not only by the address: two integrations
# pointing at the same Proxmox with different tokens (another tenant's, say)
# each read a log with their own token, so none gets a log only another token
# was allowed to read. Whoever holds the same token may read the same logs.
_backup_log_cache: OrderedDict[tuple[str, str, str], list[dict]] = OrderedDict()
_BACKUP_LOG_CACHE_MAX = 500


def _node_clock(info: dict):
    """tzinfo of a node from ``/nodes/{node}/time``.

    The named zone, so a run before a clock change is converted correctly;
    the current offset when the name is not known here.
    """
    try:
        return ZoneInfo(info["timezone"])
    except Exception:  # noqa: BLE001 — missing or unknown zone name
        return timezone(timedelta(seconds=int(info["localtime"]) - int(info["time"])))


def parse_backup_log(lines: list[str], tz, *, complete: bool = True) -> list[dict]:
    """Runs per guest from the log of a finished vzdump task.

    The start time equals the one in the archive's file name, so a run found
    here and its file are recognised as the same backup. A guest that was
    started but neither finished nor failed was interrupted; with
    ``complete=False`` (log cut off) it is left out instead.
    """
    runs: list[dict] = []
    cur: dict | None = None

    def close(status: str, error: str | None = None, duration: int | None = None) -> None:
        nonlocal cur
        if cur and cur["start"]:
            runs.append({**cur, "status": status, "error": error, "duration_sec": duration})
        cur = None

    for line in lines:
        if m := _BK_BEGIN.match(line):
            close("failed", "interrupted")
            cur = {"vmid": int(m[1]), "start": None, "size_bytes": None}
        elif cur is None:
            continue
        elif m := _BK_TIME.match(line):
            local = datetime.strptime(m[1], "%Y-%m-%d %H:%M:%S").replace(tzinfo=tz)
            cur["start"] = local.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        elif m := _BK_SIZE.match(line):
            cur["size_bytes"] = int(float(m[1]) * 1024 ** _UNITS[m[2][0]])
        elif (m := _BK_DONE.match(line)) and int(m[1]) == cur["vmid"]:
            close("ok", duration=int(m[2]) * 3600 + int(m[3]) * 60 + int(m[4]))
        elif (m := _BK_FAIL.match(line)) and int(m[1]) == cur["vmid"]:
            close("failed", m[2].strip()[:500] or "failed")
    if complete:
        close("failed", "interrupted")
    return runs


# Name of a standalone node's "cluster": the same on every standalone node, so
# it must never group configs (each would be another one's standby).
DEFAULT_CLUSTER_NAME = "Proxmox Cluster"


_PERMISSION = re.compile(r"Permission check failed \(([^,()]+), ([\w.]+)\)")


def _forbidden_text(path: str, reason: str) -> str:
    """A refused request, with the privilege Proxmox names in its answer."""
    m = _PERMISSION.search(reason)
    lacks = f"{m[2]} on {m[1]}" if m else (reason or "HTTP 403")
    return (f"The API token may not read {path} (lacks {lacks}). The PVEAuditor role on / "
            "is enough; with privilege separation, give the role to the token as well as its user")


def _check(resp, path: str) -> None:
    """Raise with a message that names the cause and holds no secret."""
    if resp.status_code < 400:
        return
    reason = (resp.reason_phrase or "").strip()
    if resp.status_code == 403 and not reason.startswith("Permission check failed"):
        try:
            body = resp.json()
            if isinstance(body, dict):
                reason = str(body.get("message") or reason).strip()
        except ValueError:
            pass
    if resp.status_code == 401:
        raise ValueError("Proxmox rejected the API token (HTTP 401): check the token ID "
                         "(user@realm!tokenname) and the secret")
    if resp.status_code == 403:
        raise ValueError(_forbidden_text(path, reason))
    raise ValueError(f"Proxmox request {path} failed (HTTP {resp.status_code}"
                     + (f": {reason})" if reason else ")"))


class ProxmoxAPI:
    """Thin async client for the Proxmox REST API."""

    def __init__(self, host: str, token_id: str, token_secret: str, verify_ssl: bool = True):
        self.base = host.rstrip("/")
        # Names the credential in the cache key without keeping it there.
        self._credential = hashlib.sha256(f"{token_id}={token_secret}".encode()).hexdigest()
        self._headers = {"Authorization": f"PVEAPIToken={token_id}={token_secret}"}
        self._verify_ssl = verify_ssl
        # Parts of the last fetch that could not be read (shown as such, not as empty).
        self.unavailable: set[str] = set()

    def _transport_error(self, exc: httpx.TransportError, timeout: float) -> Exception:
        """A stopped node fails with httpx errors that carry no message."""
        if str(exc):
            return exc
        if isinstance(exc, httpx.TimeoutException):
            return ValueError(f"Proxmox at {self.base} timed out after {timeout:g} s ({type(exc).__name__})")
        return ValueError(f"Connection to Proxmox at {self.base} failed ({type(exc).__name__})")

    async def get(self, path: str) -> list | dict:
        url = f"{self.base}/api2/json{path}"
        async with safe_async_client(verify=self._verify_ssl, timeout=10.0) as client:
            try:
                resp = await client.get(url, headers=self._headers)
            except httpx.TransportError as exc:
                raise self._transport_error(exc, 10.0) from exc
            _check(resp, path.split("?")[0])
            return resp.json().get("data", [])

    async def post(self, path: str, data: dict | None = None) -> dict:
        url = f"{self.base}/api2/json{path}"
        async with safe_async_client(verify=self._verify_ssl, timeout=30.0) as client:
            try:
                resp = await client.post(url, headers=self._headers, data=data or {})
            except httpx.TransportError as exc:
                raise self._transport_error(exc, 30.0) from exc
            _check(resp, path)
            return resp.json().get("data", {})

    async def cluster_status(self) -> list[dict]:
        return await self.get("/cluster/status")

    async def cluster_resources(self) -> list[dict]:
        return await self.get("/cluster/resources")

    async def vm_config(self, node: str, vmid: int) -> dict:
        try:
            return await self.get(f"/nodes/{node}/qemu/{vmid}/config")
        except Exception as exc:
            logger.debug("Failed to fetch VM config node=%s vmid=%d: %s", node, vmid, exc)
            return {}

    async def lxc_config(self, node: str, ctid: int) -> dict:
        try:
            return await self.get(f"/nodes/{node}/lxc/{ctid}/config")
        except Exception as exc:
            logger.debug("Failed to fetch LXC config node=%s ctid=%d: %s", node, ctid, exc)
            return {}

    async def fetch_guest_network(self, guests: list[dict]) -> dict[int, dict]:
        """Static IPv4 and MAC per guest, read from its config.

        Only containers are consulted: their config carries the address directly.
        A VM would need the guest agent, which is often absent, so those keep
        falling back to the hostname.

        Discovery needs the address because a guest name only pings correctly
        where internal names resolve internally. Without split-horizon DNS the
        name resolves to the site's public IP, the check fails on NAT hairpin,
        and a perfectly healthy host reads as down.
        """
        containers = [g for g in guests if g.get("type") != "VM"]
        if not containers:
            return {}

        _mac_re = re.compile(r"([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})", re.I)

        async def _one(g):
            vmid = g.get("id") or g.get("vmid")
            node = g.get("node", "")
            mac = ip = None
            try:
                cfg = await self.lxc_config(node, vmid)
                for key in sorted(cfg.keys()):
                    if not key.startswith("net"):
                        continue
                    val = str(cfg[key])
                    if mac is None:
                        m = _mac_re.search(val)
                        if m:
                            mac = m.group(1).upper()
                    if ip is None:
                        ip = extract_ipv4(val)
                    if mac and ip:
                        break
            except Exception:  # noqa: BLE001 — one bad guest must not stop the rest
                pass
            return vmid, {"mac": mac, "ip": ip}

        results = await asyncio.gather(*[_one(g) for g in containers])
        return {vmid: info for vmid, info in results if info.get("mac") or info.get("ip")}

    async def _unused_fetch_guest_macs(self, guests: list[dict]) -> dict[int, str]:
        _mac_re = re.compile(r"([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})", re.I)

        async def _one(g):
            vmid = g.get("id") or g.get("vmid")
            node = g.get("node", "")
            gtype = g.get("type", "VM")
            try:
                cfg = await (self.vm_config(node, vmid) if gtype == "VM"
                             else self.lxc_config(node, vmid))
                for key in sorted(cfg.keys()):
                    if not key.startswith("net"):
                        continue
                    val = str(cfg[key])
                    m = _mac_re.search(val)
                    if m:
                        return vmid, m.group(1).upper()
            except Exception:
                logger.debug("MAC lookup failed for %s %s/%s", gtype, node, vmid, exc_info=True)
            return vmid, None

        results = await asyncio.gather(*[_one(g) for g in guests])
        return {vmid: mac for vmid, mac in results if mac}

    async def cluster_tasks(self) -> list[dict]:
        """Fetch recent cluster-wide tasks."""
        try:
            return await self.get("/cluster/tasks")
        except Exception as exc:
            logger.warning("Failed to fetch cluster tasks: %s", exc)
            self.unavailable.add("tasks")
            return []

    async def node_storages(self, node: str) -> list[dict] | None:
        """Fetch storage list for a node; None when it could not be read."""
        try:
            return await self.get(f"/nodes/{node}/storage")
        except Exception as exc:
            logger.warning("Failed to fetch storages for node %s: %s", node, exc)
            return None

    async def storage_backup_content(self, node: str, storage: str) -> list[dict]:
        """Fetch backup files from a specific storage on a node."""
        try:
            return await self.get(f"/nodes/{node}/storage/{storage}/content?content=backup")
        except Exception as exc:
            logger.warning("Failed to fetch backup content %s/%s: %s", node, storage, exc)
            self.unavailable.add(f"backups on {storage} ({node})")
            return []

    async def fetch_backup_data(self, resources: list[dict]) -> dict[str, list[dict]]:
        """
        For each node, find backup-capable storages and fetch their backup file list.
        Returns {storage_name: [backup_file_entries]}.
        """
        nodes = [r.get("node") or r.get("name") for r in resources if r.get("type") == "node"]
        if not nodes:
            return {}

        # Fetch storages from the first available node (storage list is cluster-wide)
        storages = None
        for node in nodes:
            storages = await self.node_storages(node)
            if storages:
                break
        if storages is None:
            # No node answered: whether guests have backups is unknown, not "none".
            raise RuntimeError("no node returned its storage list")

        # Find backup-capable storages (content includes "backup")
        backup_storages: list[str] = []
        for s in storages:
            content = s.get("content", "")
            if "backup" in content:
                backup_storages.append(s.get("storage", ""))

        if not backup_storages:
            return {}

        # Fetch backup content from each storage on each node
        all_backups: dict[str, list[dict]] = {}
        seen_volids: set[str] = set()

        async def _fetch(node: str, storage: str):
            files = await self.storage_backup_content(node, storage)
            for f in files:
                volid = f.get("volid", "")
                if volid and volid not in seen_volids:
                    seen_volids.add(volid)
                    all_backups.setdefault(storage, []).append(f)

        tasks = [_fetch(node, storage) for node in nodes for storage in backup_storages]
        await asyncio.gather(*tasks)

        if not any(all_backups.values()):
            for storage in backup_storages:
                if not await self._may_list_backups(storage):
                    self.unavailable.add(f"backup files on {storage} {HIDDEN_FROM_TOKEN}")

        return all_backups

    async def _may_list_backups(self, storage: str) -> bool:
        """Whether the token is allowed to see backup files on a storage.

        Proxmox does not refuse a token without the privilege: it answers 200
        and leaves the files out, so "not allowed" looks like "no backups".
        The auditor role is such a token.
        """
        path = f"/storage/{storage}"
        try:
            perms = (await self.get(f"/access/permissions?path={path}") or {}).get(path) or {}
        except Exception as exc:  # noqa: BLE001
            # Not known: do not put the blame on the token.
            logger.debug("Failed to read token permissions on %s: %s", path, exc)
            return True
        return "Datastore.Allocate" in perms or "Datastore.AllocateSpace" in perms

    async def fetch_backup_runs(self, resources: list[dict]) -> list[dict]:
        """The newest backup run of every guest, from the vzdump task logs.

        A scheduled job backs up many guests in one task, and only its log
        says which of them succeeded. Sys.Audit is enough to read it, unlike
        the list of backup files. Tasks for a single guest are left out: the
        task list already names their guest and result.
        """
        nodes = [r.get("node") or r.get("name") for r in resources
                 if r.get("type") == "node" and r.get("status", "online") == "online"]

        async def _node(node: str) -> list[dict]:
            try:
                tasks = await self.get(f"/nodes/{node}/tasks?typefilter=vzdump&limit=50")
                todo = [t["upid"] for t in tasks if t.get("upid") and not t.get("id") and t.get("endtime")]
                runs: list[dict] = []
                tz = None
                for upid in todo[:BACKUP_LOGS_PER_NODE]:
                    key = (self.base, self._credential, upid)
                    parsed = _backup_log_cache.get(key)
                    if parsed is None:
                        if tz is None:
                            tz = _node_clock(await self.get(f"/nodes/{node}/time"))
                        log = await self.get(f"/nodes/{node}/tasks/{upid}/log?limit={BACKUP_LOG_LINES}")
                        parsed = parse_backup_log(
                            [str(row.get("t", "")) for row in log], tz,
                            complete=len(log) < BACKUP_LOG_LINES)
                        _backup_log_cache[key] = parsed
                        while len(_backup_log_cache) > _BACKUP_LOG_CACHE_MAX:
                            _backup_log_cache.popitem(last=False)
                    runs += [{**r, "node": node} for r in parsed]
                return runs
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to read backup logs of node %s: %s", node, exc)
                self.unavailable.add(f"backup logs ({node})")
                return []

        newest: dict[int, dict] = {}
        for runs in await asyncio.gather(*[_node(n) for n in nodes]):
            for run in runs:
                if run["vmid"] not in newest or run["start"] > newest[run["vmid"]]["start"]:
                    newest[run["vmid"]] = run
        return list(newest.values())

    async def health_check(self) -> bool:
        try:
            await self.cluster_status()
            return True
        except Exception:
            return False


# ── Parser ────────────────────────────────────────────────────────────────────


def parse_cluster_data(resources: list[dict], cluster_status: list[dict],
                       tasks: list[dict] | None = None) -> dict:
    quorum_ok = True
    cluster_name = DEFAULT_CLUSTER_NAME
    # A standalone node answers /cluster/status without a "cluster" entry.
    clustered = False
    # Membership as corosync sees it: node name -> online. /cluster/resources
    # says "unknown" for a node that is a member but sends no status (its
    # pvestatd is not running), which is not the same as powered off.
    member_online: dict[str, bool] = {}
    # The address each node reports for itself (what its own name resolves
    # to on the node, the one its web UI listens on). Host import pings the
    # node there: the name alone often resolves nowhere but on the node.
    member_ip: dict[str, str] = {}
    for item in cluster_status:
        if item.get("type") == "cluster":
            clustered = True
            quorum_ok = bool(item.get("quorate", 1))
            cluster_name = item.get("name", cluster_name)
        elif item.get("type") == "node" and item.get("name") and "online" in item:
            member_online[item["name"]] = bool(item.get("online"))
        if item.get("type") == "node" and item.get("name") and node_address(item.get("ip")):
            member_ip[item["name"]] = node_address(item.get("ip"))

    nodes = []
    vms = []
    containers = []

    for r in resources:
        rtype = r.get("type")

        if rtype == "node":
            cpu_pct = round((r.get("cpu") or 0) * 100, 1)
            mem_used = r.get("mem") or 0
            mem_total = r.get("maxmem") or 1
            mem_pct = round(mem_used / mem_total * 100, 1)
            disk_used = r.get("disk") or 0
            disk_total = r.get("maxdisk") or 1
            uptime_s = r.get("uptime") or 0
            node_name = r.get("node", r.get("name", "?"))
            status = r.get("status", "unknown")
            if status not in ("online", "offline"):
                # No status from the node: offline if corosync says so, else
                # a member that is up but does not report.
                status = "offline" if member_online.get(node_name) is False else "unknown"
            nodes.append({
                "name": node_name,
                "status": status,
                "online": status == "online",
                "cpu_pct": cpu_pct,
                "mem_pct": mem_pct,
                "mem_used_gb": round(mem_used / 1024**3, 1),
                "mem_total_gb": round(mem_total / 1024**3, 1),
                "disk_used_gb": round(disk_used / 1024**3, 1),
                "disk_total_gb": round(disk_total / 1024**3, 1),
                "disk_pct": round(disk_used / disk_total * 100, 1) if disk_total else 0,
                "netin": r.get("netin") or 0,
                "netout": r.get("netout") or 0,
                "uptime_s": uptime_s,
            })
            if node_name in member_ip:
                nodes[-1]["ip"] = member_ip[node_name]

        elif rtype == "qemu":
            cpu_pct = round((r.get("cpu") or 0) * 100, 1)
            mem_used = r.get("mem") or 0
            mem_total = r.get("maxmem") or 1
            disk_used = r.get("disk") or 0
            disk_total = r.get("maxdisk") or 1
            vms.append({
                "id": r.get("vmid"),
                "name": r.get("name", f"vm-{r.get('vmid')}"),
                "node": r.get("node", "?"),
                "status": r.get("status", "unknown"),
                "running": r.get("status") == "running",
                "cpu_pct": cpu_pct,
                "mem_used_gb": round(mem_used / 1024**3, 2),
                "mem_total_gb": round(mem_total / 1024**3, 2),
                "disk_used_gb": round(disk_used / 1024**3, 2),
                "disk_total_gb": round(disk_total / 1024**3, 2),
                "disk_pct": round(disk_used / disk_total * 100, 1) if disk_total else 0,
                "netin": r.get("netin") or 0,
                "netout": r.get("netout") or 0,
                "diskread": r.get("diskread") or 0,
                "diskwrite": r.get("diskwrite") or 0,
                "uptime_s": r.get("uptime") or 0,
                "type": "VM",
            })

        elif rtype == "lxc":
            cpu_pct = round((r.get("cpu") or 0) * 100, 1)
            mem_used = r.get("mem") or 0
            mem_total = r.get("maxmem") or 1
            disk_used = r.get("disk") or 0
            disk_total = r.get("maxdisk") or 1
            containers.append({
                "id": r.get("vmid"),
                "name": r.get("name", f"ct-{r.get('vmid')}"),
                "node": r.get("node", "?"),
                "status": r.get("status", "unknown"),
                "running": r.get("status") == "running",
                "cpu_pct": cpu_pct,
                "mem_used_gb": round(mem_used / 1024**3, 2),
                "mem_total_gb": round(mem_total / 1024**3, 2),
                "disk_used_gb": round(disk_used / 1024**3, 2),
                "disk_total_gb": round(disk_total / 1024**3, 2),
                "disk_pct": round(disk_used / disk_total * 100, 1) if disk_total else 0,
                "netin": r.get("netin") or 0,
                "netout": r.get("netout") or 0,
                "diskread": r.get("diskread") or 0,
                "diskwrite": r.get("diskwrite") or 0,
                "uptime_s": r.get("uptime") or 0,
                "type": "LXC",
            })

    nodes.sort(key=lambda n: n["name"])
    vms.sort(key=lambda v: (v["node"], v["name"]))
    containers.sort(key=lambda c: (c["node"], c["name"]))

    online_nodes = [n for n in nodes if n["online"]]
    cpu_used = sum(n["cpu_pct"] for n in online_nodes)
    mem_used_gb = sum(n["mem_used_gb"] for n in online_nodes)
    mem_total_gb = sum(n["mem_total_gb"] for n in online_nodes)

    totals = {
        "nodes_total": len(nodes),
        "nodes_online": len(online_nodes),
        "vms_total": len(vms),
        "vms_running": sum(1 for v in vms if v["running"]),
        "lxc_total": len(containers),
        "lxc_running": sum(1 for c in containers if c["running"]),
        "cpu_avg_pct": round(cpu_used / len(online_nodes), 1) if online_nodes else 0,
        "mem_used_gb": round(mem_used_gb, 1),
        "mem_total_gb": round(mem_total_gb, 1),
        "mem_pct": round(mem_used_gb / mem_total_gb * 100, 1) if mem_total_gb else 0,
    }

    # Parse tasks
    parsed_tasks = []
    for t in (tasks or []):
        starttime = t.get("starttime") or 0
        endtime = t.get("endtime")
        status = t.get("status", "")
        # Store as naive UTC datetime strings — localtime filter handles tz
        start_dt = datetime.utcfromtimestamp(starttime) if starttime else None
        parsed_tasks.append({
            "starttime": start_dt.strftime("%Y-%m-%d %H:%M:%S") if start_dt else None,
            "_sort": starttime,
            "node": t.get("node", ""),
            "user": t.get("user", ""),
            "type": t.get("type", ""),
            "id": t.get("id", ""),
            "status": status if status else "running",
            "ok": status == "OK" if status else None,
        })
    parsed_tasks.sort(key=lambda x: x["_sort"], reverse=True)
    for t in parsed_tasks:
        del t["_sort"]

    return {
        "quorum_ok": quorum_ok,
        "cluster_name": cluster_name,
        "clustered": clustered,
        "nodes": nodes,
        "vms": vms,
        "containers": containers,
        "totals": totals,
        "tasks": parsed_tasks,
    }


# ── Host Import ───────────────────────────────────────────────────────────────


def _name_match_allowed(host, scopes: tuple[str, ...]) -> bool:
    """May a guest take over this host only because the names are equal?

    A Proxmox host keyed by another scope belongs to that scope's guest: two
    standalone nodes (or two clusters) both running a "web" guest would
    otherwise take the one host from each other on every collection, moving
    its key and address back and forth. Hosts from elsewhere, unkeyed ones
    and keys of the scopes in ``scopes`` (this config's own earlier keys) are
    free to take.
    """
    if host.source != "proxmox" or not host.source_detail or ":" not in host.source_detail:
        return True
    return any(host.source_detail.startswith(f"{s}:") for s in scopes)


@backend_only
async def import_proxmox_hosts(cluster_name: str, data: dict, db,
                               adoptable_scopes: tuple[str, ...] = ()) -> dict:
    """Import nodes and guests as ping hosts keyed "<cluster_name>:<vmid>".

    ``adoptable_scopes`` are other scopes whose hosts are this config's own
    (the default cluster name of earlier versions, its address after joining
    a cluster), so a name match may re-key them.
    """
    from models.ping import PingHost
    from sqlalchemy import select

    scopes = (cluster_name, *adoptable_scopes)
    existing_q = await db.execute(select(PingHost))
    existing_all: list[PingHost] = existing_q.scalars().all()
    by_hostname: dict[str, PingHost] = {}
    for h in existing_all:
        if _name_match_allowed(h, scopes):
            by_hostname.setdefault(h.hostname, h)
    # Index proxmox-sourced hosts by source_detail for stable VMID matching
    by_source_key: dict[str, PingHost] = {}
    for h in existing_all:
        if h.source == "proxmox" and h.source_detail and ":" in h.source_detail:
            by_source_key[h.source_detail] = h

    # Import nodes (physical hosts) + VMs + LXCs
    all_entries = []
    for node in data.get("nodes", []):
        all_entries.append({
            **node,
            # A node is watched whatever its state at import. Imported
            # disabled while it was offline or without status, it stayed
            # disabled, and a disabled host silences "Node offline".
            "running": True,
            "_is_node": True,
        })
    for g in data.get("vms", []) + data.get("containers", []):
        all_entries.append(g)

    added = merged = skipped = 0
    dirty = False

    for g in all_entries:
        hostname = (g.get("name") or "").strip()
        if not hostname:
            skipped += 1
            continue

        # Build stable source key: "cluster:vmid" for VMs/LXCs, "cluster:node:name" for nodes
        vmid = g.get("id")
        if vmid and not g.get("_is_node"):
            source_key = f"{cluster_name}:{vmid}"
        else:
            source_key = f"{cluster_name}:node:{hostname}"

        # Match by stable source_key first, fall back to hostname
        host = by_source_key.get(source_key) or by_hostname.get(hostname)

        if host:
            # Claimed: a second guest of the same name in this collection
            # gets its own host instead of taking this one as well.
            for name in (hostname, host.hostname):
                if by_hostname.get(name) is host:
                    del by_hostname[name]
            changed = False
            if host.source == "manual":
                host.source = "proxmox"
                changed = True
            # Update name if it changed in Proxmox
            if host.source == "proxmox" and host.name != hostname:
                logger.info("Proxmox rename: %s → %s", host.name, hostname)
                host.name = hostname
                host.hostname = hostname
                changed = True
            # The guest config is the authoritative address for a guest we
            # discovered, so it overwrites whatever is stored — it does not
            # merely fill a blank.
            #
            # Only backfilling was not enough. A separate DNS pass also sets
            # ip_address, and whichever ran first won. Where a guest name
            # resolves publicly, that pass stored the site's WAN address, and
            # the check then measured the wrong machine: two healthy containers
            # read as down on NAT hairpin, and one whose name sits behind a CDN
            # read as *up* because the CDN edge answered the ping. A false green
            # on a monitoring product is the worse half of that.
            #
            # A node is different: the address it reports in /cluster/status
            # is what its name resolves to on the node, which says nothing
            # about whether it answers from here (NAT, a separate cluster
            # network). It only fills a blank, and not once the operator has
            # given the node host another target ("Hostname or IP"): what
            # they entered stays. A standalone node's address taken from the
            # integration's URL is different again: collection reaches the
            # node there, so it follows a changed URL (node re-addressed)
            # instead of leaving the host pinging the old address.
            keep_stored = bool(g.get("_is_node") and (
                host.hostname != hostname
                or (host.ip_address and not g.get("_ip_from_url"))))
            if (host.source == "proxmox" and g.get("ip") and host.ip_address != g["ip"]
                    and not keep_stored):
                logger.info(
                    "Proxmox address: %s %s → %s (%s)",
                    host.name, host.ip_address or "unset", g["ip"],
                    "node" if g.get("_is_node") else "guest config",
                )
                host.ip_address = g["ip"]
                changed = True

            # Store stable source_key for future matching
            if host.source_detail != source_key:
                host.source_detail = source_key
                changed = True
            if changed:
                dirty = True
            merged += 1
        else:
            new_host = PingHost(
                name=hostname,
                hostname=hostname,
                ip_address=g.get("ip") or None,
                check_type="icmp",
                enabled=g.get("running", False),
                source="proxmox",
                source_detail=source_key,
            )
            db.add(new_host)
            by_source_key[source_key] = new_host
            added += 1
            dirty = True

    if dirty:
        await db.commit()

    return {"added": added, "merged": merged, "skipped": skipped}


# ── Integration Plugin ────────────────────────────────────────────────────────


class ProxmoxIntegration(BaseIntegration):
    name = "proxmox"
    display_name = "Proxmox VE"
    icon = "proxmox"
    color = "orange"
    description = "Monitor Proxmox VE clusters via the REST API."

    config_fields = [
        ConfigField(key="host", label="Host URL", field_type="url",
                    placeholder="https://proxmox.local:8006"),
        ConfigField(key="token_id", label="Token ID",
                    placeholder="user@realm!tokenid"),
        ConfigField(key="token_secret", label="Token Secret",
                    field_type="password", encrypted=True),
        ConfigField(key="verify_ssl", label="Verify SSL",
                    field_type="checkbox", required=False, default=True),
        ConfigField(key="ssh_user", label="SSH User (for deploy)",
                    placeholder="root", required=False, default="root"),
        ConfigField(key="ssh_port", label="SSH Port (for deploy)", field_type="number",
                    placeholder="22", required=False, default=22),
        ConfigField(key="ssh_private_key", label="SSH Private Key",
                    field_type="password", encrypted=True, required=False,
                    placeholder="Paste private key for pct exec on Proxmox node"),
    ]

    def _api(self) -> ProxmoxAPI:
        return ProxmoxAPI(
            host=self.config["host"],
            token_id=self.config["token_id"],
            token_secret=self.config["token_secret"],
            verify_ssl=self.config.get("verify_ssl", True),
        )

    async def collect(self) -> CollectorResult:
        try:
            api = self._api()
            resources, status, tasks = await asyncio.gather(
                api.cluster_resources(),
                api.cluster_status(),
                api.cluster_tasks(),
            )
            data = parse_cluster_data(resources, status, tasks)

            # Attach each container's static address. Host discovery needs it: a
            # guest name only pings correctly where internal names resolve
            # internally. Without split-horizon DNS the name resolves to the
            # site's public IP, the check fails on NAT hairpin, and a perfectly
            # healthy container reads as down.
            try:
                containers = data.get("containers", [])
                network = await api.fetch_guest_network(containers)
                for c in containers:
                    info = network.get(c.get("id")) or {}
                    if info.get("ip"):
                        c["ip"] = info["ip"]
            except Exception as net_exc:  # noqa: BLE001 — addresses are a bonus
                logger.debug("Could not resolve container addresses: %s", net_exc)

            # Fetch backup storage content (additive — does not replace existing data)
            try:
                backup_data = await api.fetch_backup_data(resources)
                data["backups"] = backup_data
            except Exception as bk_exc:
                logger.warning("Failed to fetch backup data: %s", bk_exc)
                data["backups"] = None
                api.unavailable.add("backups")
            data["backup_runs"] = await api.fetch_backup_runs(resources)
            # Neither files nor logs, and a reason for it: whether guests are
            # backed up is unknown, which must not read as "overdue".
            if data["backup_runs"]:
                # The logs stand in for the files; nothing is missing.
                api.unavailable = {p for p in api.unavailable if not p.endswith(HIDDEN_FROM_TOKEN)}
            data["backups_unread"] = (
                not any((data["backups"] or {}).values()) and not data["backup_runs"]
                and any(part.startswith("backup") for part in api.unavailable))
            data["unavailable"] = sorted(api.unavailable)

            return CollectorResult(success=True, data=data)
        except Exception as exc:
            return CollectorResult(success=False, error=str(exc))

    alert_thresholds = (
        Threshold("node_cpu_pct", "Node CPU", 95, "%", 1, 100),
        Threshold("node_mem_pct", "Node memory", 95, "%", 1, 100),
        Threshold("node_disk_pct", "Node root disk", 90, "%", 1, 100),
    )

    def parse_alerts(self, data: dict) -> list[Alert]:
        alerts: list[Alert] = []
        if data.get("quorum_ok") is False:
            alerts.append(Alert(severity="critical", title="Cluster quorum lost",
                                detail=f"Cluster: {data.get('cluster_name', '?')}"))
        for node in data.get("nodes", []):
            name = node.get("name", "?")
            if node.get("status") == "unknown":
                alerts.append(Alert(severity="warning", title="Node sends no status",
                                    detail=f"{name} is reachable through the API but reports no status "
                                           "(is pvestatd running on it?)",
                                    entity=f"node: {name}", host=name))
                continue
            if node.get("online") is False:
                alerts.append(Alert(severity="critical", title="Node offline",
                                    detail=name, entity=f"node: {name}", host=name))
                continue
            for field, key, title in (("cpu_pct", "node_cpu_pct", "Node CPU critical"),
                                      ("mem_pct", "node_mem_pct", "Node memory critical"),
                                      ("disk_pct", "node_disk_pct", "Node root disk filling up")):
                if (node.get(field) or 0) >= self.threshold(key):
                    alerts.append(Alert(severity="warning", title=title,
                                        detail=f"{name}: {node.get(field)}%",
                                        entity=f"node: {name}", host=name))
        return alerts

    async def health_check(self) -> bool:
        return await self._api().health_check()

    async def on_snapshot(self, data: dict, config: dict, db) -> None:
        """Auto-import VMs/LXCs as ping hosts and sync backup data after each successful collect."""
        # The scope of the hosts' stable keys ("<scope>:<vmid>"). Every
        # standalone node reports the same default cluster name, so keyed by
        # it VM 100 of one node and VM 100 of another were one host, renamed
        # on every collection. A standalone node is scoped by its config id:
        # the operator never edits that, unlike the address, so changing the
        # URL keeps the hosts (and two nodes both named "pve" stay apart).
        name = data.get("cluster_name")
        clustered = data.get("clustered", bool(name) and name != DEFAULT_CLUSTER_NAME)
        host = str(config.get("host") or "").rstrip("/")
        own = f"proxmox-config:{self.config_id}" if self.config_id is not None else None
        scope = name if clustered and name else (own or host or name or "Proxmox")
        # Hosts this config keyed earlier are its own, so a name match may
        # re-key them: the default name (earlier versions), its address (a
        # pre-release build), its config scope (before joining a cluster)
        # and the cluster it was grouped under (before leaving that cluster).
        previous_cluster = None
        if not clustered and self.config_id is not None:
            from models.integration import IntegrationConfig
            from sqlalchemy import select as _select
            previous_cluster = (await db.execute(
                _select(IntegrationConfig.cluster_group).where(IntegrationConfig.id == self.config_id)
            )).scalar_one_or_none()
        adoptable = tuple(dict.fromkeys(
            s for s in (DEFAULT_CLUSTER_NAME, host, own, previous_cluster) if s and s != scope
        ))
        # A standalone node is reached at the integration's URL: that address
        # demonstrably answers from here, so its host is pinged there and not
        # by a node name that may resolve nowhere but on the node. A cluster's
        # URL is one member (or a proxy in front of all), so there each node
        # keeps the address it reports.
        nodes = data.get("nodes") or []
        reached_at = url_address(host)
        if not clustered and reached_at and len(nodes) == 1:
            data = {**data, "nodes": [{**nodes[0], "ip": reached_at, "_ip_from_url": True}]}
        await import_proxmox_hosts(scope, data, db, adoptable)

        # Sync backup jobs from collected data.
        #
        # sync_proxmox_backups needs this integration's DB config_id. The ingest
        # path (services.integration_ingest) sets self.config_id, so no secret
        # has to be decrypted here — which matters for probe-collected configs,
        # whose credentials the backend should never need. Without it (a caller
        # outside ingest) the config row is found by matching the host: the
        # candidate rows in one query, decrypted lazily up to the first match.
        try:
            from services.backup_monitor import sync_proxmox_backups
            from services.integration import decrypt_config
            from models.integration import IntegrationConfig
            from sqlalchemy import select

            if self.config_id is not None:
                await sync_proxmox_backups(db, self.config_id, data)
                return
            own_host = config.get("host")
            result = await db.execute(
                select(IntegrationConfig).where(
                    IntegrationConfig.type == "proxmox",
                    IntegrationConfig.enabled == True,
                )
            )
            for cfg in result.scalars().all():
                if (await decrypt_config(db, cfg)).get("host") == own_host:
                    await sync_proxmox_backups(db, cfg.id, data)
                    break
        except Exception as exc:
            logger.warning("Backup sync in on_snapshot failed: %s", exc)

    def get_detail_context(self, data: dict, config: dict) -> dict:
        """Provide parsed data for the Proxmox detail template."""
        nodes = data.get("nodes", [])
        vms = data.get("vms", [])
        containers = data.get("containers", [])
        totals = data.get("totals", {})
        return {
            "nodes": nodes,
            "vms": vms,
            "containers": containers,
            "totals": totals,
            "quorum_ok": data.get("quorum_ok", True),
            "cluster_name": data.get("cluster_name", ""),
            "tasks": data.get("tasks", []),
            "backups": data.get("backups", {}),
        }
