"""Durable account-owned research evaluations, separate from synthesis snapshots."""
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB


def research_evaluation_table(metadata, *, formal=False):
    name = "research_formal_evaluation" if formal else "research_evaluation"
    timestamp = sa.DateTime(timezone=True)
    runs = sa.Table(
        f"{name}_runs", metadata,
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("scope_id", sa.Text, nullable=False),
        sa.Column("actor_id", sa.Text, nullable=False),
        sa.Column("cases", JSONB, nullable=False),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("created_at", timestamp, nullable=False),
        sa.Column("updated_at", timestamp, nullable=False),
        sa.Column("cancel_requested", sa.Boolean, nullable=False),
        sa.Column("lease_token", sa.Text),
        sa.Column("lease_until", timestamp),
        sa.Column("result", JSONB(none_as_null=True)),
        sa.Column("problem", sa.Text),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'completed', 'failed', 'timed_out', 'cancelled')",
            name=f"ck_{name}_status",
        ),
    )
    sa.Index(f"ix_{name}_owner", runs.c.scope_id, runs.c.actor_id, runs.c.created_at, runs.c.id)
    sa.Index(f"ix_{name}_queue", runs.c.status, runs.c.created_at, runs.c.id)
    return runs
