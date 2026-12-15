"""Persistence for the authenticated dialogue and project API."""
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB


def tables(metadata):
    projects = sa.Table("dialogue_projects", metadata,
        sa.Column("id", sa.String, primary_key=True),
        sa.Column("scope_id", sa.String, nullable=False),
        sa.Column("actor_id", sa.String, nullable=False),
        sa.Column("name", sa.String, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    sa.Index("ix_dialogue_projects_owner", projects.c.scope_id, projects.c.actor_id, projects.c.id)

    sources = sa.Table("dialogue_sources", metadata,
        sa.Column("id", sa.String, primary_key=True),
        sa.Column("project_id", sa.ForeignKey(projects.c.id), nullable=False),
        sa.Column("path", sa.Text, nullable=False),
        sa.Column("active", sa.Boolean, nullable=False, server_default=sa.true()))
    sa.Index("uq_dialogue_sources_live", sources.c.project_id, sources.c.path,
             unique=True, postgresql_where=sources.c.active)
    sa.Index("ix_dialogue_sources_project", sources.c.project_id, sources.c.id)

    conversations = sa.Table("dialogue_conversations", metadata,
        sa.Column("id", sa.String, primary_key=True),
        sa.Column("scope_id", sa.String, nullable=False),
        sa.Column("actor_id", sa.String, nullable=False),
        sa.Column("kind", sa.String, nullable=False),
        sa.Column("project_id", sa.ForeignKey(projects.c.id)),
        sa.Column("title", sa.String, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("activity_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("archived", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("sequence", sa.BigInteger, nullable=False, server_default="0"),
        sa.Column("seen", sa.BigInteger, nullable=False, server_default="0"),
        sa.Column("cleared", sa.BigInteger, nullable=False, server_default="0"),
        sa.Column("summary_through", sa.BigInteger, nullable=False, server_default="0"),
        sa.Column("summary", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")))
    sa.Index("uq_dialogue_dara_owner", conversations.c.scope_id, conversations.c.actor_id,
             unique=True, postgresql_where=conversations.c.kind == "dara")
    sa.Index("ix_dialogue_conversations_owner", conversations.c.scope_id, conversations.c.actor_id,
             conversations.c.activity_at.desc(), conversations.c.id.desc())

    entries = sa.Table("dialogue_entries", metadata,
        sa.Column("id", sa.String, primary_key=True),
        sa.Column("conversation_id", sa.ForeignKey(conversations.c.id), nullable=False),
        sa.Column("position", sa.BigInteger, nullable=False),
        sa.Column("revision", sa.BigInteger, nullable=False),
        sa.Column("kind", sa.String, nullable=False),
        sa.Column("key", sa.String, nullable=False),
        sa.Column("task_id", sa.String),
        sa.Column("body", JSONB, nullable=False),
        sa.Column("projection", sa.Text, nullable=False, server_default=""),
        sa.UniqueConstraint("conversation_id", "kind", "key"),
        sa.UniqueConstraint("conversation_id", "position"))
    sa.Index("ix_dialogue_entries_revision", entries.c.conversation_id, entries.c.revision)

    # Retain links to old runs after retry, so their artifacts remain protected.
    runs = sa.Table("dialogue_runs", metadata,
        sa.Column("task_id", sa.String, primary_key=True),
        sa.Column("entry_id", sa.ForeignKey(entries.c.id), nullable=False))
    return projects, sources, conversations, entries, runs


def personal_profile(metadata):
    return sa.Table("dialogue_profiles", metadata,
        sa.Column("scope_id", sa.String, primary_key=True),
        sa.Column("actor_id", sa.String, primary_key=True),
        sa.Column("nickname", sa.String, nullable=False),
        sa.Column("use_memory", sa.Boolean, nullable=False),
        sa.Column("memory_epoch", sa.BigInteger, nullable=False, server_default=sa.text("0")),
        sa.Column("model_envelope", sa.LargeBinary),
        sa.Column("feishu_envelope", sa.LargeBinary),
        sa.Column("avatar", sa.Text))


def add_personal_columns(projects, conversations):
    for table in (projects, conversations):
        table.append_column(sa.Column("pinned", sa.Boolean, nullable=False, server_default=sa.false()))
        table.append_column(sa.Column("deleted_at", sa.DateTime(timezone=True)))


def add_conversation_unread(conversations):
    conversations.append_column(sa.Column("unread", sa.Boolean, nullable=False, server_default=sa.false()))
