"""Server-side enrollment records for the opt-in local devices pilot."""

import sqlalchemy as sa


def local_device_tables(metadata):
    timestamp = sa.DateTime(timezone=True)
    devices = sa.Table(
        "local_devices", metadata,
        sa.Column("id", sa.Text, primary_key=True), sa.Column("scope_id", sa.Text, nullable=False),
        sa.Column("actor_id", sa.Text, nullable=False), sa.Column("project_id", sa.Text, nullable=False),
        sa.Column("name", sa.Text, nullable=False), sa.Column("credential_digest", sa.Text, nullable=False, unique=True),
        sa.Column("generation", sa.Integer, nullable=False),
        sa.Column("created_at", timestamp, nullable=False), sa.Column("expires_at", timestamp, nullable=False),
        sa.Column("revoked_at", timestamp),
    )
    sa.Index("ix_local_devices_owner", devices.c.scope_id, devices.c.actor_id)
    pairings = sa.Table(
        "device_pairings", metadata,
        sa.Column("id", sa.Text, primary_key=True), sa.Column("scope_id", sa.Text, nullable=False),
        sa.Column("actor_id", sa.Text, nullable=False), sa.Column("project_id", sa.Text, nullable=False),
        sa.Column("name", sa.Text, nullable=False), sa.Column("code_digest", sa.Text, nullable=False, unique=True),
        sa.Column("expires_at", timestamp, nullable=False), sa.Column("device_id", sa.ForeignKey(devices.c.id)),
    )
    bindings = sa.Table(
        "workspace_bindings", metadata,
        sa.Column("id", sa.Text, primary_key=True), sa.Column("scope_id", sa.Text, nullable=False),
        sa.Column("actor_id", sa.Text, nullable=False), sa.Column("project_id", sa.Text, nullable=False),
        sa.Column("device_id", sa.ForeignKey(devices.c.id), nullable=False),
        sa.Column("directory_id", sa.Text, nullable=False), sa.Column("alias", sa.Text, nullable=False),
        sa.Column("generation", sa.Integer, nullable=False), sa.Column("status", sa.Text, nullable=False),
        sa.Column("expires_at", timestamp, nullable=False),
        sa.UniqueConstraint("device_id", "directory_id", name="uq_workspace_device_directory"),
        sa.CheckConstraint("status IN ('pending', 'active', 'revoked')", name="ck_workspace_binding_status"),
    )
    sa.Index("ix_workspace_owner_project", bindings.c.scope_id, bindings.c.actor_id, bindings.c.project_id)
    return devices, pairings, bindings
