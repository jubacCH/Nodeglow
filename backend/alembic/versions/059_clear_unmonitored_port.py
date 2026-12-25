"""Clear the port a removed plain tcp check left behind.

Up to 2.0.0, monitoring a discovered port added a plain ``tcp`` check and put
the port into the host's empty port field; unmonitoring removed the ``tcp``
check but left the port. HTTP and HTTPS checks ignored the field then, so the
leftover did nothing. They use it now, and such a host would suddenly be
checked on e.g. port 22 and show as down right after the upgrade, or as soon
as a web check is added to a host that has none yet.

The field is cleared only where the audit log shows that it came from a
discovered port that was unmonitored since: the host has no plain ``tcp``
check (whether or not it has a web check yet), and its last port change is a ``host.monitor.port`` of
that very port (not one the operator had already entered), followed by a
``host.unmonitor.port``. A port changed through the edit API (``host.update``
with a port change) stays. ``host.create`` and the legacy edit form log no
port, so a port entered there and then monitored and unmonitored as a
discovered port is cleared too; the web check then runs on 80/443 as it did in
2.0.0.

The same goes for a ``host.update`` whose check type change took out the
plain ``tcp`` check (the host page's checks card removes it, or turns it into
``tcp:PORT``, and leaves the port): the port belonged to that check, and the
web check ignored it in 2.0.0. No other check reads the field without a
plain ``tcp`` (``tcp:PORT`` carries its own port). A later port change, a monitor, or a change
that adds a plain ``tcp`` again ends that. Bulk edits log no previous check
type and are not considered. If the log shows the port at that edit and the
field holds another one now, the port was set since through a route that logs
none (the legacy edit form) and stays. If the log does not show it (a port
from ``host.create``), the field is cleared, even if the legacy edit form set
another port after that edit: the log cannot tell the two apart. The 2.0.0 UI
does not use that form, and 2.0.0 ignored the field on web checks.

Without audit entries nothing is changed; such a host's web check then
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
    """Whether ``port`` is a leftover of a plain ``tcp`` check removed since.

    ``events``: (action, details) of the host in log order.
    """
    known = None       # the port field as far as an edit shows it
    from_monitor = False
    undone = False
    dropped = False    # an edit took out the plain tcp check that owned the field
    dropped_port = None  # the field at that edit, as far as known
    for action, details in events:
        if action == "host.update":
            changes = details.get("changes") or {}
            change = changes.get("port")
            if isinstance(change, dict):
                known = change.get("to")
                from_monitor = undone = dropped = False
                continue
            types = changes.get("check_type")
            if isinstance(types, dict):
                had, has = "tcp" in _types(types.get("from")), "tcp" in _types(types.get("to"))
                if had and not has:
                    # The checks card (and the API) removed the plain tcp
                    # check, or turned it into tcp:PORT, and left its port.
                    dropped, dropped_port = True, known
                elif has:
                    dropped = False
        elif action == "host.monitor.port":
            dropped = False  # 2.0.0 added a plain tcp check, which owns the field again
            if details.get("port") != port:
                continue
            if from_monitor:
                undone = False  # monitored again
            elif known in (None, 0):
                # 2.0.0 filled the field only when it was empty.
                from_monitor, undone, known = True, False, port
        elif action == "host.unmonitor.port" and from_monitor:
            undone = True
    if dropped and dropped_port not in (None, 0) and dropped_port != port:
        # The field was changed since, through a route that logs no port
        # (the legacy edit form): that port is the operator's.
        dropped = False
    return dropped or (from_monitor and undone)


def _clear(bind) -> list[int]:
    if bind.dialect.name == "postgresql":
        bind.execute(sa.text("SELECT set_config('nodeglow.system', 'on', true)"))
    hosts = [
        (host_id, port)
        for host_id, check_type, port in bind.execute(sa.text(
            "SELECT id, check_type, port FROM ping_hosts WHERE port IS NOT NULL AND port <> 0"
        )).all()
        if "tcp" not in _types(check_type)
    ]
    if not hosts:
        return []
    # One pass over the log for all hosts: audit_logs has no index on the
    # target, so a query per host would scan the whole table each time.
    events: dict[int, list] = {host_id: [] for host_id, _ in hosts}
    for target_id, action, raw in bind.execute(sa.text(
        "SELECT target_id, action, details FROM audit_logs WHERE target_type = 'host' "
        "AND action IN :actions ORDER BY id"
    ).bindparams(sa.bindparam("actions", expanding=True)), {"actions": list(_ACTIONS)}):
        if target_id in events:
            events[target_id].append((action, _details(raw)))
    cleared = []
    for host_id, port in hosts:
        if _left_by_unmonitor(port, events[host_id]):
            bind.execute(sa.text("UPDATE ping_hosts SET port = NULL WHERE id = :h AND port = :p"),
                         {"h": host_id, "p": port})
            cleared.append(host_id)
    return cleared


def upgrade() -> None:
    _clear(op.get_bind())


def downgrade() -> None:
    pass
