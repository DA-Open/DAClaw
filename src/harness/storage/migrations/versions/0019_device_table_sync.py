"""Store revocable single-source device sync bindings."""

from alembic import op
from sqlalchemy import MetaData

from harness.storage.local_device_schema import table_sync_table


revision = "0019"
down_revision = "0018"
branch_labels = depends_on = None


def upgrade():
    table_sync_table(MetaData()).create(op.get_bind())


def downgrade():
    op.drop_table("device_table_syncs")
