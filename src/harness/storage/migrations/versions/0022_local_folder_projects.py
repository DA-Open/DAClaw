"""Persist opaque folder-project links and idempotent opening receipts."""

from alembic import op
from sqlalchemy import MetaData

from harness.storage.local_folder_schema import local_folder_tables


revision = "0022"
down_revision = "0021"
branch_labels = depends_on = None


def upgrade():
    for table in local_folder_tables(MetaData()):
        table.create(op.get_bind())


def downgrade():
    op.drop_table("local_folder_open_receipts")
    op.drop_table("local_folder_projects")
