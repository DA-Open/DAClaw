"""Persistent acceptance and reply claims for verified Feishu text messages."""
import sqlalchemy as sa


def feishu_inbound_tables(metadata):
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
    )
    return messages, sockets
