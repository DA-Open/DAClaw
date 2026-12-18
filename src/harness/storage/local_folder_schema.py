"""Opaque bindings and idempotent receipts for the optional folder bridge."""

import sqlalchemy as sa


def local_folder_tables(metadata):
    roots = sa.Table(
        "local_folder_projects", metadata,
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("scope_id", sa.Text, nullable=False),
        sa.Column("actor_id", sa.Text, nullable=False),
        sa.Column("locator_id", sa.Text, nullable=False, unique=True),
        sa.Column("project_id", sa.Text, nullable=False, unique=True),
        sa.Column("device_id", sa.Text, nullable=False),
        sa.Column("binding_id", sa.Text, nullable=False),
    )
    receipts = sa.Table(
        "local_folder_open_receipts", metadata,
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("scope_id", sa.Text, nullable=False),
        sa.Column("actor_id", sa.Text, nullable=False),
        sa.Column("folder_id", sa.Text, sa.ForeignKey(roots.c.id), nullable=False),
        sa.Column("request_fingerprint", sa.Text, nullable=False),
    )
    return roots, receipts
