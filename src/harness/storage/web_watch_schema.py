"""Persistent public web watch rules and one delivery record per observed change."""
import sqlalchemy as sa


def web_watch_tables(metadata):
    ts = sa.DateTime(timezone=True)
    rules = sa.Table("web_watch_rules", metadata,
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("scope_id", sa.Text, nullable=False), sa.Column("actor_id", sa.Text, nullable=False),
        sa.Column("name", sa.Text, nullable=False), sa.Column("url", sa.Text, nullable=False),
        sa.Column("interval_minutes", sa.Integer, nullable=False), sa.Column("paused", sa.Boolean, nullable=False),
        sa.Column("last_status", sa.Text, nullable=False), sa.Column("last_error", sa.Text),
        sa.Column("created_at", ts, nullable=False), sa.Column("next_check_at", ts),
        sa.Column("last_checked_at", ts), sa.Column("last_changed_at", ts),
        sa.Column("digest", sa.Text), sa.Column("sample", sa.Text), sa.Column("claim_token", sa.Text))
    sa.Index("ix_web_watch_owner", rules.c.scope_id, rules.c.actor_id)
    sa.Index("ix_web_watch_due", rules.c.paused, rules.c.next_check_at)
    changes = sa.Table("web_watch_changes", metadata,
        sa.Column("id", sa.Text, primary_key=True), sa.Column("watch_id", sa.ForeignKey(rules.c.id, ondelete="CASCADE"), nullable=False),
        sa.Column("scope_id", sa.Text, nullable=False), sa.Column("actor_id", sa.Text, nullable=False),
        sa.Column("name", sa.Text, nullable=False), sa.Column("url", sa.Text, nullable=False),
        sa.Column("title", sa.Text, nullable=False), sa.Column("summary", sa.Text, nullable=False),
        sa.Column("created_at", ts, nullable=False), sa.Column("available_at", ts, nullable=False),
        sa.Column("ready", sa.Boolean, nullable=False), sa.Column("delivery_status", sa.Text, nullable=False),
        sa.Column("delivery_updated_at", ts, nullable=False),
        sa.Column("claim_token", sa.Text), sa.Column("route_key", sa.Text), sa.Column("first_attempt_at", ts),
        sa.Column("receipt", sa.Text))
    sa.Index("ix_web_change_watch", changes.c.watch_id, changes.c.created_at)
    sa.Index("ix_web_change_owner", changes.c.scope_id, changes.c.actor_id, changes.c.created_at)
    sa.Index("ix_web_change_ready", changes.c.ready, changes.c.available_at)
    return rules, changes
