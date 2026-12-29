"""Steuerbuch: Unterschiede der Steuerbilanz zur Handelsbilanz (ADR-016).

Revision ID: 20261229_0083
Revises: 20261225_0082
Create Date: 2026-12-29
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261229_0083"
down_revision = "20261225_0082"
branch_labels = None
depends_on = None


def _reference(name: str, target: str, ondelete: str) -> sa.Column:
    return sa.Column(
        name, sa.Integer(), sa.ForeignKey(f"{target}.id", ondelete=ondelete), nullable=False
    )


def upgrade() -> None:
    op.create_table(
        "tax_ledger_year",
        sa.Column("id", sa.Integer(), primary_key=True),
        _reference("tenant_id", "tenant", "CASCADE"),
        _reference("company_id", "company", "CASCADE"),
        _reference("fiscal_year_id", "fiscal_year", "RESTRICT"),
        sa.Column("is_enabled", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_by", sa.String(120), nullable=False),
        sa.UniqueConstraint("fiscal_year_id", name="uq_tax_ledger_year_fiscal_year"),
    )
    op.create_index("ix_tax_ledger_year_company_id", "tax_ledger_year", ["company_id"])

    op.create_table(
        "tax_adjustment",
        sa.Column("id", sa.Integer(), primary_key=True),
        _reference("tenant_id", "tenant", "CASCADE"),
        _reference("company_id", "company", "CASCADE"),
        _reference("fiscal_year_id", "fiscal_year", "RESTRICT"),
        sa.Column("kind", sa.String(40), nullable=False),
        sa.Column("description", sa.String(255), nullable=False),
        sa.Column("legal_basis", sa.String(255), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_by", sa.String(120), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_by", sa.String(120), nullable=False),
    )
    op.create_index(
        "ix_tax_adjustment_company_year", "tax_adjustment", ["company_id", "fiscal_year_id"]
    )

    op.create_table(
        "tax_adjustment_line",
        sa.Column("id", sa.Integer(), primary_key=True),
        _reference("adjustment_id", "tax_adjustment", "CASCADE"),
        sa.Column("line_number", sa.Integer(), nullable=False),
        _reference("account_id", "account", "RESTRICT"),
        sa.Column("debit_amount", sa.Numeric(14, 2), nullable=False),
        sa.Column("credit_amount", sa.Numeric(14, 2), nullable=False),
        sa.UniqueConstraint(
            "adjustment_id", "line_number", name="uq_tax_adjustment_line_number"
        ),
        sa.CheckConstraint(
            "(debit_amount > 0 AND credit_amount = 0) OR (credit_amount > 0 AND debit_amount = 0)",
            name="ck_tax_adjustment_line_one_sided",
        ),
    )
    op.create_index("ix_tax_adjustment_line_account_id", "tax_adjustment_line", ["account_id"])


def downgrade() -> None:
    op.drop_index("ix_tax_adjustment_line_account_id", table_name="tax_adjustment_line")
    op.drop_table("tax_adjustment_line")
    op.drop_index("ix_tax_adjustment_company_year", table_name="tax_adjustment")
    op.drop_table("tax_adjustment")
    op.drop_index("ix_tax_ledger_year_company_id", table_name="tax_ledger_year")
    op.drop_table("tax_ledger_year")
