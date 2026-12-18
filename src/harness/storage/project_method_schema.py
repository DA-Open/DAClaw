"""Project-owned, explicitly saved analysis recipes."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB


def project_method_table(metadata):
    table = sa.Table(
        "dialogue_project_methods", metadata,
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("scope_id", sa.Text, nullable=False),
        sa.Column("actor_id", sa.Text, nullable=False),
        sa.Column("project_id", sa.Text, nullable=False),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("spec", JSONB, nullable=False),
        sa.Column("request_fingerprint", sa.Text, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True)),
    )
    sa.Index("ix_dialogue_project_methods_owner", table.c.scope_id, table.c.actor_id, table.c.project_id)
    return table
