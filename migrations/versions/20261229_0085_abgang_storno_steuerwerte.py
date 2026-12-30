"""Abgang, Storno und Wertänderungen bei steuerlichen Anlagewerten (ADR-016).

Revision ID: 20261229_0085
Revises: 20261229_0084
Create Date: 2026-12-29
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261229_0085"
down_revision = "20261229_0084"
branch_labels = None
depends_on = None

KINDS = (
    "'planned', 'special', 'cost_reduction', 'extraordinary', 'lower_value', 'write_up', "
    "'disposal'"
)


def _reference(name: str, target: str, ondelete: str, *, nullable: bool = False) -> sa.Column:
    return sa.Column(
        name, sa.Integer(), sa.ForeignKey(f"{target}.id", ondelete=ondelete), nullable=nullable
    )


def _set_kinds(kinds: str) -> None:
    with op.batch_alter_table("asset_tax_movement") as batch:
        batch.drop_constraint("ck_asset_tax_movement_kind", type_="check")
        batch.create_check_constraint("ck_asset_tax_movement_kind", f"kind IN ({kinds})")


def upgrade() -> None:
    op.create_table(
        "depreciation_reversal",
        sa.Column("id", sa.Integer(), primary_key=True),
        _reference("tenant_id", "tenant", "CASCADE"),
        _reference("company_id", "company", "CASCADE"),
        _reference("fixed_asset_id", "fixed_asset", "CASCADE"),
        _reference("journal_entry_id", "journal_entry", "SET NULL", nullable=True),
        _reference("reversal_journal_entry_id", "journal_entry", "SET NULL", nullable=True),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("amount", sa.Numeric(14, 2), nullable=False),
        sa.Column("booked_on", sa.Date(), nullable=False),
        sa.Column("reversed_on", sa.Date(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_by", sa.String(120), nullable=False),
        sa.CheckConstraint("amount >= 0", name="ck_depreciation_reversal_amount"),
        sa.CheckConstraint(
            "kind IN ('planmaessig', 'ausserplanmaessig', 'abgang')",
            name="ck_depreciation_reversal_kind",
        ),
    )
    for column in ("company_id", "fixed_asset_id"):
        op.create_index(f"ix_depreciation_reversal_{column}", "depreciation_reversal", [column])

    op.create_table(
        "asset_tax_value_change",
        sa.Column("id", sa.Integer(), primary_key=True),
        _reference("tenant_id", "tenant", "CASCADE"),
        _reference("company_id", "company", "CASCADE"),
        _reference("valuation_id", "asset_tax_valuation", "CASCADE"),
        _reference("fiscal_year_id", "fiscal_year", "RESTRICT"),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("amount", sa.Numeric(14, 2), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        _reference("account_id", "account", "RESTRICT", nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_by", sa.String(120), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_by", sa.String(120), nullable=False),
        sa.UniqueConstraint(
            "valuation_id", "fiscal_year_id", "kind", name="uq_asset_tax_value_change_year_kind"
        ),
        sa.CheckConstraint("amount > 0", name="ck_asset_tax_value_change_amount"),
        sa.CheckConstraint(
            "kind IN ('extraordinary', 'lower_value', 'write_up')",
            name="ck_asset_tax_value_change_kind",
        ),
    )
    op.create_index(
        "ix_asset_tax_value_change_company_id", "asset_tax_value_change", ["company_id"]
    )
    _set_kinds(f"{KINDS}, 'disposal_reversal'")


def downgrade() -> None:
    # Das alte Schema kennt diese Bewegung nicht; das Jahr gilt danach als neu zu berechnen.
    op.execute("DELETE FROM asset_tax_movement WHERE kind = 'disposal_reversal'")
    _set_kinds(KINDS)
    op.drop_table("asset_tax_value_change")
    op.drop_table("depreciation_reversal")
