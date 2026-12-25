"""Abrufe des Steuerkontos beim Finanzamt.

Revision ID: 20261225_0081
Revises: 20261224_0080
Create Date: 2026-12-25
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261225_0081"
down_revision = "20261224_0080"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "elster_tax_account_query",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "tenant_id", sa.Integer(), sa.ForeignKey("tenant.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "company_id", sa.Integer(), sa.ForeignKey("company.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("environment", sa.String(length=20), nullable=False),
        sa.Column("tax_number", sa.String(length=20), nullable=False),
        sa.Column("date_from", sa.Date(), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("error_code", sa.String(length=20)),
        sa.Column("error", sa.String(length=300)),
        sa.Column("answers", sa.JSON(), nullable=False),
        sa.Column("transfer_ticket", sa.String(length=64)),
        sa.Column("queried_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("queried_by", sa.String(length=120), nullable=False),
        sa.CheckConstraint(
            "status IN ('answered', 'rejected')", name="ck_elster_tax_account_query_status_known"
        ),
    )
    op.create_index(
        "ix_elster_tax_account_query_company",
        "elster_tax_account_query",
        ["company_id", "environment"],
    )


def downgrade() -> None:
    op.drop_table("elster_tax_account_query")
