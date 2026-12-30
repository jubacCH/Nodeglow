"""Incidents name the user, not the session's stand-in API key (issue #264).

A browser session acts through a stand-in key called ``session:<user>``,
and acknowledge, resolve and feedback stored that name: the incident said
"Acknowledged by session:admin". Strip the prefix from the stored actors
and from the timeline texts that quoted it.

Data only, no schema change. ``incidents`` and ``incident_events`` are under
forced RLS, so this runs in the system scope.

Revision ID: 063
Revises: 062
"""
import sqlalchemy as sa
from alembic import op

revision = "063"
down_revision = "062"
branch_labels = None
depends_on = None

_PREFIX = "session:"


def _strip(conn) -> None:
    if conn.dialect.name == "postgresql":
        conn.execute(sa.text("SELECT set_config('nodeglow.system', 'on', true)"))
    start = len(_PREFIX) + 1
    for column in ("acknowledged_by", "feedback_by"):
        conn.execute(sa.text(
            f"UPDATE incidents SET {column} = SUBSTR({column}, {start})"
            f" WHERE {column} LIKE '{_PREFIX}%'"
        ))
    conn.execute(sa.text(
        "UPDATE incident_events SET summary = REPLACE(summary, 'by session:', 'by ')"
        " WHERE event_type IN ('acknowledged', 'resolved', 'feedback')"
        " AND summary LIKE '%by session:%'"
    ))


def upgrade() -> None:
    _strip(op.get_bind())


def downgrade() -> None:
    # The user names are what the rows should have held; nothing to restore.
    pass
