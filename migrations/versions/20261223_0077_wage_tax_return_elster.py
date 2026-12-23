"""ELSTER-Übermittlung der Lohnsteuer-Anmeldung und Kennzeichen der Berichtigung (Kz 10).

Revision ID: 20261223_0077
Revises: 20261223_0076
Create Date: 2026-12-23
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261223_0077"
down_revision = "20261223_0076"
branch_labels = None
depends_on = None

PROCEDURE_CHECK = "ck_elster_submission_procedure_known"
ONE_DECLARATION_CHECK = "ck_elster_submission_one_declaration"
ONE_OF_TWO = (
    "(CASE WHEN vat_return_id IS NULL THEN 0 ELSE 1 END)"
    " + (CASE WHEN zm_return_id IS NULL THEN 0 ELSE 1 END)"
)


def upgrade() -> None:
    with op.batch_alter_table("wage_tax_return") as batch_op:
        batch_op.add_column(
            sa.Column("is_correction", sa.Boolean(), nullable=False, server_default=sa.false())
        )
    # Bisher ließ sich ein Zeitraum nur als Berichtigung erneut festhalten.
    op.execute("UPDATE wage_tax_return SET is_correction = true WHERE correction_number > 0")
    with op.batch_alter_table("elster_submission") as batch_op:
        batch_op.add_column(sa.Column("wage_tax_return_id", sa.Integer(), nullable=True))
        batch_op.create_foreign_key(
            "fk_elster_submission_wage_tax_return",
            "wage_tax_return",
            ["wage_tax_return_id"],
            ["id"],
            ondelete="CASCADE",
        )
        batch_op.drop_constraint(PROCEDURE_CHECK, type_="check")
        batch_op.create_check_constraint(
            PROCEDURE_CHECK, "procedure IN ('ustva', 'ust_jahreserklaerung', 'zm', 'lsta')"
        )
        batch_op.drop_constraint(ONE_DECLARATION_CHECK, type_="check")
        batch_op.create_check_constraint(
            ONE_DECLARATION_CHECK,
            f"{ONE_OF_TWO} + (CASE WHEN wage_tax_return_id IS NULL THEN 0 ELSE 1 END) = 1",
        )
        batch_op.create_index("ix_elster_submission_wage_tax_return_id", ["wage_tax_return_id"])


def downgrade() -> None:
    # Ohne den Verweis gibt es keine Meldung mehr, an der diese Protokolle hängen könnten.
    op.execute("DELETE FROM elster_submission WHERE wage_tax_return_id IS NOT NULL")
    with op.batch_alter_table("elster_submission") as batch_op:
        batch_op.drop_index("ix_elster_submission_wage_tax_return_id")
        batch_op.drop_constraint(ONE_DECLARATION_CHECK, type_="check")
        batch_op.create_check_constraint(ONE_DECLARATION_CHECK, f"{ONE_OF_TWO} = 1")
        batch_op.drop_constraint(PROCEDURE_CHECK, type_="check")
        batch_op.create_check_constraint(
            PROCEDURE_CHECK, "procedure IN ('ustva', 'ust_jahreserklaerung', 'zm')"
        )
        batch_op.drop_constraint("fk_elster_submission_wage_tax_return", type_="foreignkey")
        batch_op.drop_column("wage_tax_return_id")
    with op.batch_alter_table("wage_tax_return") as batch_op:
        batch_op.drop_column("is_correction")
