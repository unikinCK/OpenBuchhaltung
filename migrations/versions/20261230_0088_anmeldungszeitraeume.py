"""Voranmeldungszeitraum, Dauerfristverlängerung und Lohnsteuer-Anmeldungszeitraum.

Revision ID: 20261230_0088
Revises: 20261230_0087
Create Date: 2026-12-30
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261230_0088"
down_revision = "20261230_0087"
branch_labels = None
depends_on = None

PERIODS = "('monthly', 'quarterly', 'yearly')"


def upgrade() -> None:
    with op.batch_alter_table("company") as batch:
        batch.add_column(sa.Column("vat_filing_period", sa.String(10), nullable=True))
        batch.add_column(
            sa.Column(
                "vat_deadline_extension", sa.Boolean(), nullable=False, server_default=sa.false()
            )
        )
        batch.add_column(sa.Column("wage_tax_filing_period", sa.String(10), nullable=True))
        batch.create_check_constraint(
            "ck_company_vat_filing_period", f"vat_filing_period IN {PERIODS}"
        )
        batch.create_check_constraint(
            "ck_company_wage_tax_filing_period", f"wage_tax_filing_period IN {PERIODS}"
        )


def downgrade() -> None:
    with op.batch_alter_table("company") as batch:
        batch.drop_constraint("ck_company_wage_tax_filing_period", type_="check")
        batch.drop_constraint("ck_company_vat_filing_period", type_="check")
        batch.drop_column("wage_tax_filing_period")
        batch.drop_column("vat_deadline_extension")
        batch.drop_column("vat_filing_period")
