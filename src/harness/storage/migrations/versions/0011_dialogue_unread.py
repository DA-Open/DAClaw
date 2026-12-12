"""Persist the account's manual unread marker on non-Dara conversations."""

from alembic import op
import sqlalchemy as sa

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("dialogue_conversations",
                  sa.Column("unread", sa.Boolean, nullable=False, server_default=sa.false()))


def downgrade():
    op.drop_column("dialogue_conversations", "unread")
