"""Keep billable evaluations invisible to the legacy offline scheduler."""
import sqlalchemy as sa
from alembic import op

from harness.storage.research_evaluation_schema import research_evaluation_table

revision = "0030"
down_revision = "0029"
branch_labels = None
depends_on = None


def upgrade():
    research_evaluation_table(sa.MetaData(), formal=True).create(op.get_bind())


def downgrade():
    op.drop_table("research_formal_evaluation_runs")
