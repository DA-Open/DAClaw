"""Persist confirmed project recipes independently from their prior results."""

from alembic import op
from sqlalchemy import MetaData

from harness.storage.project_method_schema import project_method_table

revision = "0023"
down_revision = "0022"
branch_labels = depends_on = None


def upgrade():
    project_method_table(MetaData()).create(op.get_bind())


def downgrade():
    op.drop_table("dialogue_project_methods")
