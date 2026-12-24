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
