"""Failing agent self-updates (issue #204).

``agents.update_status``: the last report of an agent whose self-update keeps
failing, JSON {error, failed_since, attempts}; NULL while updates work.

Revision ID: 058
Revises: 057
"""
import sqlalchemy as sa
from alembic import op

revision = "058"
down_revision = "057"
branch_labels = None
depends_on = None


def _has_column(table: str, column: str) -> bool:
    return column in {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    if not _has_column("agents", "update_status"):
        op.add_column("agents", sa.Column("update_status", sa.Text(), nullable=True))


def downgrade() -> None:
    if _has_column("agents", "update_status"):
        with op.batch_alter_table("agents") as batch:
            batch.drop_column("update_status")
