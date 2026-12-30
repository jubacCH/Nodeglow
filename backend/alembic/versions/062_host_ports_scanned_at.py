"""When a host's ports were last scanned (issue #260).

``ping_hosts.ports_scanned_at``: end of the last port discovery scan. NULL
until the first scan, so the host page can say "not scanned yet" instead of
"no open ports found".

Revision ID: 062
Revises: 061
"""
import sqlalchemy as sa
from alembic import op

revision = "062"
down_revision = "061"
branch_labels = None
depends_on = None


def _has_column(table: str, column: str) -> bool:
    return column in {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    if not _has_column("ping_hosts", "ports_scanned_at"):
        op.add_column("ping_hosts", sa.Column("ports_scanned_at", sa.DateTime(), nullable=True))
    # Hosts that already have scan results were scanned at least once; the
    # newest last_seen is the closest known time of that scan.
    op.execute(
        "UPDATE ping_hosts SET ports_scanned_at = ("
        " SELECT MAX(dp.last_seen) FROM discovered_ports dp"
        " WHERE dp.host_id = ping_hosts.id AND dp.tenant_id = ping_hosts.tenant_id)"
        " WHERE ports_scanned_at IS NULL"
    )


def downgrade() -> None:
    if _has_column("ping_hosts", "ports_scanned_at"):
        with op.batch_alter_table("ping_hosts") as batch:
            batch.drop_column("ports_scanned_at")
