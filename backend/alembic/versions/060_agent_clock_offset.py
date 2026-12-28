"""An agent whose clock is off (issue #208).

``agents.clock_offset_seconds``: how far the agent's clock is off, as its
last log batch showed (positive: ahead); NULL while it is within the
tolerance. ``agents.clock_suspect_seconds``: a first batch that looked
off, waiting for a second one to agree. ``agents.clock_ok_at``: when a
batch was last within the tolerance, which holds off a suspicion for some
hours. ``agents.previous_seen``: the
heartbeat before ``last_seen``, which bounds how old a batch's lines can be.

Revision ID: 060
Revises: 059
"""
import sqlalchemy as sa
from alembic import op

revision = "060"
down_revision = "059"
branch_labels = None
depends_on = None


def _has_column(table: str, column: str) -> bool:
    return column in {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


_COLUMNS = (
    ("clock_offset_seconds", sa.Integer),
    ("clock_suspect_seconds", sa.Integer),
    ("clock_ok_at", sa.DateTime),
    ("previous_seen", sa.DateTime),
)


def upgrade() -> None:
    for name, type_ in _COLUMNS:
        if not _has_column("agents", name):
            op.add_column("agents", sa.Column(name, type_(), nullable=True))


def downgrade() -> None:
    present = [name for name, _ in _COLUMNS if _has_column("agents", name)]
    if present:
        with op.batch_alter_table("agents") as batch:
            for name in present:
                batch.drop_column(name)
