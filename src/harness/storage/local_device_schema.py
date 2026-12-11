"""Server-side enrollment records for the opt-in local devices pilot."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB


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


def workspace_evidence_table(metadata):
    timestamp = sa.DateTime(timezone=True)
    evidence = sa.Table(
        "workspace_evidence", metadata,
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("scope_id", sa.Text, nullable=False), sa.Column("actor_id", sa.Text, nullable=False),
        sa.Column("project_id", sa.Text, nullable=False), sa.Column("conversation_id", sa.Text, nullable=False),
        sa.Column("device_id", sa.Text, nullable=False), sa.Column("binding_id", sa.Text, nullable=False),
        sa.Column("device_generation", sa.Integer, nullable=False),
        sa.Column("binding_generation", sa.Integer, nullable=False),
        sa.Column("key_digest", sa.Text, nullable=False),
        sa.Column("fingerprint", sa.Text, nullable=False),
        sa.Column("question_sha256", sa.Text, nullable=False),
        sa.Column("fragments", JSONB, nullable=False),
        sa.Column("draft_expires_at", timestamp, nullable=False),
        sa.Column("content_expires_at", timestamp), sa.Column("claimed_task_id", sa.Text),
        sa.UniqueConstraint("device_id", "conversation_id", "key_digest", name="uq_workspace_evidence_key"),
    )
    sa.Index("ix_workspace_evidence_expiry", evidence.c.content_expires_at,
             postgresql_where=evidence.c.content_expires_at.is_not(None))
    return evidence


def table_sync_table(metadata):
    table = sa.Table(
        "device_table_syncs", metadata,
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("scope_id", sa.Text, nullable=False), sa.Column("actor_id", sa.Text, nullable=False),
        sa.Column("project_id", sa.Text, nullable=False), sa.Column("source_id", sa.Text, nullable=False),
        sa.Column("workspace_binding_id", sa.Text, nullable=False), sa.Column("workspace_generation", sa.Integer, nullable=False),
        sa.Column("device_id", sa.Text, nullable=False), sa.Column("device_generation", sa.Integer, nullable=False),
        sa.Column("selection_id", sa.Text, nullable=False), sa.Column("format", sa.Text, nullable=False),
        sa.Column("sequence", sa.BigInteger, nullable=False),
        sa.Column("initial_revision", sa.BigInteger, nullable=False), sa.Column("revision", sa.BigInteger, nullable=False),
        sa.Column("sha256", sa.Text, nullable=False),
        sa.Column("synced_at", sa.DateTime(timezone=True)), sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("device_id", "selection_id", name="uq_device_table_sync_selection"),
        sa.CheckConstraint("format IN ('csv', 'xlsx')", name="ck_device_table_sync_format"),
    )
    sa.Index("uq_device_table_sync_active_source", table.c.source_id, unique=True,
             postgresql_where=table.c.revoked_at.is_(None))
    sa.Index("ix_device_table_sync_owner_project", table.c.scope_id, table.c.actor_id, table.c.project_id)
    return table


def workspace_snapshot_tables(metadata):
    stamp = sa.DateTime(timezone=True)
    snapshots = sa.Table(
        "workspace_snapshots", metadata,
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("scope_id", sa.Text, nullable=False), sa.Column("actor_id", sa.Text, nullable=False),
        sa.Column("project_id", sa.Text, nullable=False), sa.Column("conversation_id", sa.Text, nullable=False),
        sa.Column("device_id", sa.Text, nullable=False), sa.Column("binding_id", sa.Text, nullable=False),
        sa.Column("device_generation", sa.Integer, nullable=False), sa.Column("binding_generation", sa.Integer, nullable=False),
        sa.Column("key_digest", sa.Text, nullable=False), sa.Column("question_sha256", sa.Text, nullable=False),
        sa.Column("relative_path", sa.Text, nullable=False), sa.Column("file_sha256", sa.Text, nullable=False),
        sa.Column("size", sa.Integer, nullable=False), sa.Column("claim_by", stamp, nullable=False),
        sa.Column("expires_at", stamp, nullable=False),
        sa.Column("claimed_task_id", sa.Text, unique=True),
        sa.Column("seal_key", sa.LargeBinary), sa.Column("payload", sa.LargeBinary),
        sa.Column("pages", JSONB, nullable=False),
        sa.UniqueConstraint("device_id", "conversation_id", "key_digest", name="uq_workspace_snapshot_key"),
    )
    sa.Index("ix_workspace_snapshot_binding", snapshots.c.binding_id)
    sa.Index("ix_workspace_snapshot_expiry", snapshots.c.expires_at,
             postgresql_where=snapshots.c.seal_key.is_not(None))
    bodies = sa.Table(
        "workspace_sealed_artifacts", metadata,
        sa.Column("id", sa.Text, primary_key=True), sa.Column("snapshot_id", sa.ForeignKey(snapshots.c.id), nullable=False),
        sa.Column("payload", sa.LargeBinary, nullable=False),
    )
    sa.Index("ix_workspace_sealed_artifact_snapshot", bodies.c.snapshot_id)
    return snapshots, bodies


def device_export_table(metadata):
    stamp = sa.DateTime(timezone=True)
    table = sa.Table(
        "device_exports", metadata,
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("scope_id", sa.Text, nullable=False), sa.Column("actor_id", sa.Text, nullable=False),
        sa.Column("project_id", sa.Text, nullable=False), sa.Column("conversation_id", sa.Text, nullable=False),
        sa.Column("device_id", sa.Text, nullable=False), sa.Column("binding_id", sa.Text, nullable=False),
        sa.Column("device_generation", sa.Integer, nullable=False), sa.Column("binding_generation", sa.Integer, nullable=False),
        sa.Column("key_digest", sa.Text, nullable=False),
        sa.Column("request_hash", sa.Text, nullable=False),
        sa.Column("source", JSONB, nullable=False),
        sa.Column("destination_digest", sa.Text, nullable=False),
        sa.Column("created_at", stamp, nullable=False), sa.Column("deadline", stamp, nullable=False),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("permit", sa.Text), sa.Column("write_expires_at", stamp),
        sa.Column("receipt", JSONB(none_as_null=True)),
        sa.UniqueConstraint("device_id", "conversation_id", "key_digest", name="uq_device_export_key"),
    )
    return table
