"""Belegpostfach: IMAP-Ordner je Gesellschaft und Protokoll der übernommenen E-Mails (ADR-018).

Revision ID: 20270101_0091
Revises: 20270101_0090
Create Date: 2027-01-01
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20270101_0091"
down_revision = "20270101_0090"
branch_labels = None
depends_on = None


def _owner_columns() -> list[sa.Column]:
    return [
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "tenant_id",
            sa.Integer(),
            sa.ForeignKey("tenant.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "company_id",
            sa.Integer(),
            sa.ForeignKey("company.id", ondelete="CASCADE"),
            nullable=False,
        ),
    ]


def upgrade() -> None:
    op.create_table(
        "document_mailbox",
        *_owner_columns(),
        sa.Column("host", sa.String(length=255), nullable=False),
        sa.Column("port", sa.Integer(), nullable=False),
        sa.Column("security", sa.String(length=10), nullable=False),
        sa.Column("username", sa.String(length=255), nullable=False),
        sa.Column("password_encrypted", sa.Text(), nullable=False),
        sa.Column("folder", sa.String(length=255), nullable=False),
        sa.Column("fetch_since", sa.Date(), nullable=True),
        sa.Column("auto_fetch", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("paused_reason", sa.String(length=30), nullable=True),
        sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_status", sa.String(length=20), nullable=True),
        sa.Column("last_message", sa.Text(), nullable=True),
        sa.Column("changed_by", sa.String(length=120), nullable=False),
        sa.Column("changed_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("company_id", name="uq_document_mailbox_company"),
        sa.CheckConstraint(
            "security IN ('ssl', 'starttls')", name="ck_document_mailbox_security"
        ),
    )
    op.create_table(
        "document_mailbox_message",
        *_owner_columns(),
        sa.Column("source_key", sa.String(length=64), nullable=False),
        sa.Column("folder", sa.String(length=255), nullable=False),
        sa.Column("uid_validity", sa.BigInteger(), nullable=False),
        sa.Column("uid", sa.BigInteger(), nullable=False),
        sa.Column("message_key", sa.String(length=64), nullable=False),
        sa.Column("message_id", sa.String(length=500), nullable=True),
        sa.Column("sender", sa.String(length=320), nullable=True),
        sa.Column("subject", sa.String(length=500), nullable=True),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("reason", sa.String(length=300), nullable=True),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("fetched_by", sa.String(length=120), nullable=False),
        sa.UniqueConstraint(
            "company_id",
            "source_key",
            "uid_validity",
            "uid",
            name="uq_document_mailbox_message_uid",
        ),
        sa.CheckConstraint(
            "status IN ('stored', 'duplicate', 'rejected', 'empty')",
            name="ck_document_mailbox_message_status",
        ),
    )
    op.create_index(
        "ix_document_mailbox_message_key",
        "document_mailbox_message",
        ["company_id", "message_key"],
    )
    op.create_table(
        "document_mailbox_attachment",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "message_id",
            sa.Integer(),
            sa.ForeignKey("document_mailbox_message.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "document_id",
            sa.Integer(),
            sa.ForeignKey("document.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("file_name", sa.String(length=255), nullable=False),
        sa.Column("file_sha256", sa.String(length=64), nullable=True),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("reason", sa.String(length=300), nullable=True),
        sa.CheckConstraint(
            "status IN ('stored', 'duplicate', 'rejected')",
            name="ck_document_mailbox_attachment_status",
        ),
    )
    op.create_index(
        "ix_document_mailbox_attachment_message", "document_mailbox_attachment", ["message_id"]
    )
    op.create_index(
        "ix_document_mailbox_attachment_document", "document_mailbox_attachment", ["document_id"]
    )


def downgrade() -> None:
    op.drop_table("document_mailbox_attachment")
    op.drop_table("document_mailbox_message")
    op.drop_table("document_mailbox")
