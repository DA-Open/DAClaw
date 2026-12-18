"""Persist account-owned offline research evaluations."""
import sqlalchemy as sa
from alembic import op

from harness.storage.research_evaluation_schema import research_evaluation_table

revision = "0029"
down_revision = "0028"
branch_labels = None
depends_on = None


def upgrade():
    research_evaluation_table(sa.MetaData()).create(op.get_bind())


def downgrade():
    op.drop_table("research_evaluation_runs")
