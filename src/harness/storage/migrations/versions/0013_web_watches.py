"""Save per-account public web watches and their delivery outbox."""
from alembic import op
import sqlalchemy as sa

from harness.storage.web_watch_schema import web_watch_tables

revision = "0013"
down_revision = "0012"
branch_labels = depends_on = None


def upgrade():
    metadata = sa.MetaData()
    rules, changes = web_watch_tables(metadata)
    rules.create(op.get_bind())
    changes.create(op.get_bind())


def downgrade():
    op.drop_table("web_watch_changes")
    op.drop_table("web_watch_rules")
