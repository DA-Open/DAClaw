"""Per-owner acknowledgement and pause for an existing report."""
import sqlalchemy as sa


def report_input_update_table(metadata):
    return sa.Table(
        "dialogue_report_input_updates", metadata,
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("scope_id", sa.Text, nullable=False),
        sa.Column("actor_id", sa.Text, nullable=False),
        sa.Column("project_id", sa.Text, nullable=False),
        sa.Column("conversation_id", sa.Text, nullable=False),
        sa.Column("message_id", sa.Text, nullable=False),
        sa.Column("paused", sa.Boolean, nullable=False),
        sa.Column("acknowledged", sa.Text, nullable=True),
    )
