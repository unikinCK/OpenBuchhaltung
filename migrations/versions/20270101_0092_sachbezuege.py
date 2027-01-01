"""Lohn: laufende Sachbezüge je Mitarbeiter und ihr Anteil am Bruttolohn.

Revision ID: 20270101_0092
Revises: 20270101_0091
Create Date: 2027-01-01
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20270101_0092"
down_revision = "20270101_0091"
branch_labels = None
depends_on = None


def _reference(name: str, target: str, ondelete: str, *, nullable: bool = False) -> sa.Column:
    return sa.Column(
        name, sa.Integer(), sa.ForeignKey(f"{target}.id", ondelete=ondelete), nullable=nullable
    )


def upgrade() -> None:
    op.create_table(
        "payroll_benefit",
        sa.Column("id", sa.Integer(), primary_key=True),
        _reference("tenant_id", "tenant", "CASCADE"),
        _reference("company_id", "company", "CASCADE"),
        _reference("employee_id", "payroll_employee", "CASCADE"),
        sa.Column("kind", sa.String(length=20), nullable=False),
        sa.Column("description", sa.String(length=200), nullable=False),
        sa.Column("valid_from", sa.Date(), nullable=False),
        sa.Column("valid_to", sa.Date(), nullable=True),
        sa.Column("monthly_value", sa.Numeric(14, 2), nullable=True),
        sa.Column("list_price", sa.Numeric(14, 2), nullable=True),
        sa.Column("acquisition_date", sa.Date(), nullable=True),
        sa.Column("drive_type", sa.String(length=20), nullable=True),
        sa.Column("commute_km", sa.Integer(), nullable=False, server_default="0"),
        _reference("expense_account_id", "account", "RESTRICT"),
        _reference("offset_account_id", "account", "RESTRICT"),
        _reference("taxed_offset_account_id", "account", "RESTRICT", nullable=True),
        _reference("tax_code_id", "tax_code", "RESTRICT", nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_by", sa.String(length=120), nullable=False),
        sa.CheckConstraint(
            "kind IN ('company_car', 'goods', 'other')", name="ck_payroll_benefit_kind_known"
        ),
        sa.CheckConstraint(
            "drive_type IS NULL OR drive_type IN ('combustion', 'electric', 'hybrid')",
            name="ck_payroll_benefit_drive_type_known",
        ),
        sa.CheckConstraint("monthly_value >= 0", name="ck_payroll_benefit_value_nonneg"),
        sa.CheckConstraint("list_price >= 0", name="ck_payroll_benefit_list_price_nonneg"),
        sa.CheckConstraint("commute_km >= 0", name="ck_payroll_benefit_commute_nonneg"),
        sa.CheckConstraint(
            "valid_to IS NULL OR valid_to >= valid_from", name="ck_payroll_benefit_date_range"
        ),
    )
    op.create_index("ix_payroll_benefit_employee_id", "payroll_benefit", ["employee_id"])
    with op.batch_alter_table("payroll_run_line") as batch:
        batch.add_column(
            sa.Column(
                "benefits_in_kind", sa.Numeric(14, 2), nullable=False, server_default="0"
            )
        )
        batch.create_check_constraint("ck_payroll_line_benefits_nonneg", "benefits_in_kind >= 0")


def downgrade() -> None:
    with op.batch_alter_table("payroll_run_line") as batch:
        batch.drop_constraint("ck_payroll_line_benefits_nonneg", type_="check")
        batch.drop_column("benefits_in_kind")
    op.drop_index("ix_payroll_benefit_employee_id", table_name="payroll_benefit")
    op.drop_table("payroll_benefit")
