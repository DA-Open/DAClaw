"""Scheduled definitions, observed runs and their durable per-run delivery state."""
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB


def scheduled_task_tables(metadata, *, with_feishu_authorization=True):
    ts = sa.DateTime(timezone=True)
    feishu_columns = [sa.Column("feishu_authorization", JSONB)] if with_feishu_authorization else []
    rules = sa.Table(
        "scheduled_task_rules", metadata,
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("scope_id", sa.Text, nullable=False),
        sa.Column("actor_id", sa.Text, nullable=False),
        sa.Column("spec", JSONB, nullable=False),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("created_at", ts, nullable=False),
        sa.Column("updated_at", ts, nullable=False),
        sa.Column("deleted_at", ts),
        sa.Column("next_run_at", ts),
        sa.Column("last_run_at", ts),
        sa.Column("last_status", sa.Text),
        sa.Column("lease_until", ts, nullable=False),
        sa.Column("claim_token", sa.Text),
        sa.Column("ordinal", sa.Integer, nullable=False),
        sa.Column("digest", sa.Text),
        sa.Column("sample", sa.Text),
        sa.Column("seen", JSONB, nullable=False),
        *feishu_columns,
    )
    sa.Index("ix_scheduled_owner", rules.c.scope_id, rules.c.actor_id, rules.c.created_at)
    sa.Index("ix_scheduled_due", rules.c.status, rules.c.next_run_at, rules.c.lease_until)
    runs = sa.Table(
        "scheduled_task_runs", metadata,
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("task_id", sa.ForeignKey(rules.c.id), nullable=False),
        sa.Column("scope_id", sa.Text, nullable=False),
        sa.Column("actor_id", sa.Text, nullable=False),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("summary", sa.Text, nullable=False),
        sa.Column("sources", JSONB, nullable=False),
        sa.Column("ordinal", sa.Integer, nullable=False),
        sa.Column("created_at", ts, nullable=False),
        sa.Column("scheduled_at", ts, nullable=False),
        sa.Column("deleted_at", ts),
        sa.Column("notice_id", sa.Text),
        sa.Column("notice_at", ts),
        sa.Column("notice_count", sa.Integer, nullable=False),
        sa.Column("notice_summary", sa.Text),
        sa.Column("notice_sources", JSONB, nullable=False),
        sa.Column("web_notice", sa.Boolean, nullable=False),
        sa.Column("web_status", sa.Text, nullable=False),
        sa.Column("feishu_status", sa.Text, nullable=False),
        sa.Column("ready", sa.Boolean, nullable=False),
        sa.Column("available_at", ts, nullable=False),
        sa.Column("claim_token", sa.Text),
        sa.Column("route_key", sa.Text),
        sa.Column("first_attempt_at", ts),
        sa.Column("attempts", sa.Integer, nullable=False),
        sa.Column("delivery_updated_at", ts),
        sa.Column("receipt", sa.Text),
        sa.UniqueConstraint("task_id", "ordinal"),
    )
    sa.Index("ix_scheduled_run_owner", runs.c.scope_id, runs.c.actor_id, runs.c.notice_at)
    sa.Index("ix_scheduled_run_ready", runs.c.ready, runs.c.available_at)
    return rules, runs
