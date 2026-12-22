"""Aus dem ELSTER-Postfach abgeholte Dokumente.

Revision ID: 20261222_0075
Revises: 20261222_0074
Create Date: 2026-12-22
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261222_0075"
down_revision = "20261222_0074"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "elster_postbox_item",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "tenant_id", sa.Integer(), sa.ForeignKey("tenant.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "company_id", sa.Integer(), sa.ForeignKey("company.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("external_id", sa.String(length=64), nullable=False),
        sa.Column("environment", sa.String(length=20), nullable=False),
        sa.Column("document_type", sa.String(length=60), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("tax_number", sa.String(length=20)),
        sa.Column("document_date", sa.Date()),
        sa.Column("available_until", sa.Date()),
        sa.Column("message", sa.Text()),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("document_ids", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("fetched_at", sa.DateTime(timezone=True)),
        sa.Column("fetched_by", sa.String(length=120)),
        sa.Column("confirmed_at", sa.DateTime(timezone=True)),
        sa.Column("confirm_error", sa.String(length=300)),
        sa.UniqueConstraint(
            "company_id", "external_id", name="uq_elster_postbox_item_company_external"
        ),
        sa.CheckConstraint(
            "status IN ('stored', 'review', 'message')",
            name="ck_elster_postbox_item_status_known",
        ),
    )


def downgrade() -> None:
    op.drop_table("elster_postbox_item")
