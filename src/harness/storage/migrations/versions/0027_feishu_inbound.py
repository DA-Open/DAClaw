"""Persist Feishu private chat acceptance, socket ownership and reply outcomes."""
from alembic import op
from sqlalchemy import MetaData

from harness.storage.feishu_inbound_schema import feishu_inbound_tables

revision = "0027"
down_revision = "0026"
branch_labels = depends_on = None


def upgrade():
    for table in feishu_inbound_tables(MetaData(), with_arrival=False):
        table.create(op.get_bind())


def downgrade():
    op.drop_table("dialogue_feishu_sockets")
    op.drop_table("dialogue_feishu_inbound")
