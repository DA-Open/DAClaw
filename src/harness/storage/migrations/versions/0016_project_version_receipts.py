"""Persist foreground project publication outcomes, including unchanged uploads."""

from alembic import op
from sqlalchemy import MetaData

from harness.storage.version_receipt_schema import version_receipt_table


revision = "0016"
down_revision = "0015"
branch_labels = depends_on = None


def upgrade():
    version_receipt_table(MetaData()).create(op.get_bind())


def downgrade():
    op.drop_table("dataset_version_receipts")
