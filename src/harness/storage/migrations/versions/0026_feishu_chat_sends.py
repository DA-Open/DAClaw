"""Persist explicit Feishu chat previews and send receipts."""

from alembic import op
from sqlalchemy import MetaData

from harness.storage.feishu_chat_schema import feishu_chat_table

revision = "0026"
down_revision = "0025"
branch_labels = depends_on = None


def upgrade():
    feishu_chat_table(MetaData()).create(op.get_bind())


def downgrade():
    op.drop_table("dialogue_feishu_sends")
