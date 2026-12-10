"""Personal workspace controls, uploads and recoverable data workflows."""
from alembic import op
import sqlalchemy as sa

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade():
    for name in ("dialogue_projects", "dialogue_conversations"):
        op.add_column(name, sa.Column("pinned", sa.Boolean, nullable=False, server_default=sa.false()))
        op.add_column(name, sa.Column("deleted_at", sa.DateTime(timezone=True)))
    op.create_table(
        "dialogue_profiles",
        sa.Column("scope_id", sa.String, primary_key=True),
        sa.Column("actor_id", sa.String, primary_key=True),
        sa.Column("nickname", sa.String, nullable=False),
        sa.Column("use_memory", sa.Boolean, nullable=False),
    )
    op.create_table(
        "dialogue_attachments",
        sa.Column("id", sa.String, primary_key=True),
        sa.Column("scope_id", sa.String, nullable=False),
        sa.Column("actor_id", sa.String, nullable=False),
        sa.Column("target", sa.String, nullable=False),
        sa.Column("target_id", sa.String, nullable=False),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("digest", sa.String(64), nullable=False),
        sa.Column("ready", sa.Boolean, nullable=False),
        sa.Column("media", sa.String, nullable=False),
        sa.Column("logical", sa.Text, nullable=False),
        sa.Column("physical", sa.Text, nullable=False),
        sa.Column("event", sa.String),
        sa.Column("revision", sa.BigInteger),
        sa.Column("cleared", sa.BigInteger, nullable=False),
        sa.Column("size", sa.BigInteger, nullable=False),
    )
    op.create_index("ix_dialogue_attachments_target_id", "dialogue_attachments", ["target_id"])
    op.create_table(
        "dialogue_data_workflows",
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("scope_id", sa.Text, nullable=False),
        sa.Column("actor_id", sa.Text, nullable=False),
        sa.Column("conversation_id", sa.Text, nullable=False),
        sa.Column("transform_task_id", sa.Text, nullable=False),
        sa.Column("analysis_goal", sa.Text, nullable=False),
        sa.Column("phase", sa.Text, nullable=False),
        sa.Column("analysis_task_id", sa.Text),
        sa.Column("source_id", sa.Text),
        sa.Column("version_event", sa.Text),
        sa.Column("error", sa.Text),
    )
    op.create_index("ix_dialogue_data_workflows_pending", "dialogue_data_workflows", ["transform_task_id"],
                    postgresql_where=sa.text("phase = 'transforming'"))


def downgrade():
    for name in ("dialogue_data_workflows", "dialogue_attachments", "dialogue_profiles"):
        op.drop_table(name)
    for name in ("dialogue_conversations", "dialogue_projects"):
        op.drop_column(name, "deleted_at")
        op.drop_column(name, "pinned")
