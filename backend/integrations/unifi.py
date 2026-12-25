"""UniFi Network integration – device health, client stats, WAN metrics, speedtest."""
from __future__ import annotations

import asyncio
import logging
import socket

import httpx
from datetime import datetime, timezone

from utils.net_safety import safe_async_client

from integrations._base import Alert, BaseIntegration, CollectorResult, ConfigField, backend_only

logger = logging.getLogger(__name__)


# ── API Client ────────────────────────────────────────────────────────────────


class UnifiError(Exception):
    """A collection failure with a message an operator can act on."""


def _api_error(resp) -> str:
    """The controller's error code (``meta.msg``, e.g. ``api.err.Invalid``), or ""."""
    try:
        body = resp.json()
    except ValueError:
        return ""
    meta = body.get("meta") if isinstance(body, dict) else None
    return str(meta.get("msg") or "") if isinstance(meta, dict) else ""


def login_failure(status: int, code: str, is_udm: bool) -> str:
    """Why the controller refused the login, as one sentence."""
    detail = f"HTTP {status}" + (f" {code}" if code else "")
    if is_udm and code == "api.err.LoginRequired":
        # The UniFi OS login path on a standalone Network Application: it
        # answers like any request without a session.
        return ("This address is a UniFi Network Application, not a UniFi OS console: "
                f"turn off \"UniFi OS (UDM/UDR)\" in the settings (/api/auth/login answered {code}).")
    if status == 404:
        return (f"No UniFi login at this address ({detail}). Check the controller URL and port, "
                "and \"UniFi OS (UDM/UDR)\" for a UniFi OS console.")
    if status in (400, 401, 403):
        # explain_failure adds what to check for these status codes.
        return f"The controller refused the login ({detail})."
    if status == 429:
        return f"The controller refused the login for too many attempts ({detail}); it retries later."
    return f"The controller answered the login with {detail}."


class UnifiAPI:
    """Async client for the UniFi Controller REST API."""

    def __init__(self, host: str, username: str, password: str,
                 site: str = "default", verify_ssl: bool = True, is_udm: bool = False):
        self.base = host.rstrip("/")
        self.username = username
        self.password = password
        self.site = site
        self.verify_ssl = verify_ssl
        self.is_udm = is_udm

    @property
    def _login_url(self) -> str:
        return f"{self.base}/api/auth/login" if self.is_udm else f"{self.base}/api/login"

    @property
    def _api_base(self) -> str:
        if self.is_udm:
            return f"{self.base}/proxy/network/api/s/{self.site}"
        return f"{self.base}/api/s/{self.site}"

    @property
    def _v2_base(self) -> str:
        if self.is_udm:
            return f"{self.base}/proxy/network/v2/api/site/{self.site}"
        return f"{self.base}/v2/api/site/{self.site}"

    async def _login(self, client) -> dict:
        resp = await client.post(
            self._login_url,
            json={"username": self.username, "password": self.password},
        )
        if resp.is_success:
            csrf = resp.headers.get("x-csrf-token", "")
            return {"x-csrf-token": csrf} if csrf else {}
        raise UnifiError(login_failure(resp.status_code, _api_error(resp), self.is_udm))

    async def _site_missing(self, client, hdrs: dict) -> str:
        """The error for a site this login cannot open, naming the sites it can."""
        prefix = f"{self.base}/proxy/network" if self.is_udm else self.base
        names = []
        try:
            r = await client.get(f"{prefix}/api/self/sites", headers=hdrs)
            if r.is_success:
                names = [f"{s.get('name')} ({s.get('desc')})" if s.get("desc") else str(s.get("name"))
                         for s in r.json().get("data", []) if isinstance(s, dict) and s.get("name")]
        except (httpx.HTTPError, ValueError):
            logger.debug("UniFi site list failed", exc_info=True)
        known = f" Sites this user can open: {', '.join(names)}." if names else ""
        return (f"Site '{self.site}' not found on this controller. Enter the site's short name, "
                f"as in the controller's address …/site/<name>/, not its description.{known}")

    async def fetch_all(self) -> dict:
        async with safe_async_client(verify=self.verify_ssl, timeout=15.0, follow_redirects=True) as client:
            hdrs = await self._login(client)

            base = self._api_base
            devices_r = await client.get(f"{base}/stat/device", headers=hdrs)
            if _api_error(devices_r) == "api.err.NoSiteContext":
                raise UnifiError(await self._site_missing(client, hdrs))
            clients_r = await client.get(f"{base}/stat/sta", headers=hdrs)
            health_r = await client.get(f"{base}/stat/health", headers=hdrs)
            speedtest_r = await client.post(f"{base}/stat/report/archive.speedtest",
                                            headers=hdrs, json={"attrs": ["time", "xput_download", "xput_upload", "latency"], "_limit": 20, "_sort": "-time"})

            devices_r.raise_for_status()
            clients_r.raise_for_status()
            health_r.raise_for_status()
            raw_speedtest = speedtest_r.json().get("data", []) if speedtest_r.is_success else []
            speedtest_ok = speedtest_r.is_success
            if not raw_speedtest:
                # Current Network versions answer the report above with an
                # empty list and keep the gateway's speed tests here.
                v2_r = await client.get(f"{self._v2_base}/speedtest", headers=hdrs)
                if v2_r.is_success:
                    raw_speedtest = speedtests_from_v2(v2_r.json())
                    speedtest_ok = True
            unavailable = []
            if not speedtest_ok:
                logger.warning("UniFi gateway speedtest unavailable: HTTP %s", speedtest_r.status_code)
                unavailable.append("gateway speedtest")

            data = parse_unifi_data(
                devices_r.json().get("data", []),
                clients_r.json().get("data", []),
                health_r.json().get("data", []),
                raw_speedtest,
            )
            data["unavailable"] = unavailable
            return data

    async def health_check(self) -> bool:
        try:
            await self.fetch_all()
            return True
        except Exception:
            return False


# ── Parser ────────────────────────────────────────────────────────────────────


_DEVICE_TYPE_LABELS = {
    "uap": "Access Point", "usw": "Switch", "ugw": "Gateway",
    "usg": "Security GW", "udm": "Dream Machine", "udmpro": "Dream Machine Pro",
    "uxg": "Express GW",
}

# Gateway speed tests kept in a snapshot; the dashboard shows 24.
SPEEDTEST_KEEP = 30


def speedtests_from_v2(payload) -> list[dict]:
    """The v2 speed test list in the shape of the older report.

    One row per run and WAN: ``download_mbps``, ``upload_mbps``,
    ``latency_ms`` and ``time`` in milliseconds.
    """
    rows = payload.get("data", []) if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        return []
    return [{"time": r.get("time"), "xput_download": r.get("download_mbps"),
             "xput_upload": r.get("upload_mbps"), "latency": r.get("latency_ms")}
            for r in rows if isinstance(r, dict)]


def parse_unifi_data(raw_devices: list, raw_clients: list, raw_health: list,
                     raw_speedtest: list | None = None) -> dict:
    devices = []
    for d in raw_devices:
        sys_stats = d.get("system-stats", {})
        cpu_pct = round(float(sys_stats.get("cpu", 0)), 1)
        mem_pct = round(float(sys_stats.get("mem", 0)), 1)
        clients_wifi = sum(r.get("num_sta", 0) for r in d.get("radio_table_stats", []))
        clients_wired = d.get("num_sta", 0) - clients_wifi if d.get("num_sta") else 0
        dtype = d.get("type", "")

        port_table = []
        has_ports = dtype in ("usw", "ugw", "usg", "udm", "udmpro", "uxg")
        if has_ports:
            for p in d.get("port_table", []):
                speed = p.get("speed") or 0
                if speed >= 10000:
                    speed_label = "10G"
                elif speed >= 2500:
                    speed_label = "2.5G"
                elif speed >= 1000:
                    speed_label = "1G"
                elif speed >= 100:
                    speed_label = "100M"
                elif speed > 0:
                    speed_label = f"{speed}M"
                else:
                    speed_label = ""
                port_table.append({
                    "idx": p.get("port_idx", 0), "name": p.get("name", f"Port {p.get('port_idx', '?')}"),
                    "enable": p.get("enable", True), "up": p.get("up", False),
                    "speed": speed, "speed_label": speed_label,
                    "is_uplink": p.get("is_uplink", False),
                    "poe_enable": p.get("poe_enable", False),
                    "poe_power": round(float(p.get("poe_power") or 0), 1),
                    "rx_bytes_r": p.get("rx_bytes-r", 0) or 0, "tx_bytes_r": p.get("tx_bytes-r", 0) or 0,
                    "rx_bytes": p.get("rx_bytes", 0) or 0, "tx_bytes": p.get("tx_bytes", 0) or 0,
                    "satisfaction": p.get("satisfaction", -1), "op_mode": p.get("op_mode", ""),
                })
            port_table.sort(key=lambda p: p["idx"])

        devices.append({
            "mac": d.get("mac", ""), "name": d.get("name") or d.get("hostname") or d.get("mac", ""),
            "type": dtype, "type_label": _DEVICE_TYPE_LABELS.get(dtype, dtype.upper()),
            "model": d.get("model", ""), "state": d.get("state", 0),
            "ip": d.get("ip", ""), "uptime_s": d.get("uptime", 0),
            "cpu_pct": cpu_pct, "mem_pct": mem_pct,
            "clients_wifi": max(clients_wifi, 0), "clients_wired": max(clients_wired, 0),
            "rx_bytes": d.get("rx_bytes", 0) or 0, "tx_bytes": d.get("tx_bytes", 0) or 0,
            "rx_bytes_r": d.get("uplink", {}).get("rx_bytes-r", 0) or 0,
            "tx_bytes_r": d.get("uplink", {}).get("tx_bytes-r", 0) or 0,
            "satisfaction": d.get("satisfaction", -1), "version": d.get("version", ""),
            "port_table": port_table, "has_ports": has_ports and len(port_table) > 0,
        })

    device_names = {d["mac"].lower(): d["name"] for d in devices if d.get("mac")}
    ap_names = {d["mac"]: d["name"] for d in devices}
    clients = []
    for c in raw_clients:
        is_wireless = "ap_mac" in c
        ap_mac = c.get("ap_mac", "")
        sw_mac = (c.get("sw_mac") or "").strip().lower()
        clients.append({
            "mac": c.get("mac", ""), "hostname": c.get("hostname") or c.get("name") or c.get("mac", ""),
            "ip": c.get("ip", ""), "ap_mac": ap_mac, "ap_name": ap_names.get(ap_mac, ap_mac),
            "signal": c.get("signal", 0), "rssi": c.get("rssi", 0),
            "rx_bytes": c.get("rx_bytes", 0) or 0, "tx_bytes": c.get("tx_bytes", 0) or 0,
            "rx_bytes_r": c.get("rx_bytes-r", 0) or 0, "tx_bytes_r": c.get("tx_bytes-r", 0) or 0,
            "uptime_s": c.get("uptime", 0), "is_wireless": is_wireless,
            "vlan": c.get("vlan", 1) or 1, "ssid": c.get("essid", ""),
            "satisfaction": c.get("satisfaction", -1), "channel": c.get("channel", 0),
            "sw_mac": sw_mac, "sw_port": c.get("sw_port"),
            "sw_name": device_names.get(sw_mac, sw_mac) if sw_mac else "",
            "network": c.get("network", ""),
        })

    wan, lan, wlan = {}, {}, {}
    for h in raw_health:
        sub = h.get("subsystem", "")
        if sub == "wan":
            if h.get("num_gw") == 0:
                # No UniFi gateway on this site (the router is another
                # make): the controller knows nothing about the WAN and says
                # "unknown". Not a WAN to show or to alert on.
                continue
            wan = {"status": h.get("status", "unknown"), "ip": h.get("wan_ip", ""),
                   "latency": h.get("latency_average", 0),
                   "rx_bytes_r": h.get("rx_bytes-r", 0) or 0, "tx_bytes_r": h.get("tx_bytes-r", 0) or 0}
        elif sub == "lan":
            lan = {"status": h.get("status", "unknown"), "num_adopted": h.get("num_adopted", 0),
                   "num_disconnected": h.get("num_disconnected", 0), "num_user": h.get("num_user", 0),
                   "rx_bytes_r": h.get("rx_bytes-r", 0) or 0, "tx_bytes_r": h.get("tx_bytes-r", 0) or 0}
        elif sub == "wlan":
            wlan = {"status": h.get("status", "unknown"), "num_adopted": h.get("num_adopted", 0),
                    "num_disconnected": h.get("num_disconnected", 0), "num_user": h.get("num_user", 0),
                    "satisfaction": h.get("satisfaction", -1),
                    "rx_bytes_r": h.get("rx_bytes-r", 0) or 0, "tx_bytes_r": h.get("tx_bytes-r", 0) or 0}

    devices_online = sum(1 for d in devices if d["state"] == 1)
    clients_wifi = sum(1 for c in clients if c["is_wireless"])
    clients_wired = len(clients) - clients_wifi

    # ── Speedtest results (from UniFi Gateway) ──
    # xput_download/upload are in Mbps; _id is a MongoDB ObjectID (first 8 hex = unix ts)
    speedtest_results = []
    for st in (raw_speedtest or []):
        ts_str = ""
        oid = st.get("_id", "")
        ts_raw = st.get("time") or st.get("datetime")
        if isinstance(ts_raw, (int, float)):
            try:
                ts_str = datetime.fromtimestamp(ts_raw / 1000 if ts_raw > 1e12 else ts_raw,
                                                tz=timezone.utc).strftime("%Y-%m-%d %H:%M")
            except (ValueError, OSError):
                pass
        elif isinstance(ts_raw, str):
            ts_str = ts_raw
        if not ts_str and isinstance(oid, str) and len(oid) >= 8:
            try:
                ts_str = datetime.fromtimestamp(int(oid[:8], 16),
                                                tz=timezone.utc).strftime("%Y-%m-%d %H:%M")
            except (ValueError, OSError):
                ts_str = ""

        download = float(st.get("xput_download", 0) or 0)
        upload = float(st.get("xput_upload", 0) or 0)
        latency = float(st.get("latency", 0) or 0)
        # The gateway records an all-zero run next to every real one (an unused
        # second WAN): nothing was measured, so it is not a result.
        if not download and not upload:
            continue

        speedtest_results.append({
            "timestamp": ts_str,
            "download_mbps": round(download, 1),
            "upload_mbps": round(upload, 1),
            "latency_ms": round(latency, 0),
        })

    # Newest first, whatever order the controller answered in ("YYYY-MM-DD HH:MM"
    # sorts as text). It ignored _sort while "time" was not among the attrs,
    # so the "latest" result used to be the oldest one.
    speedtest_results.sort(key=lambda r: r["timestamp"], reverse=True)
    del speedtest_results[SPEEDTEST_KEEP:]
    speedtest_latest = speedtest_results[0] if speedtest_results else None

    access_points = sum(1 for d in devices if d.get("type") == "uap")

    return {
        "devices": devices, "clients": clients,
        "wan": wan, "lan": lan, "wlan": wlan,
        "speedtest": speedtest_results, "speedtest_latest": speedtest_latest,
        "totals": {
            "devices": len(devices), "devices_online": devices_online,
            "clients": len(clients), "clients_total": len(clients),
            "clients_wifi": clients_wifi, "wireless_clients": clients_wifi,
            "clients_wired": clients_wired, "wired_clients": clients_wired,
            "aps": access_points, "access_points": access_points,
        },
    }


# ── Reverse DNS (part of collect) ────────────────────────────────────────────

# The PTR lookup belongs to the collection, not to the host import: it has to
# run where the customer's DNS is (on a probe, once integrations move there),
# and on_snapshot must not need the network. Bounded and off the event loop,
# so a slow resolver cannot stall a collect.
RDNS_CONCURRENCY = 16
RDNS_TIMEOUT_SECONDS = 2.0


async def reverse_lookup(ip: str) -> str | None:
    """PTR name of ``ip``, or None (no record, malformed name, timeout)."""
    loop = asyncio.get_running_loop()
    try:
        name = (await asyncio.wait_for(
            loop.run_in_executor(None, socket.gethostbyaddr, ip), RDNS_TIMEOUT_SECONDS,
        ))[0]
    except (OSError, UnicodeError, ValueError, asyncio.TimeoutError):
        # No PTR record (socket.herror) or a malformed name: keep the short name.
        logger.debug("reverse DNS failed for %s", ip, exc_info=True)
        return None
    return name or None


async def enrich_reverse_dns(data: dict) -> dict:
    """Add ``fqdn`` to every device whose address has a usable PTR record
    (a dotted name that is not just the address again)."""
    sem = asyncio.Semaphore(RDNS_CONCURRENCY)

    async def one(device: dict) -> None:
        ip = (device.get("ip") or "").strip()
        if not ip:
            return
        async with sem:
            rev = await reverse_lookup(ip)
        if rev and "." in rev and not rev.startswith(ip):
            device["fqdn"] = rev

    await asyncio.gather(*(one(d) for d in data.get("devices", [])))
    return data


# ── Host Import ───────────────────────────────────────────────────────────────


@backend_only
async def import_unifi_devices(ctrl_name: str, data: dict, db) -> dict:
    from models.ping import PingHost
    from sqlalchemy import select

    existing_q = await db.execute(select(PingHost))
    existing_all: list[PingHost] = existing_q.scalars().all()
    by_ip = {h.hostname: h for h in existing_all if h.hostname}
    by_mac = {h.mac_address.lower(): h for h in existing_all if h.mac_address}

    added = merged = skipped = 0
    dirty = False

    for d in data.get("devices", []):
        ip = (d.get("ip") or "").strip()
        mac = (d.get("mac") or "").strip().lower()
        name = (d.get("name") or mac or "").strip()
        if not ip:
            skipped += 1
            continue

        # FQDN from the reverse lookup collect() did where the customer's
        # DNS is (enrich_reverse_dns); this hook itself needs no network.
        fqdn = (d.get("fqdn") or "").strip() or name

        existing = by_ip.get(ip) or by_mac.get(mac)
        if existing:
            changed = False
            if existing.source == "manual":
                existing.source = "unifi"
                existing.source_detail = ctrl_name
                changed = True
            if mac and not existing.mac_address:
                existing.mac_address = mac
                changed = True
            # Update name if it changed in UniFi
            if name and existing.source == "unifi" and existing.name != name:
                logger.info("UniFi rename: %s → %s", existing.name, name)
                existing.name = name
                changed = True
            # Store IP separately, use FQDN as hostname
            if not getattr(existing, "ip_address", None) or existing.ip_address != ip:
                existing.ip_address = ip
                changed = True
            if fqdn != name and existing.hostname == ip and fqdn != ip:
                existing.hostname = fqdn
                changed = True
            if changed:
                dirty = True
            merged += 1
        else:
            new_host = PingHost(
                name=name, hostname=fqdn if fqdn != name else ip,
                ip_address=ip, check_type="icmp",
                enabled=d.get("state", 0) == 1, source="unifi",
                source_detail=ctrl_name, mac_address=mac or None,
            )
            db.add(new_host)
            by_ip[ip] = new_host  # type: ignore[assignment]
            if mac:
                by_mac[mac] = new_host  # type: ignore[assignment]
            added += 1
            dirty = True

    if dirty:
        await db.commit()

    return {"added": added, "merged": merged, "skipped": skipped}


# ── Integration Plugin ────────────────────────────────────────────────────────


class UnifiIntegration(BaseIntegration):
    name = "unifi"
    display_name = "UniFi Network"
    icon = "ubiquiti"
    color = "blue"
    description = "Monitor UniFi network devices, clients, and WAN health."

    config_fields = [
        ConfigField(key="host", label="Controller URL", field_type="url",
                    placeholder="https://unifi.local:8443"),
        ConfigField(key="username", label="Username", placeholder="admin"),
        ConfigField(key="password", label="Password", field_type="password", encrypted=True),
        ConfigField(key="site", label="Site", placeholder="default", required=False, default="default"),
        ConfigField(key="is_udm", label="UniFi OS (UDM/UDR)", field_type="checkbox",
                    required=False, default=False),
        ConfigField(key="verify_ssl", label="Verify SSL", field_type="checkbox",
                    required=False, default=True),
    ]

    def _api(self) -> UnifiAPI:
        return UnifiAPI(
            host=self.config["host"],
            username=self.config["username"],
            password=self.config["password"],
            site=self.config.get("site", "default") or "default",
            verify_ssl=self.config.get("verify_ssl", True),
            is_udm=self.config.get("is_udm", False),
        )

    async def collect(self) -> CollectorResult:
        try:
            data = await enrich_reverse_dns(await self._api().fetch_all())
            return CollectorResult(success=True, data=data)
        except Exception as exc:
            return CollectorResult(success=False, error=str(exc))

    def parse_alerts(self, data: dict) -> list[Alert]:
        alerts: list[Alert] = []
        wan = data.get("wan") or {}
        if wan.get("status") and wan["status"] not in ("ok", "unknown"):
            alerts.append(Alert(severity="critical", title="WAN down",
                                detail=f"WAN status: {wan['status']}", entity="wan"))
        for dev in data.get("devices", []):
            # 1 = connected; 0 = disconnected. Other states (adopting,
            # upgrading, provisioning) are transitions, not failures.
            if dev.get("state") == 0:
                name = dev.get("name") or dev.get("mac") or "?"
                alerts.append(Alert(severity="critical", title="Device disconnected",
                                    detail=f"{dev.get('type_label') or 'Device'} {name} is not connected",
                                    entity=f"device: {dev.get('mac') or name}",
                                    host=dev.get("ip") or dev.get("fqdn") or "",
                                    mac=dev.get("mac") or "", name=dev.get("name") or ""))
        return alerts

    async def health_check(self) -> bool:
        return await self._api().health_check()

    async def on_snapshot(self, data: dict, config: dict, db) -> None:
        """Auto-import UniFi devices as ping hosts after each successful collect."""
        ctrl_name = config.get("host", "UniFi")
        await import_unifi_devices(ctrl_name, data, db)
