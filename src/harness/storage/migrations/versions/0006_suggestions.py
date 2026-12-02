"""suggestions table; revision 0006.

C7 adds habit suggestions; revision 0005 already belongs to approvals, so this
one follows it. The partial unique index keeps one pending suggestion per
(scope, actor, fingerprint): a habit belongs to one person.
"""
from alembic import op
from sqlalchemy import Column, DateTime, Index, MetaData, Table, Text, text
from sqlalchemy.dialects.postgresql import JSONB

revision = "0006"
down_revision = "0005"
branch_labels = depends_on = None


def upgrade():
    metadata = MetaData(naming_convention={
        "ix": "ix_%(table_name)s_%(column_0_N_name)s",
        "uq": "uq_%(table_name)s_%(column_0_N_name)s",
        "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
        "pk": "pk_%(table_name)s",
    })
    suggestions = Table("suggestions", metadata,
        Column("id", Text, primary_key=True),
        Column("scope_id", Text, nullable=False),
        Column("actor_id", Text, nullable=False),
        Column("memory_id", Text, nullable=False),
        Column("fingerprint", Text, nullable=False),
        Column("status", Text, nullable=False),
        Column("body", JSONB, nullable=False),
        Column("created_at", DateTime(timezone=True), nullable=False),
        Column("decided_at", DateTime(timezone=True)))
    suggestions.create(op.get_bind())
    Index("ix_suggestions_scope_status", suggestions.c.scope_id, suggestions.c.status).create(op.get_bind())
    Index("uq_suggestions_pending_fingerprint", suggestions.c.scope_id, suggestions.c.actor_id,
          suggestions.c.fingerprint, unique=True,
          postgresql_where=text("status IN ('pending', 'accepting')")).create(op.get_bind())


def downgrade():
    op.drop_table("suggestions")
