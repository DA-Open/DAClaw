"""Store single-turn workspace snapshots and their revocable encrypted bodies."""

from alembic import op
from sqlalchemy import MetaData

from harness.storage.local_device_schema import workspace_snapshot_tables


revision = "0020"
down_revision = "0019"
branch_labels = depends_on = None


def upgrade():
    for table in workspace_snapshot_tables(MetaData()):
        table.create(op.get_bind())


def downgrade():
    op.drop_table("workspace_sealed_artifacts")
    op.drop_table("workspace_snapshots")
