"""Integration incidents: parse_alerts() findings and collection failures.

Before this, parse_alerts() was never called: a failed disk or an expiring
certificate showed on the detail page and nowhere else, and a broken
integration raised nothing unless its host was down as well.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from integrations._base import Alert, BaseIntegration, CollectorResult
from models.incident import Incident
from models.integration import Snapshot
from services import integration as int_svc
from services import integration_alerts as ia
from services.integration_ingest import CollectStamp, Outcome, ingest


class _Alerting(BaseIntegration):
    name = "alertint"
    display_name = "Alerting fake"
    description = "test fake"
    config_fields = []

    async def collect(self) -> CollectorResult:  # pragma: no cover - not collected here
        return CollectorResult(success=True, data={})

    def parse_alerts(self, data: dict) -> list[Alert]:
        return [Alert(severity=a.get("severity", "critical"), title=a["title"],
                      detail=a.get("detail", ""), entity=a.get("entity", ""), host=a.get("host", ""),
                      mac=a.get("mac", ""), name=a.get("name", ""))
                for a in data.get("alerts", [])]


@pytest.fixture(autouse=True)
def _quiet():
    ia._streaks.clear()
    with patch("notifications.notify", new=AsyncMock()) as notify:
        yield notify
    ia._streaks.clear()


async def _cfg(db, name="nas", cluster_group=None):
    return await int_svc.create_config(db, "alertint", name, {"host": "https://192.0.2.10"},
                                       cluster_group=cluster_group)


CONFIG = {"host": "https://nas.example.com:8443"}


async def _ok(db, cfg, *alerts):
    out = await ingest(db, integration_type="alertint", cfg_id=cfg.id, stamp=CollectStamp.of(cfg),
                       result=CollectorResult(success=True, data={"alerts": list(alerts)}),
                       instance=_Alerting(config=CONFIG), config=CONFIG)
    await db.commit()
    await ia.send_notifications(ia.take_notifications(db))
    return out


async def _fail(db, cfg, error="connection refused"):
    out = await ingest(db, integration_type="alertint", cfg_id=cfg.id, stamp=CollectStamp.of(cfg),
                       result=CollectorResult(success=False, error=error),
                       instance=_Alerting(config=CONFIG), config=CONFIG)
    await db.commit()
    await ia.send_notifications(ia.take_notifications(db))
    return out


async def _host(db, name, hostname, ip=None, maintenance=False, enabled=True, mac=None):
    from models.ping import PingHost

    host = PingHost(name=name, hostname=hostname, ip_address=ip, maintenance=maintenance,
                    enabled=enabled, mac_address=mac)
    db.add(host)
    await db.commit()
    return host


async def _incidents(db, rule=None):
    q = select(Incident).order_by(Incident.id)
    if rule:
        q = q.where(Incident.rule == rule)
    return list((await db.execute(q)).scalars())


DISK = {"title": "Disk error", "entity": "Slot 3", "detail": "Slot 3: failed"}


async def test_an_alert_opens_an_incident_on_the_second_snapshot(db, _quiet):
    cfg = await _cfg(db)
    assert await _ok(db, cfg, DISK) == Outcome.STORED
    assert await _incidents(db) == []

    await _ok(db, cfg, DISK)
    [inc] = await _incidents(db)
    assert (inc.rule, inc.status, inc.severity) == (ia.ALERT_RULE, "open", "critical")
    assert inc.title == "nas: Disk error – Slot 3"
    assert _quiet.await_count == 1


async def test_a_persisting_alert_stays_one_incident_and_resolves_when_gone(db, _quiet):
    cfg = await _cfg(db)
    for _ in range(4):
        await _ok(db, cfg, DISK)
    assert len(await _incidents(db)) == 1

    await _ok(db, cfg)
    [inc] = await _incidents(db)
    assert inc.status == "resolved" and inc.resolved_at is not None
    assert _quiet.await_count == 2  # opened, resolved


async def test_a_one_off_spike_never_opens_an_incident(db):
    cfg = await _cfg(db)
    await _ok(db, cfg, DISK)
    await _ok(db, cfg)
    await _ok(db, cfg, DISK)
    assert await _incidents(db) == []


async def test_info_alerts_are_not_incidents(db):
    cfg = await _cfg(db)
    for _ in range(3):
        await _ok(db, cfg, {"title": "Update available", "severity": "info"})
    assert await _incidents(db) == []


async def test_alerts_of_different_entities_are_separate_incidents(db):
    cfg = await _cfg(db)
    other = dict(DISK, entity="Slot 4")
    for _ in range(2):
        await _ok(db, cfg, DISK, other)
    await _ok(db, cfg, other)
    by_title = {i.title: i.status for i in await _incidents(db)}
    assert by_title == {"nas: Disk error – Slot 3": "resolved", "nas: Disk error – Slot 4": "open"}


async def test_a_cluster_failover_continues_the_open_incident(db):
    first = await _cfg(db, "pve-a", cluster_group="c1")
    second = await _cfg(db, "pve-b", cluster_group="c1")
    for _ in range(2):
        await _ok(db, first, DISK)
    await _ok(db, second, DISK)  # the other member is primary now
    [inc] = await _incidents(db)
    assert inc.status == "open"


async def test_failures_open_an_incident_after_two_in_a_row_and_resolve_on_success(db, _quiet):
    cfg = await _cfg(db)
    await _fail(db, cfg)
    assert await _incidents(db) == []
    await _fail(db, cfg, "timeout")
    [inc] = await _incidents(db, ia.FAILED_RULE)
    assert inc.status == "open" and inc.title == "nas: integration cannot collect"

    await _ok(db, cfg)
    [inc] = await _incidents(db, ia.FAILED_RULE)
    assert inc.status == "resolved"


async def test_a_recent_success_holds_the_failure_incident_back(db):
    """Failures right after a success are a blip, not an outage."""
    cfg = await _cfg(db)
    await _ok(db, cfg)
    await _fail(db, cfg)
    await _fail(db, cfg)
    await _fail(db, cfg)
    assert await _incidents(db) == []


async def test_failures_alarm_once_the_last_success_is_old_enough(db):
    from datetime import datetime, timedelta

    cfg = await _cfg(db)
    await _ok(db, cfg)
    snap = (await db.execute(select(Snapshot).where(Snapshot.entity_id == cfg.id))).scalar_one()
    snap.timestamp = datetime.utcnow() - timedelta(minutes=ia.FAILED_MIN_MINUTES + 1)
    await db.commit()
    await _fail(db, cfg)
    await _fail(db, cfg)
    assert len(await _incidents(db, ia.FAILED_RULE)) == 1


async def test_incidents_of_a_disabled_or_deleted_config_are_resolved(db):
    cfg = await _cfg(db)
    gone = await _cfg(db, "old")
    for _ in range(2):
        await _fail(db, cfg)
        await _fail(db, gone)
    assert len(await _incidents(db)) == 2

    cfg.enabled = False
    await int_svc.delete_config(db, gone.id)
    await db.commit()
    assert await ia.resolve_orphans(db) == 2
    await db.commit()
    assert {i.status for i in await _incidents(db)} == {"resolved"}


async def test_live_configs_keep_their_incidents(db):
    cfg = await _cfg(db)
    for _ in range(2):
        await _ok(db, cfg, DISK)
    for _ in range(2):
        await _fail(db, cfg)
    assert await ia.resolve_orphans(db) == 0


async def test_correlation_auto_resolve_leaves_integration_incidents_alone(db):
    from services.correlation import _auto_resolve

    cfg = await _cfg(db)
    for _ in range(2):
        await _ok(db, cfg, DISK)
    await _auto_resolve(db, offline_hosts=[])
    [inc] = await _incidents(db)
    assert inc.status == "open"


async def test_a_broken_parse_alerts_does_not_cost_the_snapshot(db, caplog):
    class _Broken(_Alerting):
        def parse_alerts(self, data):
            raise RuntimeError("boom")

    cfg = await _cfg(db)
    out = await ingest(db, integration_type="alertint", cfg_id=cfg.id, stamp=CollectStamp.of(cfg),
                       result=CollectorResult(success=True, data={"x": 1}), instance=_Broken(config={}))
    await db.commit()
    assert out == Outcome.STORED
    assert "Integration alerting failed" in caplog.text


# -- Hosts, maintenance, notifications ----------------------------------------

async def test_incidents_name_the_integration_host(db):
    nas = await _host(db, "NAS", "nas.example.com")
    cfg = await _cfg(db)
    for _ in range(2):
        await _ok(db, cfg, DISK)
    [inc] = await _incidents(db)
    assert inc.host_ids == f"[{nas.id}]"


async def test_an_alert_names_the_device_it_is_about(db):
    await _host(db, "NAS", "nas.example.com")
    node = await _host(db, "pve2", "pve2.example.com", ip="192.0.2.22")
    cfg = await _cfg(db)
    for _ in range(2):
        await _ok(db, cfg, {"title": "Node offline", "entity": "node: pve2", "host": "pve2"})
    [inc] = await _incidents(db)
    assert inc.host_ids == f"[{node.id}]"


async def test_maintenance_on_the_integration_host_opens_nothing(db):
    await _host(db, "NAS", "nas.example.com", maintenance=True)
    cfg = await _cfg(db)
    for _ in range(3):
        await _ok(db, cfg, DISK)
    for _ in range(2):
        await _fail(db, cfg)
    assert await _incidents(db) == []


async def test_maintenance_on_the_device_opens_nothing(db):
    await _host(db, "pve2", "pve2.example.com", maintenance=True)
    cfg = await _cfg(db)
    for _ in range(3):
        await _ok(db, cfg, {"title": "Node offline", "entity": "node: pve2", "host": "pve2.example.com"})
    assert await _incidents(db) == []


async def test_an_open_incident_still_resolves_during_maintenance(db):
    nas = await _host(db, "NAS", "nas.example.com")
    cfg = await _cfg(db)
    for _ in range(2):
        await _ok(db, cfg, DISK)
    nas.maintenance = True
    await db.commit()
    await _ok(db, cfg)
    [inc] = await _incidents(db)
    assert inc.status == "resolved"


# -- Disabled hosts and matching without an address ---------------------------

# A UniFi device that dropped off: no IP, only its MAC and name.
GONE = {"title": "Device disconnected", "entity": "device: 8c:ed:e1:1a:97:42",
        "mac": "8c:ed:e1:1a:97:42", "name": "B8NSWBridge"}


async def test_a_disabled_device_opens_nothing(db):
    await _host(db, "NAS", "nas.example.com")
    await _host(db, "pve2", "pve2.example.com", enabled=False)
    cfg = await _cfg(db)
    for _ in range(3):
        await _ok(db, cfg, {"title": "Node offline", "entity": "node: pve2", "host": "pve2.example.com"})
    assert await _incidents(db) == []


async def test_disabling_the_device_resolves_its_open_incident_and_says_why(db, _quiet):
    bridge = await _host(db, "B8NSWBridge", "b8nswbridge.lan", mac="8C-ED-E1-1A-97-42")
    cfg = await _cfg(db)
    for _ in range(2):
        await _ok(db, cfg, GONE)
    [inc] = await _incidents(db)
    assert (inc.status, inc.host_ids) == ("open", f"[{bridge.id}]")

    bridge.enabled = False
    await db.commit()
    await _ok(db, cfg, GONE)
    await db.refresh(inc)
    assert inc.status == "resolved"
    from models.incident import IncidentEvent
    events = (await db.execute(select(IncidentEvent.summary).where(
        IncidentEvent.incident_id == inc.id, IncidentEvent.event_type == "resolved"))).scalars().all()
    assert events == ["Resolved: the host is disabled in Nodeglow"]

    # Still reported, still disabled: nothing reopens.
    await _ok(db, cfg, GONE)
    assert [i.status for i in await _incidents(db)] == ["resolved"]


async def test_a_device_without_address_is_found_by_mac(db):
    await _host(db, "NAS", "nas.example.com")
    bridge = await _host(db, "Bridge", "192.0.2.40", mac="8c:ed:e1:1a:97:42")
    cfg = await _cfg(db)
    for _ in range(2):
        await _ok(db, cfg, GONE)
    [inc] = await _incidents(db)
    assert inc.host_ids == f"[{bridge.id}]"


async def test_a_device_without_address_or_mac_is_found_by_its_unique_name(db):
    await _host(db, "NAS", "nas.example.com")
    bridge = await _host(db, "B8NSWBridge", "192.0.2.40", enabled=False)
    cfg = await _cfg(db)
    for _ in range(3):
        await _ok(db, cfg, {**GONE, "mac": ""})
    assert await _incidents(db) == []
    bridge.enabled = True
    await db.commit()
    await _ok(db, cfg, {**GONE, "mac": ""})
    [inc] = await _incidents(db)
    assert inc.host_ids == f"[{bridge.id}]"


async def test_an_ambiguous_name_or_mac_matches_no_host(db):
    nas = await _host(db, "NAS", "nas.example.com")
    await _host(db, "B8NSWBridge", "192.0.2.40", enabled=False, mac="8c:ed:e1:1a:97:42")
    await _host(db, "B8NSWBridge", "192.0.2.41", mac="8c:ed:e1:1a:97:42")
    cfg = await _cfg(db)
    for _ in range(2):
        await _ok(db, cfg, GONE)
    # Not suppressed, and attributed to the integration's own host.
    [inc] = await _incidents(db)
    assert (inc.status, inc.host_ids) == ("open", f"[{nas.id}]")


def test_device_lookup_order():
    from types import SimpleNamespace as H

    by_mac = H(id=1, name="sw-a", hostname="sw-a.lan", ip_address="192.0.2.1", mac_address="aa:bb:cc:dd:ee:01")
    by_ip = H(id=2, name="sw-b", hostname="sw-b.lan", ip_address="192.0.2.2", mac_address=None)
    index = ia.HostIndex([by_mac, by_ip])
    # The MAC wins over an address that belongs to another host.
    assert index.device(Alert(host="192.0.2.2", mac="AA-BB-CC-DD-EE-01")) is by_mac
    assert index.device(Alert(host="192.0.2.2", mac="00:00:00:00:00:00")) is by_ip
    assert index.device(Alert(name="SW-B")) is by_ip
    assert index.device(Alert(mac="not a mac", name="unknown")) is None


def test_unifi_reports_mac_and_name_of_a_disconnected_device():
    from integrations.unifi import UnifiIntegration

    [alert] = UnifiIntegration.parse_alerts(None, {"devices": [
        {"state": 0, "mac": "8c:ed:e1:1a:97:42", "name": "B8NSWBridge", "ip": "", "type_label": "UDB"}]})
    assert (alert.host, alert.mac, alert.name) == ("", "8c:ed:e1:1a:97:42", "B8NSWBridge")


async def test_nothing_is_announced_before_the_commit(db, _quiet):
    cfg = await _cfg(db)
    for _ in range(2):
        await ingest(db, integration_type="alertint", cfg_id=cfg.id, stamp=CollectStamp.of(cfg),
                     result=CollectorResult(success=True, data={"alerts": [DISK]}),
                     instance=_Alerting(config=CONFIG), config=CONFIG)
    assert _quiet.await_count == 0
    await db.commit()
    await ia.send_notifications(ia.take_notifications(db))
    assert _quiet.await_count == 1


def test_endpoint_and_host_matching():
    from types import SimpleNamespace as H

    assert ia.endpoint_of({"host": "https://NAS.example.com:8443/api"}) == "nas.example.com"
    assert ia.endpoint_of({"url": "192.0.2.5"}) == "192.0.2.5"
    assert ia.endpoint_of({"token": "x"}) == ""
    idx = ia.HostIndex([H(id=1, name="NAS", hostname="nas.example.com", ip_address="192.0.2.5"),
                        H(id=2, name="first", hostname="a.one.example", ip_address=None),
                        H(id=3, name="second", hostname="a.two.example", ip_address=None)])
    assert idx.find("https://192.0.2.5").id == 1
    assert idx.find("nas").id == 1
    assert idx.find("a") is None  # ambiguous short name
    assert idx.find("") is None



def test_a_collection_error_reads_as_something_to_act_on():
    """No web-reference link, and one sentence on what the error usually means."""
    from services.integration_alerts import explain_failure

    raw = ("Client error '400 Bad Request' for url 'http://10.10.70.10:81/api/tokens' "
           "For more information check: https://developer.mozilla.org/en-US/docs/Web/HTTP/Status/400")
    text = explain_failure(raw)
    assert "mozilla" not in text
    assert "http://10.10.70.10:81/api/tokens" in text
    assert text.endswith("Check the user name, password or token in the integration's settings.")

    assert "reachable from Nodeglow" in explain_failure("collect timed out after 30s")
    assert "No connection" in explain_failure("All connection attempts failed")
    assert explain_failure(None) == "unknown error"
    assert explain_failure("something odd") == "something odd"
    tls = "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: self-signed certificate (_ssl.c:1032)"
    assert "TLS certificate is not trusted" in explain_failure(tls)
    # NPM's permission error names its "Certificates" items, not a TLS problem.
    npm_denied = "The NPM user may not view: Certificates. Give it at least View permission."
    assert explain_failure(npm_denied) == npm_denied


def test_a_refused_login_is_not_explained_as_no_connection():
    """"Refused" alone is a credential or permission answer; only a refused
    connection is a network problem. The named texts already say what to do."""
    import httpx
    from types import SimpleNamespace

    from integrations import homeassistant, nut, phpipam
    from services.integration_alerts import explain_failure

    req = httpx.Request("GET", "http://system.test/api")
    texts = []
    with pytest.raises(homeassistant.HassError) as exc:
        homeassistant._check(httpx.Response(403, request=req))
    texts.append(str(exc.value))
    with pytest.raises(phpipam.PhpIpamError) as exc:
        phpipam._check(httpx.Response(403, request=req, json={
            "code": 403, "success": False, "message": "Unauthorized"}), "nodeglow")
    texts.append(str(exc.value))
    client = SimpleNamespace(host="ups.test", port=3493, ups_name="rack2")
    texts.append(nut._explain_error("ERR ACCESS-DENIED", client))

    for text in texts:
        assert "refused" in text
        assert explain_failure(text) == text

    assert "No connection" in explain_failure("[Errno 111] Connection refused")
    assert "No connection" in explain_failure("Network is unreachable")


async def test_the_title_does_not_repeat_a_name_it_already_carries(db):
    # NPM, 2026-12-30: "npm: Proxy host offline in NPM: ok2.example.test –
    # proxy host: ok2.example.test". The entity stays part of the dedup key.
    cfg = await _cfg(db)
    offline = {"title": "Proxy host offline in NPM: ok2.example.test",
               "entity": "proxy host: ok2.example.test"}
    for _ in range(2):
        await _ok(db, cfg, offline, DISK)
    titles = sorted(i.title for i in await _incidents(db))
    assert titles == ["nas: Disk error – Slot 3", "nas: Proxy host offline in NPM: ok2.example.test"]


@pytest.mark.parametrize("title, entity, expected", [
    ("Zone a.ch is pending", "zone: a.ch", "x: Zone a.ch is pending"),
    ("Deployment replicas not ready", "deployment: ns/web", "x: Deployment replicas not ready – deployment: ns/web"),
    ("Server web is not running", "server:42", "x: Server web is not running – server:42"),
    ("Disk error", "Slot 3", "x: Disk error – Slot 3"),
    ("Slot 3 failed", "Slot 3", "x: Slot 3 failed"),
    ("Disk error", "", "x: Disk error"),
])
def test_alert_title_drops_only_an_entity_the_title_names(title, entity, expected):
    cfg = type("Cfg", (), {"name": "x"})()
    alert = Alert(severity="warning", title=title, entity=entity)
    assert ia._alert_title(cfg, alert) == expected


def test_alert_title_matches_the_entity_name_as_whole_words_only():
    cfg = type("Cfg", (), {"name": "x"})()
    alert = Alert(severity="warning", title="VM 100 stopped", entity="VM: 1")
    assert ia._alert_title(cfg, alert) == "x: VM 100 stopped – VM: 1"


def test_alert_title_keeps_an_entity_whose_name_is_a_word_of_its_kind():
    # Domain expiry, 2026-12-30: the entry "domain" in "not_a domain" opened
    # "x: Invalid domain entry" without saying which entry was meant.
    cfg = type("Cfg", (), {"name": "x"})()
    alert = Alert(severity="warning", title="Invalid domain entry", entity="invalid domain: domain")
    assert ia._alert_title(cfg, alert) == "x: Invalid domain entry – invalid domain: domain"


@pytest.mark.parametrize("title, entity", [
    # Review of #339: Veeam job and repository names that are words of the title.
    ("Backup job failed", "Backup"),
    ("Repository nearly full", "Repository"),
    ("Backup job failed", "Backup job"),
    ("Datastore offline", "datastore: Datastore"),
])
def test_alert_title_keeps_a_plain_word_name_the_title_wording_contains(title, entity):
    cfg = type("Cfg", (), {"name": "veeam"})()
    alert = Alert(severity="warning", title=title, entity=entity)
    assert ia._alert_title(cfg, alert) == f"veeam: {title} – {entity}"
