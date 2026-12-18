"""Save recurring task rules and their account-owned run and delivery journal."""
from alembic import op
import sqlalchemy as sa

from harness.storage.scheduled_task_schema import scheduled_task_tables

revision = "0014"
down_revision = "0013"
branch_labels = depends_on = None


def upgrade():
    rules, runs = scheduled_task_tables(sa.MetaData(), with_feishu_authorization=False)
    rules.create(op.get_bind())
    runs.create(op.get_bind())


def downgrade():
    op.drop_table("scheduled_task_runs")
    op.drop_table("scheduled_task_rules")
