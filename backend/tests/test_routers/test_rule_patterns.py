"""Regular expressions in alert rules and the predictor blacklist
(utils.user_regex): matched with RE2, unusable patterns refused on save."""
import time

import pytest
from sqlalchemy import func, select

from tests.test_routers.conftest import make_client

LONG_INPUT = "a" * 38 + "!"
NESTED = r"^(a|aa)+$"


def test_regex_operators():
    from services.rules import OPERATORS

    regex, not_regex = OPERATORS["regex"][1], OPERATORS["not_regex"][1]
    assert regex("web-01 down", r"web-\d+") is True
    assert regex("db-01 down", r"web-\d+") is False
    assert not_regex("db-01 down", r"web-\d+") is True
    assert not_regex("web-01 down", r"web-\d+") is False
    # Case-sensitive, like ClickHouse match() for syslog rules.
    assert regex("WEB-01", r"web") is False
    assert regex("WEB-01", r"(?i)web") is True


def test_unusable_pattern_matches_neither_way():
    from services.rules import OPERATORS

    for pattern in (r"[unclosed", r"(?<=x)y", r"(a)\1", "a" * 1001):
        assert OPERATORS["regex"][1]("xy", pattern) is False
        assert OPERATORS["not_regex"][1]("xy", pattern) is False


@pytest.mark.parametrize("op", ["regex", "not_regex"])
def test_regex_operators_take_linear_time(op):
    from services.rules import OPERATORS

    started = time.monotonic()
    OPERATORS[op][1](LONG_INPUT * 1000, NESTED)
    assert time.monotonic() - started < 1.0


def test_problem_names_the_reason():
    from utils import user_regex

    assert user_regex.problem(r"web-\d+") is None
    assert user_regex.problem(r"(?<=x)y")
    assert "1000" in user_regex.problem("a" * 1001)


async def _rule_count(sf):
    from models.alert_rule import AlertRule

    async with sf() as db:
        return (await db.execute(select(func.count()).select_from(AlertRule))).scalar_one()


def _rule_form(**extra):
    return {"name": "r", "source_type": "ping", "field_path": "host",
            "operator": "regex", **extra}


async def test_add_rule_refuses_unusable_pattern():
    async with make_client() as (ac, sf):
        resp = await ac.post("/rules/add", data=_rule_form(threshold=r"(?<=x)y"))
        assert resp.status_code == 400
        assert resp.json()["code"] == "invalid_regex"
        assert await _rule_count(sf) == 0

        resp = await ac.post("/rules/add", data=_rule_form(threshold=r"web-\d+"))
        assert resp.status_code == 303
        assert await _rule_count(sf) == 1


async def test_edit_rule_refuses_unusable_pattern():
    from models.alert_rule import AlertRule

    async with make_client() as (ac, sf):
        resp = await ac.post("/rules/add", data=_rule_form(threshold=r"web-\d+"))
        assert resp.status_code == 303
        async with sf() as db:
            rule_id = (await db.execute(select(AlertRule.id))).scalar_one()

        resp = await ac.post(f"/rules/{rule_id}/edit", data=_rule_form(threshold=r"(a)\1"))
        assert resp.status_code == 400
        assert resp.json()["code"] == "invalid_regex"
        async with sf() as db:
            assert (await db.get(AlertRule, rule_id)).threshold == r"web-\d+"


async def test_rule_dry_run_refuses_unusable_pattern():
    async with make_client() as (ac, _sf):
        resp = await ac.post("/api/rules/test", json={
            "source_type": "ping", "field_path": "host", "operator": "not_regex",
            "threshold": r"[unclosed",
        })
        assert resp.status_code == 400
        assert resp.json()["code"] == "invalid_regex"


async def test_blacklist_takes_linear_time(db):
    import json

    from database import set_setting
    from services.predictor_config import get_blacklist_regexes, is_template_blacklisted

    await set_setting(db, "predictor_template_blacklist", json.dumps([NESTED, r"(?=x)", "udhcpc"]))
    regexes = await get_blacklist_regexes(db)
    assert len(regexes) == 2  # the lookahead is skipped
    started = time.monotonic()
    assert not is_template_blacklisted(LONG_INPUT * 1000, regexes)
    assert time.monotonic() - started < 1.0
    assert is_template_blacklisted("UDHCPC[1]: lease", regexes)


def test_unusable_pattern_failure_is_cached():
    from utils import user_regex

    user_regex._compiled.cache_clear()
    for _ in range(3):
        assert user_regex.problem(r"(a)\1")
        assert user_regex.search(r"(a)\1", "aa") is None
    info = user_regex._compiled.cache_info()
    assert info.misses == 1 and info.hits == 5
    # Keyword and positional calls share one cache entry.
    user_regex.compile_pattern(r"web", ignore_case=True)
    user_regex.compile_pattern(r"web", True)
    assert user_regex._compiled.cache_info().misses == 2


async def _store_rule(sf, **fields):
    """A rule written directly, as one saved before RE2 matching would be."""
    from models.alert_rule import AlertRule

    async with sf() as db:
        rule = AlertRule(name=fields.pop("name", "legacy"), source_type="ping",
                         field_path="host", **fields)
        db.add(rule)
        await db.commit()
        return rule.id


async def test_stored_unusable_pattern_is_reported_once(caplog):
    import logging

    from services import rules as rules_svc

    rules_svc._reported_patterns.clear()
    async with make_client() as (_ac, sf):
        rule_id = await _store_rule(sf, name="lookbehind", operator="regex",
                                    threshold=r"(?<!test-)web-\d+")
        with caplog.at_level(logging.WARNING, logger="services.rules"):
            for _ in range(3):
                async with sf() as db:
                    assert await rules_svc.evaluate_rules(db) == 0
        warnings = [r for r in caplog.records
                    if r.name == "services.rules" and "cannot be used" in r.getMessage()]
        assert len(warnings) == 1
        message = warnings[0].getMessage()
        assert f"Rule {rule_id} (lookbehind)" in message
        assert "invalid perl operator: (?<!" in message, message


async def test_rules_list_names_unusable_pattern():
    async with make_client() as (ac, sf):
        bad = await _store_rule(sf, operator="not_regex", threshold=r"(a)\1")
        good = await _store_rule(sf, operator="regex", threshold=r"web-\d+")
        plain = await _store_rule(sf, operator="contains", threshold=r"(a)\1")
        resp = await ac.get("/api/v1/rules")
        assert resp.status_code == 200
        errors = {r["id"]: r["pattern_error"] for r in resp.json()}
        assert errors[bad]
        assert errors[good] is None
        assert errors[plain] is None


async def test_settings_save_refuses_unusable_blacklist_pattern():
    import json

    from database import get_setting

    form = {"site_name": "N", "ping_interval": "60", "proxmox_interval": "60",
            "ping_retention": "30", "proxmox_retention": "7", "anomaly_threshold": "2",
            "timezone": "UTC", "integration_retention": "7"}
    async with make_client() as (ac, sf):
        resp = await ac.post("/settings/save", headers={"accept": "application/json"}, data={
            **form, "site_name": "Changed",
            "predictor_template_blacklist": json.dumps(["udhcpc", r"(?=x)lease"]),
        })
        assert resp.status_code == 400
        body = resp.json()
        assert body["code"] == "invalid_regex"
        assert "(?=x)lease" in body["error"]
        async with sf() as db:
            assert await get_setting(db, "predictor_template_blacklist", "") == ""
            assert await get_setting(db, "site_name", "") != "Changed"

        resp = await ac.post("/settings/save", headers={"accept": "application/json"}, data={
            **form, "predictor_template_blacklist": json.dumps(["udhcpc", r"lease \d+"]),
        })
        assert resp.status_code == 200, resp.text
        async with sf() as db:
            assert json.loads(await get_setting(db, "predictor_template_blacklist", "")) == [
                "udhcpc", r"lease \d+"]
