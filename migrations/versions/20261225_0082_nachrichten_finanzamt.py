"""Nachrichten ans Finanzamt: Entwürfe, Anhänge und Übermittlung.

Revision ID: 20261225_0082
Revises: 20261225_0081
Create Date: 2026-12-25
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261225_0082"
down_revision = "20261225_0081"
branch_labels = None
depends_on = None

TABLE = "elster_submission"
KINDS = (
    "'sonstige_nachricht', 'belegnachreichung', 'fristverlaengerung', 'anpassung_vz', "
    "'stundung', 'einspruch', 'einspruch_ruecknahme'"
)
PROCEDURE_CHECK = "ck_elster_submission_procedure_known"
KNOWN_BEFORE = "'ustva', 'ust_jahreserklaerung', 'zm', 'lsta', 'gewst', 'kst', 'ebilanz'"
DECLARATION_CHECK = "ck_elster_submission_one_declaration"
REFERENCES_BEFORE = (
    "vat_return_id",
    "zm_return_id",
    "wage_tax_return_id",
    "income_tax_return_id",
    "e_balance_sheet_id",
)
MESSAGE_FK = "fk_elster_submission_tax_office_message"
MESSAGE_INDEX = "ix_elster_submission_tax_office_message_id"


def _one_of(columns: tuple[str, ...]) -> str:
    return " + ".join(f"(CASE WHEN {name} IS NULL THEN 0 ELSE 1 END)" for name in columns) + " = 1"


def _reference(name: str, target: str, ondelete: str, *, nullable: bool = False) -> sa.Column:
    return sa.Column(
        name, sa.Integer(), sa.ForeignKey(f"{target}.id", ondelete=ondelete), nullable=nullable
    )


def upgrade() -> None:
    op.create_table(
        "tax_office_message",
        sa.Column("id", sa.Integer(), primary_key=True),
        _reference("tenant_id", "tenant", "CASCADE"),
        _reference("company_id", "company", "CASCADE"),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("content", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        _reference("notice_document_id", "document", "SET NULL", nullable=True),
        _reference("objection_id", "tax_office_message", "SET NULL", nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_by", sa.String(120), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_by", sa.String(120), nullable=False),
        sa.CheckConstraint(f"kind IN ({KINDS})", name="ck_tax_office_message_kind_known"),
        sa.CheckConstraint(
            "status IN ('entwurf', 'uebermittelt')", name="ck_tax_office_message_status_known"
        ),
    )
    op.create_index("ix_tax_office_message_company_id", "tax_office_message", ["company_id"])
    op.create_table(
        "tax_office_message_attachment",
        sa.Column("id", sa.Integer(), primary_key=True),
        _reference("message_id", "tax_office_message", "CASCADE"),
        sa.Column("document_id", sa.Integer(), sa.ForeignKey("document.id"), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(50), nullable=False),
        sa.Column("file_sha256", sa.String(64), nullable=False),
        sa.Column("file_size_bytes", sa.Integer(), nullable=False),
        sa.UniqueConstraint("message_id", "document_id", name="uq_tax_office_message_attachment"),
    )
    op.create_index(
        "ix_tax_office_message_attachment_message_id",
        "tax_office_message_attachment",
        ["message_id"],
    )
    with op.batch_alter_table(TABLE) as batch_op:
        batch_op.add_column(sa.Column("tax_office_message_id", sa.Integer(), nullable=True))
        batch_op.create_foreign_key(
            MESSAGE_FK, "tax_office_message", ["tax_office_message_id"], ["id"], ondelete="CASCADE"
        )
        batch_op.create_index(MESSAGE_INDEX, ["tax_office_message_id"])
        batch_op.drop_constraint(PROCEDURE_CHECK, type_="check")
        batch_op.create_check_constraint(
            PROCEDURE_CHECK, f"procedure IN ({KNOWN_BEFORE}, {KINDS})"
        )
        batch_op.drop_constraint(DECLARATION_CHECK, type_="check")
        batch_op.create_check_constraint(
            DECLARATION_CHECK, _one_of((*REFERENCES_BEFORE, "tax_office_message_id"))
        )


def downgrade() -> None:
    # Das alte Schema kennt diese Verfahren nicht.
    op.execute("DELETE FROM elster_submission WHERE tax_office_message_id IS NOT NULL")
    with op.batch_alter_table(TABLE) as batch_op:
        batch_op.drop_constraint(DECLARATION_CHECK, type_="check")
        batch_op.create_check_constraint(DECLARATION_CHECK, _one_of(REFERENCES_BEFORE))
        batch_op.drop_constraint(PROCEDURE_CHECK, type_="check")
        batch_op.create_check_constraint(PROCEDURE_CHECK, f"procedure IN ({KNOWN_BEFORE})")
        batch_op.drop_index(MESSAGE_INDEX)
        batch_op.drop_constraint(MESSAGE_FK, type_="foreignkey")
        batch_op.drop_column("tax_office_message_id")
    op.drop_table("tax_office_message_attachment")
    op.drop_table("tax_office_message")
