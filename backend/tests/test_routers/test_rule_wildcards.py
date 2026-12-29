"""Alert rule field paths with '*': the condition holds for any list item
(no item, for the negated operators), not only for the first one."""
import json
from unittest.mock import AsyncMock, patch

import pytest

from tests.test_routers.conftest import make_client

# Three series; only the later ones are above 1.
PROM = {"preview": [
    {"name": "node_load1", "value": 0.42},
    {"name": "node_filesystem_avail_bytes", "labels": {"mountpoint": "/"}, "value": 5.2e9},
    {"name": "node_temp_celsius", "value": 51},
]}


def test_extract_matches_expands_every_item():
    from services.rules import extract_matches

    assert extract_matches(PROM, "preview.*.value") == [
        ("preview.0.value", 0.42), ("preview.1.value", 5.2e9), ("preview.2.value", 51)]
    # Items without the field are left out, nested wildcards expand too.
    data = {"hosts": [{"disks": [{"t": 40}, {"t": 70}]}, {"x": 1}, {"disks": [{"t": 65}]}]}
    assert extract_matches(data, "hosts.*.disks.*.t") == [
        ("hosts.0.disks.0.t", 40), ("hosts.0.disks.1.t", 70), ("hosts.2.disks.0.t", 65)]
    assert extract_matches(data, "hosts.0.disks.1.t") == [("hosts.0.disks.1.t", 70)]
    assert extract_matches(data, "hosts.*.missing") == []
    assert extract_matches({"a": 1}, "a.*") == []


def test_extract_field_keeps_first_match():
    from services.rules import extract_field

    assert extract_field(PROM, "preview.*.value") == 0.42
    assert extract_field({"d": [{}, {"t": 3}]}, "d.*.t") == 3
    assert extract_field(PROM, "preview.*.nope") is None


def test_wildcard_triggers_on_a_later_item():
    from services.rules import evaluate_condition

    cond = evaluate_condition(PROM, "preview.*.value", "gt", "1")
    assert cond.triggered
    assert cond.path == "preview.1.value"
    assert cond.value == 5.2e9
    assert [p for p, _ in cond.hits] == ["preview.1.value", "preview.2.value"]
    assert cond.describe("gt", "1") == "preview.1.value = 5200000000.0 (greater than 1), 1 more item"

    cond = evaluate_condition(PROM, "preview.*.value", "gt", "1e12")
    assert not cond.triggered
    assert cond.describe("gt", "1e12") == "no item of 3 meets the condition (greater than 1e12)"


@pytest.mark.parametrize("op, threshold, text", [
    ("is_true", None, "no item of 2 meets the condition (is true)"),
    ("contains", "zz", "no item of 2 meets the condition (contains zz)"),
    ("regex", "^z", "no item of 2 meets the condition (matches regex ^z)"),
    ("gte", "51", "no item of 2 meets the condition (greater or equal 51)"),
])
def test_wildcard_no_match_wording(op, threshold, text):
    from services.rules import evaluate_condition

    data = {"d": [{"v": "", "s": "abc"}, {"v": 0, "s": "def"}]}
    field = "d.*.v" if op in ("is_true", "gte") else "d.*.s"
    cond = evaluate_condition(data, field, op, threshold)
    assert not cond.triggered
    assert cond.describe(op, threshold) == text


@pytest.mark.parametrize("op, threshold, triggered", [
    # "no item" for the negated operators
    ("ne", "node_temp_celsius", False),
    ("ne", "node_cpu", True),
    ("not_contains", "temp", False),
    ("not_contains", "cpu", True),
    ("not_regex", r"^node_load\d$", False),
    ("not_regex", r"^node_cpu", True),
    # "any item" for the others
    ("eq", "node_temp_celsius", True),
    ("contains", "filesystem", True),
    ("regex", r"_celsius$", True),
    ("eq", "node_cpu", False),
])
def test_wildcard_operator_semantics(op, threshold, triggered):
    from services.rules import evaluate_condition

    cond = evaluate_condition(PROM, "preview.*.name", op, threshold)
    assert cond.triggered is triggered


def test_negated_wildcard_names_the_blocking_item():
    from services.rules import evaluate_condition

    cond = evaluate_condition(PROM, "preview.*.name", "not_contains", "temp")
    assert cond.describe("not_contains", "temp") == "preview.2.name = node_temp_celsius (contains temp)"


def test_without_wildcard_negated_operators_are_unchanged():
    from services.rules import evaluate_condition

    assert evaluate_condition(PROM, "preview.0.name", "ne", "x").triggered
    assert not evaluate_condition(PROM, "preview.0.name", "ne", "node_load1").triggered
    assert evaluate_condition(PROM, "preview.5.name", "ne", "x") is None
    assert evaluate_condition(PROM, "preview.0.name", "bogus", "x") is None


async def _store_snapshot(sf, data, entity_type="prometheus", entity_id=7):
    from models.integration import Snapshot

    async with sf() as db:
        db.add(Snapshot(entity_type=entity_type, entity_id=entity_id, ok=True,
                        data_json=json.dumps(data)))
        await db.commit()


async def test_dry_run_reports_matching_item():
    async with make_client() as (ac, sf):
        await _store_snapshot(sf, PROM)
        resp = await ac.post("/api/rules/test", json={
            "source_type": "prometheus", "source_id": 7,
            "field_path": "preview.*.value", "operator": "gt", "threshold": "1",
        })
        assert resp.status_code == 200
        body = resp.json()
        assert body["would_trigger"] is True
        assert body["matched_path"] == "preview.1.value"
        assert body["current_value"] == 5.2e9
        assert body["items_checked"] == 3
        assert [m["path"] for m in body["matches"]] == ["preview.1.value", "preview.2.value"]
        assert "preview.1.value = 5200000000.0" in body["detail"]

        resp = await ac.post("/api/rules/test", json={
            "source_type": "prometheus", "source_id": 7,
            "field_path": "preview.*.missing", "operator": "gt", "threshold": "1",
        })
        assert resp.json()["would_trigger"] is False
        assert "not found" in resp.json()["detail"]


async def test_rule_run_fires_on_later_item_and_names_it():
    from models.alert_rule import AlertRule
    from services import rules as rules_svc

    async with make_client() as (_ac, sf):
        await _store_snapshot(sf, PROM)
        async with sf() as db:
            rule = AlertRule(name="load", source_type="prometheus", source_id=7,
                             field_path="preview.*.value", operator="gt", threshold="1",
                             required_consecutive=1, cooldown_minutes=5)
            db.add(rule)
            quiet = AlertRule(name="quiet", source_type="prometheus", source_id=7,
                              field_path="preview.*.value", operator="gt", threshold="1e12",
                              required_consecutive=1, cooldown_minutes=5)
            db.add(quiet)
            await db.commit()
            rule_id = rule.id

        sent = AsyncMock()
        with patch("notifications.notify", sent):
            async with sf() as db:
                assert await rules_svc.evaluate_rules(db) == 1
        sent.assert_awaited_once()
        title, message = sent.await_args.args[:2]
        assert title == "🔴 Incident: Rule: load"
        assert "preview.1.value = 5200000000.0 (greater than 1), 1 more item" in message
        rules_svc._consecutive_matches.pop(rule_id, None)


async def test_message_template_gets_matching_path():
    from models.alert_rule import AlertRule
    from services import rules as rules_svc

    async with make_client() as (_ac, sf):
        await _store_snapshot(sf, PROM)
        async with sf() as db:
            db.add(AlertRule(name="t", source_type="prometheus", source_id=7,
                             field_path="preview.*.value", operator="gte", threshold="51",
                             required_consecutive=1, cooldown_minutes=5,
                             message_template="{field}: {path} is {value}"))
            await db.commit()

        sent = AsyncMock()
        with patch("notifications.notify", sent):
            async with sf() as db:
                assert await rules_svc.evaluate_rules(db) == 1
        assert sent.await_args.args[1] == "preview.*.value: preview.1.value is 5200000000.0"
