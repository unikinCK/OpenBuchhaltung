"""E-Bilanz: Fassungen, eigene Kontenzuordnung und Übermittlung.

Revision ID: 20261224_0080
Revises: 20261223_0079
Create Date: 2026-12-24
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261224_0080"
down_revision = "20261223_0079"
branch_labels = None
depends_on = None

TABLE = "elster_submission"
PROCEDURE_CHECK = "ck_elster_submission_procedure_known"
KNOWN_BEFORE = "'ustva', 'ust_jahreserklaerung', 'zm', 'lsta', 'gewst', 'kst'"
DECLARATION_CHECK = "ck_elster_submission_one_declaration"
RETURNS_BEFORE = ("vat_return_id", "zm_return_id", "wage_tax_return_id", "income_tax_return_id")
SHEET_FK = "fk_elster_submission_e_balance_sheet"
SHEET_INDEX = "ix_elster_submission_e_balance_sheet_id"


def _one_of(columns: tuple[str, ...]) -> str:
    return " + ".join(f"(CASE WHEN {name} IS NULL THEN 0 ELSE 1 END)" for name in columns) + " = 1"


def _company_columns() -> list[sa.Column]:
    return [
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
        "e_balance_sheet",
        sa.Column("id", sa.Integer(), primary_key=True),
        *_company_columns(),
        sa.Column(
            "fiscal_year_id",
            sa.Integer(),
            sa.ForeignKey("fiscal_year.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("period_label", sa.String(20), nullable=False),
        sa.Column("date_from", sa.Date(), nullable=False),
        sa.Column("date_to", sa.Date(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("calculation", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_by", sa.String(120), nullable=False),
        sa.UniqueConstraint("fiscal_year_id", "version", name="uq_e_balance_sheet_version"),
        sa.CheckConstraint(
            "status IN ('erstellt', 'uebermittelt')", name="ck_e_balance_sheet_status_known"
        ),
        sa.CheckConstraint("version >= 1", name="ck_e_balance_sheet_version_positive"),
    )
    op.create_index("ix_e_balance_sheet_company_id", "e_balance_sheet", ["company_id"])
    op.create_table(
        "e_balance_account_position",
        sa.Column(
            "account_id",
            sa.Integer(),
            sa.ForeignKey("account.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        *_company_columns(),
        sa.Column("debit_position", sa.String(200)),
        sa.Column("credit_position", sa.String(200)),
        sa.CheckConstraint(
            "debit_position IS NOT NULL OR credit_position IS NOT NULL",
            name="ck_e_balance_account_position_any",
        ),
    )
    op.create_index(
        "ix_e_balance_account_position_company_id", "e_balance_account_position", ["company_id"]
    )
    with op.batch_alter_table(TABLE) as batch_op:
        batch_op.add_column(sa.Column("e_balance_sheet_id", sa.Integer(), nullable=True))
        batch_op.create_foreign_key(
            SHEET_FK, "e_balance_sheet", ["e_balance_sheet_id"], ["id"], ondelete="CASCADE"
        )
        batch_op.create_index(SHEET_INDEX, ["e_balance_sheet_id"])
        batch_op.drop_constraint(PROCEDURE_CHECK, type_="check")
        batch_op.create_check_constraint(
            PROCEDURE_CHECK, f"procedure IN ({KNOWN_BEFORE}, 'ebilanz')"
        )
        batch_op.drop_constraint(DECLARATION_CHECK, type_="check")
        batch_op.create_check_constraint(
            DECLARATION_CHECK, _one_of((*RETURNS_BEFORE, "e_balance_sheet_id"))
        )


def downgrade() -> None:
    # Das alte Schema kennt dieses Verfahren nicht.
    op.execute("DELETE FROM elster_submission WHERE procedure = 'ebilanz'")
    with op.batch_alter_table(TABLE) as batch_op:
        batch_op.drop_constraint(DECLARATION_CHECK, type_="check")
        batch_op.create_check_constraint(DECLARATION_CHECK, _one_of(RETURNS_BEFORE))
        batch_op.drop_constraint(PROCEDURE_CHECK, type_="check")
        batch_op.create_check_constraint(PROCEDURE_CHECK, f"procedure IN ({KNOWN_BEFORE})")
        batch_op.drop_index(SHEET_INDEX)
        batch_op.drop_constraint(SHEET_FK, type_="foreignkey")
        batch_op.drop_column("e_balance_sheet_id")
    op.drop_table("e_balance_account_position")
    op.drop_table("e_balance_sheet")
