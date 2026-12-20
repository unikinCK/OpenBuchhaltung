"""Unterschriften über Documenso: Anforderung je Beleg.

Revision ID: 20261220_0072
Revises: 20261122_0071
Create Date: 2026-12-20

Eine Anforderung verweist auf die versandte Belegfassung und nach Abschluss auf das unterschriebene
PDF, das als neue Belegversion abgelegt wird.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261220_0072"
down_revision = "20261122_0071"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "document_signature",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "tenant_id", sa.Integer(), sa.ForeignKey("tenant.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "company_id", sa.Integer(), sa.ForeignKey("company.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "document_id", sa.Integer(), sa.ForeignKey("document.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "signed_document_id", sa.Integer(),
            sa.ForeignKey("document.id", ondelete="RESTRICT"), nullable=True,
        ),
        sa.Column("external_id", sa.String(length=64), nullable=False),
        sa.Column("envelope_id", sa.String(length=100), nullable=True),
        sa.Column("editor_url", sa.String(length=500), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("placement", sa.String(length=20), nullable=False),
        sa.Column("sequential", sa.Boolean(), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("message", sa.Text(), nullable=True),
        sa.Column("recipients", sa.JSON(), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_by", sa.String(length=120), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("external_id", name="uq_document_signature_external_id"),
        sa.CheckConstraint(
            "status IN ('sending', 'draft', 'pending', 'completed', 'rejected', "
            "'cancelled', 'failed')",
            name="ck_document_signature_status",
        ),
        sa.CheckConstraint(
            "placement IN ('signature_page', 'draft')", name="ck_document_signature_placement"
        ),
    )
    op.create_index("ix_document_signature_company", "document_signature", ["company_id", "id"])
    op.create_index("ix_document_signature_document_id", "document_signature", ["document_id"])
    op.create_index(
        "ix_document_signature_signed_document_id", "document_signature", ["signed_document_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_document_signature_signed_document_id", table_name="document_signature")
    op.drop_index("ix_document_signature_document_id", table_name="document_signature")
    op.drop_index("ix_document_signature_company", table_name="document_signature")
    op.drop_table("document_signature")
