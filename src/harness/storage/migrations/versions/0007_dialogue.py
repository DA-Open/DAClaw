"""Persistent owner-bound dialogue and project timelines."""
import sqlalchemy as sa
from alembic import op

from harness.storage.dialogue_schema import tables

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade():
    for table in tables(sa.MetaData()):
        table.create(op.get_bind())


def downgrade():
    for table in reversed(tables(sa.MetaData())):
        op.drop_table(table.name)
