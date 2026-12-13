"""Durable confirmation and receipt for an explicit private-chat send."""

import sqlalchemy as sa


def feishu_chat_table(metadata):
    table = sa.Table(
        "dialogue_feishu_sends", metadata,
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("scope_id", sa.Text, nullable=False),
        sa.Column("actor_id", sa.Text, nullable=False),
        sa.Column("conversation_id", sa.Text, nullable=False),
        sa.Column("position", sa.BigInteger, nullable=False),
        sa.Column("project_id", sa.Text),
        sa.Column("request_key", sa.Text, nullable=False),
        sa.Column("confirmation_token", sa.Text, nullable=False),
        sa.Column("text", sa.Text, nullable=False),
        sa.Column("route_key", sa.Text, nullable=False),
        sa.Column("bot_name", sa.Text, nullable=False),
        sa.Column("recipient_label", sa.Text, nullable=False),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("reason", sa.Text),
        sa.Column("receipt_ref", sa.Text),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("conversation_id", "request_key", name="uq_dialogue_feishu_send_request"),
        sa.UniqueConstraint("conversation_id", "position", name="uq_dialogue_feishu_send_position"),
        sa.CheckConstraint(
            "status IN ('pending_confirmation', 'sending', 'succeeded', 'failed', 'unknown', 'cancelled', 'expired', 'revoked')",
            name="ck_dialogue_feishu_send_status",
        ),
    )
    return table
