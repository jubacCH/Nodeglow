"""The rules list names a rule's source and the dialog says which channels
are set up, instead of type keys and database ids (#277)."""
from tests.test_routers.conftest import make_client


async def _seed(sf):
    from database import PingHost, set_setting
    from models.alert_rule import AlertRule
    from models.integration import IntegrationConfig

    async with sf() as db:
        db.add(PingHost(id=4, name="printer-2og", hostname="printer.lan"))
        db.add(IntegrationConfig(id=1, type="proxmox", name="pve cluster", config_json="{}"))
        for name, stype, sid in (
            ("one host", "ping", 4), ("all hosts", "ping", None), ("one pve", "proxmox", 1),
            ("logs", "syslog", None), ("gone host", "ping", 99), ("odd type", "nosuchtype", None),
        ):
            db.add(AlertRule(name=name, source_type=stype, source_id=sid, field_path="x",
                             operator="gt", threshold="1"))
        await set_setting(db, "webhook_url", "https://example.com/hook")
        await db.commit()


async def test_rules_list_names_the_source_and_instance():
    async with make_client() as (ac, sf):
        await _seed(sf)
        resp = await ac.get("/api/v1/rules")
    assert resp.status_code == 200
    shown = {r["name"]: (r["source_label"], r["source_name"]) for r in resp.json()}
    assert shown == {
        "one host": ("Ping", "printer-2og"),
        "all hosts": ("Ping", None),
        "one pve": ("Proxmox VE", "pve cluster"),
        "logs": ("Syslog", None),
        "gone host": ("Ping", None),
        "odd type": ("nosuchtype", None),
    }


async def test_channels_say_which_are_set_up():
    async with make_client() as (ac, sf):
        await _seed(sf)
        body = (await ac.get("/api/rules/channels")).json()
    assert body["notifications_enabled"] is False
    ready = {c["key"]: c["set_up"] for c in body["channels"]}
    assert len(ready) == 10
    assert [k for k, on in ready.items() if on] == ["webhook"]
