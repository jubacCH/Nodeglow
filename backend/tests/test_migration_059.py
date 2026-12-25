"""Migration 059 clears the port that unmonitoring a discovered port left behind."""
import importlib.util
import json
from pathlib import Path

import sqlalchemy as sa

_PATH = Path(__file__).resolve().parent.parent / "alembic" / "versions" / "059_clear_unmonitored_port.py"


def _module():
    spec = importlib.util.spec_from_file_location("m059", _PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _monitor(port):
    return ("host.monitor.port", {"port": port})


def _unmonitor(port):
    return ("host.unmonitor.port", {"port": port})


def _edit(old, new):
    return ("host.update", {"changes": {"port": {"from": old, "to": new}}})


def _types(old, new):
    return ("host.update", {"changes": {"check_type": {"from": old, "to": new}}})


# host id -> (check_type, port, audit events in order, port after the upgrade)
_HOSTS = {
    # The 2.0.0 leftover: monitored 22 into an empty field, then unmonitored.
    1: ("https", 22, [_monitor(22), _unmonitor(22)], None),
    2: ("http,icmp", 3306, [_monitor(3306), ("host.update", {"changes": {"name": {"from": "a", "to": "b"}}}),
                            _unmonitor(3306)], None),
    # Monitored 22 and 80 (the second added nothing), then unmonitored 80.
    3: ("https", 22, [_monitor(22), _monitor(80), _unmonitor(80)], None),
    # Still monitored: the plain tcp check owns the port.
    4: ("https,tcp", 22, [_monitor(22)], 22),
    # The operator entered the port; monitoring the same port did not set it.
    5: ("https", 8443, [_edit(None, 8443), _monitor(8443), _unmonitor(8443)], 8443),
    # Entered by the operator after the unmonitor.
    6: ("https", 8443, [_monitor(22), _unmonitor(22), _edit(22, 8443)], 8443),
    # Monitored again after the unmonitor: the last word is a monitor.
    7: ("http", 22, [_monitor(22), _unmonitor(22), _monitor(22)], 22),
    # No audit history: left alone.
    8: ("https", 22, [], 22),
    # No web check yet: a web check added later would take the leftover port.
    9: ("icmp", 22, [_monitor(22), _unmonitor(22)], None),
    # The field holds another port than the one that was monitored.
    10: ("https", 8080, [_monitor(22), _unmonitor(22)], 8080),
    # 2.0.0 checks card: the TCP check removed (no unmonitor in the log).
    11: ("https", 22, [_monitor(22), _types("https,tcp", "https")], None),
    # 2.0.0 checks card: a second port added, the plain tcp became tcp:22.
    12: ("https,tcp:22,tcp:3306", 22, [_monitor(22), _types("https,tcp", "https,tcp:22,tcp:3306")], None),
    # Created with a plain tcp check (no monitor), later switched to https.
    13: ("https", 8443, [_types("tcp", "https")], None),
    # The operator set the port after dropping tcp.
    14: ("https", 8443, [_types("https,tcp", "https"), _edit(22, 8443)], 8443),
    # Dropped and set in the same edit.
    15: ("https", 8443, [("host.update", {"changes": {"check_type": {"from": "https,tcp", "to": "https"},
                                                      "port": {"from": 22, "to": 8443}}})], 8443),
    # Dropped, then a plain tcp added again: the field is that check's again.
    16: ("https", 22, [_types("https,tcp", "https"), _types("https", "https,tcp"),
                       ("host.update", {"changes": {"name": {"from": "a", "to": "b"}}})], 22),
    # A check type change that never had a plain tcp.
    17: ("https", 8443, [_types("http", "https")], 8443),
    # Dropped, then monitored again (2.0.0 added a plain tcp) and the field kept.
    18: ("https", 22, [_types("https,tcp", "https"), _monitor(3306)], 22),
    # 2.0.0 checks card on a host without a web check: the TCP check removed.
    19: ("icmp", 22, [_monitor(22), _types("icmp,tcp", "icmp")], None),
    # No web check, the port entered by the operator: it stays.
    20: ("icmp", 8443, [_edit(None, 8443)], 8443),
    # Dropped with port 22 known, later set to 8443 through the unlogged legacy edit form: it stays.
    21: ("https", 8443, [_edit(None, 22), _types("https,tcp", "https")], 8443),
    # Dropped with the port unknown (host.create logs none): cleared, the log cannot tell.
    22: ("https,icmp", 8443, [_types("https,icmp,tcp", "https,icmp")], None),
}


def _db():
    engine = sa.create_engine("sqlite://")
    with engine.begin() as c:
        c.execute(sa.text("CREATE TABLE ping_hosts (id INTEGER PRIMARY KEY, check_type TEXT, port INTEGER)"))
        c.execute(sa.text("CREATE TABLE audit_logs (id INTEGER PRIMARY KEY AUTOINCREMENT, action TEXT, "
                          "target_type TEXT, target_id INTEGER, details TEXT)"))
        for host_id, (check_type, port, events, _) in _HOSTS.items():
            c.execute(sa.text("INSERT INTO ping_hosts VALUES (:i, :c, :p)"),
                      {"i": host_id, "c": check_type, "p": port})
        # Interleave the hosts' events, as a real log would.
        for step in range(max(len(e) for _, _, e, _ in _HOSTS.values())):
            for host_id, (_, _, events, _) in _HOSTS.items():
                if step < len(events):
                    action, details = events[step]
                    c.execute(sa.text("INSERT INTO audit_logs (action, target_type, target_id, details) "
                                      "VALUES (:a, 'host', :t, :d)"),
                              {"a": action, "t": host_id, "d": json.dumps(details)})
        # Another target type with the same id must not count.
        c.execute(sa.text("INSERT INTO audit_logs (action, target_type, target_id, details) "
                          "VALUES ('host.update', 'integration', 1, :d)"),
                  {"d": json.dumps({"changes": {"port": {"from": None, "to": 22}}})})
    return engine


def test_upgrade_clears_only_ports_left_by_an_unmonitor():
    mod, engine = _module(), _db()
    with engine.begin() as c:
        cleared = mod._clear(c)
        ports = dict(c.execute(sa.text("SELECT id, port FROM ping_hosts")).all())
    assert ports == {h: after for h, (_, _, _, after) in _HOSTS.items()}
    assert sorted(cleared) == [1, 2, 3, 9, 11, 12, 13, 19, 22]


def test_upgrade_is_idempotent():
    mod, engine = _module(), _db()
    with engine.begin() as c:
        mod._clear(c)
        assert mod._clear(c) == []


def test_unreadable_details_are_ignored():
    mod = _module()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as c:
        c.execute(sa.text("CREATE TABLE ping_hosts (id INTEGER PRIMARY KEY, check_type TEXT, port INTEGER)"))
        c.execute(sa.text("CREATE TABLE audit_logs (id INTEGER PRIMARY KEY, action TEXT, "
                          "target_type TEXT, target_id INTEGER, details TEXT)"))
        c.execute(sa.text("INSERT INTO ping_hosts VALUES (1, 'https', 22)"))
        c.execute(sa.text("INSERT INTO audit_logs VALUES (1, 'host.monitor.port', 'host', 1, 'not json'), "
                          "(2, 'host.unmonitor.port', 'host', 1, NULL)"))
        assert mod._clear(c) == []
