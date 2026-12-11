"""Commit a project-version outcome alongside the version registry event."""

from sqlalchemy import BigInteger, CheckConstraint, Column, Table, Text, UniqueConstraint


def version_receipt_table(metadata):
    return Table(
        "dataset_version_receipts", metadata,
        Column("id", Text, primary_key=True),
        Column("scope_id", Text, nullable=False),
        Column("actor_id", Text, nullable=False),
        Column("source_id", Text, nullable=False),
        Column("key_hash", Text, nullable=False),
        Column("request_fingerprint", Text, nullable=False),
        Column("outcome", Text, nullable=False),
        Column("event_id", Text, nullable=False),
        Column("revision", BigInteger, nullable=False),
        Column("sha256", Text, nullable=False),
        UniqueConstraint("scope_id", "actor_id", "source_id", "key_hash", name="uq_dataset_version_receipt_operation"),
        CheckConstraint("outcome IN ('created', 'no_change')", name="ck_dataset_version_receipt_outcome"),
    )
