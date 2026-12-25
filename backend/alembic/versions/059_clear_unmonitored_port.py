"""Clear the port that unmonitoring a discovered port left on web hosts.

Up to 2.0.0, monitoring a discovered port added a plain ``tcp`` check and put
the port into the host's empty port field; unmonitoring removed the ``tcp``
check but left the port. HTTP and HTTPS checks ignored the field then, so the
leftover did nothing. They use it now, and such a host would suddenly be
checked on e.g. port 22 and show as down right after the upgrade.

The field is cleared only where the audit log shows that it came from a
discovered port that was unmonitored since: the host has an http/https check,
no plain ``tcp`` check, and its last port change is a ``host.monitor.port`` of
that very port (not one the operator had already entered), followed by a
``host.unmonitor.port``. A port changed through the edit API (``host.update``
with a port change) stays. ``host.create`` and the legacy edit form log no
port, so a port entered there and then monitored and unmonitored as a
discovered port is cleared too; the web check then runs on 80/443 as it did in
2.0.0. Without audit entries nothing is changed; such a host's web check then
uses the port, and a wrong one shows as a failed check with the port in the
error.

Data only, no schema change; the downgrade leaves the field empty (the old
code ignored it on these hosts). ``audit_logs`` and ``ping_hosts`` are under
forced RLS, so this runs in the system scope.

Revision ID: 059
Revises: 058
"""
import json

import sqlalchemy as sa
from alembic import op

revision = "059"
down_revision = "058"
branch_labels = None
depends_on = None

_WEB = {"http", "https"}
_ACTIONS = ("host.monitor.port", "host.unmonitor.port", "host.update")


def _types(check_type) -> set[str]:
    return {t.strip().lower() for t in (check_type or "").split(",") if t.strip()}


def _details(raw) -> dict:
    try:
        data = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _left_by_unmonitor(port: int, events) -> bool:
    """Whether ``port`` was put there by a monitor that was undone since.

    ``events``: (action, details) of the host in log order.
    """
    known = None       # the port field as far as an edit shows it
    from_monitor = False
    undone = False
    for action, details in events:
        if action == "host.update":
            change = (details.get("changes") or {}).get("port")
            if isinstance(change, dict):
                known = change.get("to")
                from_monitor = False
                undone = False
        elif action == "host.monitor.port":
            if details.get("port") != port:
                continue
            if from_monitor:
                undone = False  # monitored again
            elif known in (None, 0):
                # 2.0.0 filled the field only when it was empty.
                from_monitor, undone, known = True, False, port
        elif action == "host.unmonitor.port" and from_monitor:
            undone = True
    return from_monitor and undone


def _clear(bind) -> list[int]:
    if bind.dialect.name == "postgresql":
        bind.execute(sa.text("SELECT set_config('nodeglow.system', 'on', true)"))
    hosts = [
        (host_id, port)
        for host_id, check_type, port in bind.execute(sa.text(
            "SELECT id, check_type, port FROM ping_hosts WHERE port IS NOT NULL AND port <> 0"
        )).all()
        if _types(check_type) & _WEB and "tcp" not in _types(check_type)
    ]
    cleared = []
    for host_id, port in hosts:
        events = [
            (action, _details(raw))
            for action, raw in bind.execute(sa.text(
                "SELECT action, details FROM audit_logs WHERE target_type = 'host' "
                "AND target_id = :h AND action IN :actions ORDER BY id"
            ).bindparams(sa.bindparam("actions", expanding=True)),
                {"h": host_id, "actions": list(_ACTIONS)}).all()
        ]
        if _left_by_unmonitor(port, events):
            bind.execute(sa.text("UPDATE ping_hosts SET port = NULL WHERE id = :h AND port = :p"),
                         {"h": host_id, "p": port})
            cleared.append(host_id)
    return cleared


def upgrade() -> None:
    _clear(op.get_bind())


def downgrade() -> None:
    pass
