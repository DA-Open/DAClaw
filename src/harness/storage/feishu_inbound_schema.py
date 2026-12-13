"""Persistent acceptance and reply claims for verified Feishu text messages."""
import sqlalchemy as sa


def feishu_inbound_tables(metadata, *, with_arrival=True):
    timestamp = sa.DateTime(timezone=True)
    messages = sa.Table(
        "dialogue_feishu_inbound", metadata,
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("scope_id", sa.Text, nullable=False),
        sa.Column("actor_id", sa.Text, nullable=False),
        sa.Column("route_key", sa.Text, nullable=False),
        sa.Column("text", sa.Text),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("created_at", timestamp, nullable=False),
        sa.Column("updated_at", timestamp, nullable=False),
        sa.Column("deleted_at", timestamp),
        sa.Column("conversation_id", sa.Text),
        sa.Column("task_id", sa.Text),
        sa.Column("receipt_ref", sa.Text),
        *([sa.Column("arrival", sa.BigInteger, nullable=False, server_default="0")] if with_arrival else []),
    )
    sa.Index("ix_feishu_inbound_pending", messages.c.scope_id, messages.c.actor_id, messages.c.status,
             messages.c.created_at)
    sockets = sa.Table(
        "dialogue_feishu_sockets", metadata,
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("scope_id", sa.Text, nullable=False),
        sa.Column("actor_id", sa.Text, nullable=False),
        sa.Column("route_key", sa.Text, nullable=False),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("owner", sa.Text, nullable=False),
        sa.Column("updated_at", timestamp, nullable=False),
        *([sa.Column("last_arrival", sa.BigInteger, nullable=False, server_default="0")] if with_arrival else []),
    )
    if with_arrival:
        sa.Index("ix_feishu_inbound_arrival", messages.c.route_key, messages.c.status, messages.c.arrival)
        sa.Index("ix_feishu_inbound_task", messages.c.status, messages.c.task_id, messages.c.created_at)
    return messages, sockets
