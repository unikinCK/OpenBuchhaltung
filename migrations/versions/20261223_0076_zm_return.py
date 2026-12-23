"""Festgehaltene Zusammenfassende Meldungen und ihre ELSTER-Übermittlung.

Revision ID: 20261223_0076
Revises: 20261222_0075
Create Date: 2026-12-23
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261223_0076"
down_revision = "20261222_0075"
branch_labels = None
depends_on = None

PROCEDURE_CHECK = "ck_elster_submission_procedure_known"
ONE_DECLARATION_CHECK = "ck_elster_submission_one_declaration"


def upgrade() -> None:
    op.create_table(
        "zm_return",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "tenant_id", sa.Integer(), sa.ForeignKey("tenant.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "company_id", sa.Integer(), sa.ForeignKey("company.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("period_label", sa.String(length=10), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("date_from", sa.Date(), nullable=False),
        sa.Column("date_to", sa.Date(), nullable=False),
        sa.Column("rows", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_by", sa.String(length=120), nullable=False),
        sa.UniqueConstraint(
            "company_id", "period_label", "version", name="uq_zm_return_company_period_version"
        ),
        sa.CheckConstraint("date_from <= date_to", name="ck_zm_return_date_range"),
        sa.CheckConstraint("version >= 1", name="ck_zm_return_version_positive"),
        sa.CheckConstraint(
            "status IN ('erstellt', 'uebermittelt')", name="ck_zm_return_status_known"
        ),
    )
    with op.batch_alter_table("elster_submission") as batch_op:
        batch_op.alter_column("vat_return_id", existing_type=sa.Integer(), nullable=True)
        batch_op.add_column(sa.Column("zm_return_id", sa.Integer(), nullable=True))
        batch_op.create_foreign_key(
            "fk_elster_submission_zm_return",
            "zm_return",
            ["zm_return_id"],
            ["id"],
            ondelete="CASCADE",
        )
        batch_op.drop_constraint(PROCEDURE_CHECK, type_="check")
        batch_op.create_check_constraint(
            PROCEDURE_CHECK, "procedure IN ('ustva', 'ust_jahreserklaerung', 'zm')"
        )
        batch_op.create_check_constraint(
            ONE_DECLARATION_CHECK,
            "(CASE WHEN vat_return_id IS NULL THEN 0 ELSE 1 END)"
            " + (CASE WHEN zm_return_id IS NULL THEN 0 ELSE 1 END) = 1",
        )
        batch_op.create_index("ix_elster_submission_zm_return_id", ["zm_return_id"])


def downgrade() -> None:
    # Ohne zm_return gibt es keine Meldung mehr, an der diese Protokolle hängen könnten.
    op.execute("DELETE FROM elster_submission WHERE zm_return_id IS NOT NULL")
    with op.batch_alter_table("elster_submission") as batch_op:
        batch_op.drop_index("ix_elster_submission_zm_return_id")
        batch_op.drop_constraint(ONE_DECLARATION_CHECK, type_="check")
        batch_op.drop_constraint(PROCEDURE_CHECK, type_="check")
        batch_op.create_check_constraint(
            PROCEDURE_CHECK, "procedure IN ('ustva', 'ust_jahreserklaerung')"
        )
        batch_op.drop_constraint("fk_elster_submission_zm_return", type_="foreignkey")
        batch_op.drop_column("zm_return_id")
        batch_op.alter_column("vat_return_id", existing_type=sa.Integer(), nullable=False)
    op.drop_table("zm_return")
