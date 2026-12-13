"""Persist single-file export authorizations and materialization receipts."""

from alembic import op
from sqlalchemy import MetaData

from harness.storage.local_device_schema import device_export_table


revision = "0021"
down_revision = "0020"
branch_labels = depends_on = None


def upgrade():
    device_export_table(MetaData()).create(op.get_bind())


def downgrade():
    op.drop_table("device_exports")
