"""Fassungen der Ertragsteuererklärungen und ELSTER-Übermittlung der Gewerbesteuererklärung.

Revision ID: 20261223_0078
Revises: 20261223_0077
Create Date: 2026-12-23
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261223_0078"
down_revision = "20261223_0077"
branch_labels = None
depends_on = None

SCOPE = ["company_id", "tax_type", "declaration_type", "period_label"]
SCOPE_CONSTRAINT = "uq_income_tax_return_scope"
VERSION_CHECK = "ck_income_tax_return_version_positive"
PROCEDURE_CHECK = "ck_elster_submission_procedure_known"
ONE_DECLARATION_CHECK = "ck_elster_submission_one_declaration"
ONE_OF_THREE = (
    "(CASE WHEN vat_return_id IS NULL THEN 0 ELSE 1 END)"
    " + (CASE WHEN zm_return_id IS NULL THEN 0 ELSE 1 END)"
    " + (CASE WHEN wage_tax_return_id IS NULL THEN 0 ELSE 1 END)"
)


def upgrade() -> None:
    with op.batch_alter_table("income_tax_return") as batch_op:
        batch_op.add_column(
            sa.Column("version", sa.Integer(), nullable=False, server_default="1")
        )
        batch_op.drop_constraint(SCOPE_CONSTRAINT, type_="unique")
        batch_op.create_unique_constraint(SCOPE_CONSTRAINT, [*SCOPE, "version"])
        batch_op.create_check_constraint(VERSION_CHECK, "version >= 1")
    with op.batch_alter_table("elster_submission") as batch_op:
        batch_op.add_column(sa.Column("income_tax_return_id", sa.Integer(), nullable=True))
        batch_op.create_foreign_key(
            "fk_elster_submission_income_tax_return",
            "income_tax_return",
            ["income_tax_return_id"],
            ["id"],
            ondelete="CASCADE",
        )
        batch_op.drop_constraint(PROCEDURE_CHECK, type_="check")
        batch_op.create_check_constraint(
            PROCEDURE_CHECK, "procedure IN ('ustva', 'ust_jahreserklaerung', 'zm', 'lsta', 'gewst')"
        )
        batch_op.drop_constraint(ONE_DECLARATION_CHECK, type_="check")
        batch_op.create_check_constraint(
            ONE_DECLARATION_CHECK,
            f"{ONE_OF_THREE} + (CASE WHEN income_tax_return_id IS NULL THEN 0 ELSE 1 END) = 1",
        )
        batch_op.create_index(
            "ix_elster_submission_income_tax_return_id", ["income_tax_return_id"]
        )


def downgrade() -> None:
    # Ohne den Verweis gibt es keine Meldung mehr, an der diese Protokolle hängen könnten.
    op.execute("DELETE FROM elster_submission WHERE income_tax_return_id IS NOT NULL")
    with op.batch_alter_table("elster_submission") as batch_op:
        batch_op.drop_index("ix_elster_submission_income_tax_return_id")
        batch_op.drop_constraint(ONE_DECLARATION_CHECK, type_="check")
        batch_op.create_check_constraint(ONE_DECLARATION_CHECK, f"{ONE_OF_THREE} = 1")
        batch_op.drop_constraint(PROCEDURE_CHECK, type_="check")
        batch_op.create_check_constraint(
            PROCEDURE_CHECK, "procedure IN ('ustva', 'ust_jahreserklaerung', 'zm', 'lsta')"
        )
        batch_op.drop_constraint("fk_elster_submission_income_tax_return", type_="foreignkey")
        batch_op.drop_column("income_tax_return_id")
    # Das alte Schema kennt je Zeitraum nur einen Stand; es bleibt die neueste Fassung.
    op.execute(
        "DELETE FROM income_tax_return WHERE EXISTS (SELECT 1 FROM income_tax_return AS newer "
        "WHERE newer.company_id = income_tax_return.company_id "
        "AND newer.tax_type = income_tax_return.tax_type "
        "AND newer.declaration_type = income_tax_return.declaration_type "
        "AND newer.period_label = income_tax_return.period_label "
        "AND newer.version > income_tax_return.version)"
    )
    with op.batch_alter_table("income_tax_return") as batch_op:
        batch_op.drop_constraint(VERSION_CHECK, type_="check")
        batch_op.drop_constraint(SCOPE_CONSTRAINT, type_="unique")
        batch_op.create_unique_constraint(SCOPE_CONSTRAINT, SCOPE)
        batch_op.drop_column("version")
