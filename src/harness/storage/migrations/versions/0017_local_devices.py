"""Persist local device pairing and pending project directory bindings."""

from alembic import op
from sqlalchemy import MetaData

from harness.storage.local_device_schema import local_device_tables


revision = "0017"
down_revision = "0016"
branch_labels = depends_on = None


def upgrade():
    for table in local_device_tables(MetaData()):
        table.create(op.get_bind())


def downgrade():
    op.drop_table("workspace_bindings")
    op.drop_table("device_pairings")
    op.drop_table("local_devices")
