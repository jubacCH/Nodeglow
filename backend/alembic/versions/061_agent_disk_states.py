"""Agent volumes that are nearly full (issue #246).

``agents.disk_states``: the use of each volume the agent reports, judged
against the tenant's disk limits, with the streaks that damp alerts (JSON,
see ``services.agent_disks``). NULL until the first heartbeat with disks.

Revision ID: 061
Revises: 060
"""
import sqlalchemy as sa
from alembic import op

revision = "061"
down_revision = "060"
branch_labels = None
depends_on = None


def _has_column(table: str, column: str) -> bool:
    return column in {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    if not _has_column("agents", "disk_states"):
        op.add_column("agents", sa.Column("disk_states", sa.Text(), nullable=True))


def downgrade() -> None:
    if _has_column("agents", "disk_states"):
        with op.batch_alter_table("agents") as batch:
            batch.drop_column("disk_states")
