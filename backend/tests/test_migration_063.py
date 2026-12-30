"""Migration 063 names the user instead of the session's stand-in key (#264)."""
import importlib.util
from pathlib import Path

import sqlalchemy as sa

_PATH = Path(__file__).resolve().parent.parent / "alembic" / "versions" / "063_incident_actor_names.py"


def _module():
    spec = importlib.util.spec_from_file_location("m063", _PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _db():
    engine = sa.create_engine("sqlite://")
    with engine.begin() as c:
        c.execute(sa.text("CREATE TABLE incidents (id INTEGER PRIMARY KEY, acknowledged_by TEXT, feedback_by TEXT)"))
        c.execute(sa.text("CREATE TABLE incident_events (id INTEGER PRIMARY KEY, event_type TEXT, summary TEXT)"))
        c.execute(sa.text(
            "INSERT INTO incidents VALUES (1, 'session:admin', 'session:ops'), "
            "(2, 'pager-bridge', NULL), (3, 'Ana Oncall (PagerDuty)', 'admin'), (4, NULL, NULL)"))
        c.execute(sa.text(
            "INSERT INTO incident_events VALUES "
            "(1, 'acknowledged', 'Acknowledged by session:admin'), "
            "(2, 'resolved', 'Resolved via API by session:admin'), "
            "(3, 'feedback', 'Labeled ''noise'' by session:ops'), "
            "(4, 'syslog_error', 'sshd: closed by session:x'), "
            "(5, 'acknowledged', 'Acknowledged by Ana Oncall (PagerDuty)')"))
    return engine


def test_upgrade_strips_the_session_prefix_only():
    mod, engine = _module(), _db()
    with engine.begin() as c:
        mod._strip(c)
        mod._strip(c)  # idempotent
        incidents = c.execute(sa.text("SELECT id, acknowledged_by, feedback_by FROM incidents ORDER BY id")).all()
        events = dict(c.execute(sa.text("SELECT id, summary FROM incident_events")).all())
    assert incidents == [(1, "admin", "ops"), (2, "pager-bridge", None),
                         (3, "Ana Oncall (PagerDuty)", "admin"), (4, None, None)]
    assert events == {1: "Acknowledged by admin", 2: "Resolved via API by admin",
                      3: "Labeled 'noise' by ops", 4: "sshd: closed by session:x",
                      5: "Acknowledged by Ana Oncall (PagerDuty)"}
