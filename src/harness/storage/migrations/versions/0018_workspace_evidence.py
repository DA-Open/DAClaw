"""Persist a bounded private draft until an owned project turn claims it."""

from alembic import op
from sqlalchemy import MetaData

from harness.storage.local_device_schema import workspace_evidence_table


revision = "0018"
down_revision = "0017"
branch_labels = depends_on = None


def upgrade():
    workspace_evidence_table(MetaData()).create(op.get_bind())


def downgrade():
    op.drop_table("workspace_evidence")
