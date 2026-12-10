"""One owner-bound reference per uploaded file; immutable bytes live on the version volume."""
import sqlalchemy as sa


def attachment_table(metadata):
    return sa.Table("dialogue_attachments", metadata,
        sa.Column("id", sa.String, primary_key=True),
        sa.Column("scope_id", sa.String, nullable=False),
        sa.Column("actor_id", sa.String, nullable=False),
        sa.Column("target", sa.String, nullable=False),
        sa.Column("target_id", sa.String, nullable=False, index=True),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("digest", sa.String(64), nullable=False),
        sa.Column("ready", sa.Boolean, nullable=False),
        sa.Column("media", sa.String, nullable=False),
        sa.Column("logical", sa.Text, nullable=False),
        sa.Column("physical", sa.Text, nullable=False),
        sa.Column("event", sa.String),
        sa.Column("revision", sa.BigInteger),
        sa.Column("cleared", sa.BigInteger, nullable=False),
        sa.Column("size", sa.BigInteger, nullable=False))
