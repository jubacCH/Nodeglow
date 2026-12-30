"""The migration graph has exactly one head.

Parallel branches each chaining a migration onto the same parent leave
several heads after a merge; ``migrate.py`` upgrades to ``head`` and alembic
then refuses ("Multiple head revisions are present") — the backend container
would not start. This catches a forgotten re-chain in CI instead.
"""
from __future__ import annotations

from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

BACKEND = Path(__file__).resolve().parent.parent


def _scripts() -> ScriptDirectory:
    cfg = Config(str(BACKEND / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND / "alembic"))
    return ScriptDirectory.from_config(cfg)


def test_the_migrations_have_a_single_head():
    heads = _scripts().get_heads()
    assert len(heads) == 1, f"several alembic heads, re-chain the migrations: {sorted(heads)}"


def test_every_revision_chains_to_the_base():
    scripts = _scripts()
    revisions = list(scripts.walk_revisions())
    bases = [r.revision for r in revisions if r.down_revision is None]
    assert len(bases) == 1, bases


def test_the_tenancy_revisions_are_linear():
    """044 -> 045 (phase 9) -> 046 (tenant keys) -> 047 (phase 10)
    -> 048 (probe-side integrations P1) -> 049 (speedtest server fields)
    -> 050 (baseline template sample count) -> 051 (user TOTP)
    -> 052 (identity providers) -> 053 (SSO flow results)
    -> 054 (incident relations) -> 055 (install tokens bound to an agent)
    -> 056 (agent deploy over SSH) -> 057 (agent deploy through a probe)
    -> 058 (failing agent self-updates) -> 059 (unmonitored port cleared)
    -> 060 (agent clock offset) -> 061 (agent disk states)
    -> 062 (host ports scanned at) -> 063 (incident actor names)."""
    scripts = _scripts()
    revs = ("045", "046", "047", "048", "049", "050", "051", "052", "053", "054", "055", "056", "057", "058", "059", "060", "061", "062", "063")
    chain = {r: scripts.get_revision(r).down_revision for r in revs}
    assert chain == {"045": "044", "046": "045", "047": "046", "048": "047", "049": "048",
                     "050": "049", "051": "050", "052": "051", "053": "052",
                     "054": "053", "055": "054", "056": "055", "057": "056", "058": "057", "059": "058", "060": "059",
                     "061": "060", "062": "061", "063": "062"}
    assert list(scripts.get_heads()) == ["063"]
