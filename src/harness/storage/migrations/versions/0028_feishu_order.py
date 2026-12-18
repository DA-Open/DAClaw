"""Keep arrival order stable even when the receive clock has ties."""
from alembic import op
import sqlalchemy as sa

revision = "0028"
down_revision = "0027"
branch_labels = depends_on = None


def upgrade():
    op.add_column("dialogue_feishu_sockets", sa.Column("last_arrival", sa.BigInteger, nullable=False, server_default="0"))
    op.add_column("dialogue_feishu_inbound", sa.Column("arrival", sa.BigInteger, nullable=False, server_default="0"))
    op.create_index("ix_feishu_inbound_arrival", "dialogue_feishu_inbound", ["route_key", "status", "arrival"])
    op.create_index("ix_feishu_inbound_task", "dialogue_feishu_inbound", ["status", "task_id", "created_at"])


def downgrade():
    op.drop_index("ix_feishu_inbound_task", table_name="dialogue_feishu_inbound")
    op.drop_index("ix_feishu_inbound_arrival", table_name="dialogue_feishu_inbound")
    op.drop_column("dialogue_feishu_inbound", "arrival")
    op.drop_column("dialogue_feishu_sockets", "last_arrival")
