"""Fence opted-in scheduled Feishu notifications by the confirmed route and time."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB


revision = "0025"
down_revision = "0024"
branch_labels = depends_on = None


def upgrade():
    op.add_column("scheduled_task_rules", sa.Column("feishu_authorization", JSONB))


def downgrade():
    op.drop_column("scheduled_task_rules", "feishu_authorization")
