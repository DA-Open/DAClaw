"""Immutable account research snapshots and their generated files."""
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB


def research_tables(metadata):
    ts = sa.DateTime(timezone=True)
    runs = sa.Table(
        "research_runs", metadata,
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("scope_id", sa.Text, nullable=False),
        sa.Column("actor_id", sa.Text, nullable=False),
        sa.Column("request_hash", sa.Text, nullable=False),
        sa.Column("definition", JSONB, nullable=False),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("created_at", ts, nullable=False),
        sa.Column("updated_at", ts, nullable=False),
        sa.Column("deleted_at", ts),
        sa.Column("origin_task_id", sa.Text),
        sa.Column("origin_ref", sa.Text),
        sa.Column("result", JSONB, nullable=False),
        sa.Column("problem", sa.Text),
        sa.Column("lease_until", ts, nullable=False),
        sa.Column("lease_token", sa.Text),
        sa.Column("bytes_stored", sa.Integer, nullable=False),
    )
    sa.Index("ix_research_owner_history", runs.c.scope_id, runs.c.actor_id, runs.c.created_at, runs.c.id)
    sa.Index("ix_research_pending", runs.c.status, runs.c.lease_until)
    files = sa.Table(
        "research_run_exports", metadata,
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("run_id", sa.ForeignKey(runs.c.id, ondelete="CASCADE"), nullable=False),
        sa.Column("format", sa.Text, nullable=False),
        sa.Column("content", sa.LargeBinary, nullable=False),
        sa.Column("sha256", sa.Text, nullable=False),
        sa.UniqueConstraint("run_id", "format"),
    )
    return runs, files
