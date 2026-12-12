"""Persist the authenticated research run and its frozen exports."""
from alembic import op
import sqlalchemy as sa

from harness.storage.research_schema import research_tables


revision = "0015"
down_revision = "0014"
branch_labels = depends_on = None


def upgrade():
    runs, files = research_tables(sa.MetaData())
    runs.create(op.get_bind())
    files.create(op.get_bind())


def downgrade():
    op.drop_table("research_run_exports")
    op.drop_table("research_runs")
