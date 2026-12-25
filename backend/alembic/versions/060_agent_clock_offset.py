"""An agent whose clock is off (issue #208).

``agents.clock_offset_seconds``: how far the agent's clock is off, as its
last log batch showed (positive: ahead); NULL while it is within the
tolerance.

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


def upgrade() -> None:
    if not _has_column("agents", "clock_offset_seconds"):
        op.add_column("agents", sa.Column("clock_offset_seconds", sa.Integer(), nullable=True))


def downgrade() -> None:
    if _has_column("agents", "clock_offset_seconds"):
        with op.batch_alter_table("agents") as batch:
            batch.drop_column("clock_offset_seconds")
