"""Steuerliche Werte je Anlagegut (ADR-016).

``tax_adjustment`` bleibt unverändert: Ein Umbau der Tabelle würde unter SQLite die Zeilen der
Sätze mitlöschen. Die Zuordnung zum Anlagegut steht deshalb in einer eigenen Tabelle.

Revision ID: 20261229_0084
Revises: 20261229_0083
Create Date: 2026-12-29
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261229_0084"
down_revision = "20261229_0083"
branch_labels = None
depends_on = None


def _reference(name: str, target: str, ondelete: str, *, nullable: bool = False) -> sa.Column:
    return sa.Column(
        name, sa.Integer(), sa.ForeignKey(f"{target}.id", ondelete=ondelete), nullable=nullable
    )


def upgrade() -> None:
    op.create_table(
        "tax_adjustment_asset",
        sa.Column(
            "adjustment_id",
            sa.Integer(),
            sa.ForeignKey("tax_adjustment.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        _reference("fixed_asset_id", "fixed_asset", "RESTRICT", nullable=True),
    )
    op.create_index(
        "ix_tax_adjustment_asset_fixed_asset_id", "tax_adjustment_asset", ["fixed_asset_id"]
    )

    op.create_table(
        "asset_tax_valuation",
        sa.Column("id", sa.Integer(), primary_key=True),
        _reference("tenant_id", "tenant", "CASCADE"),
        _reference("company_id", "company", "CASCADE"),
        _reference("fixed_asset_id", "fixed_asset", "CASCADE"),
        sa.Column("acquisition_date", sa.Date(), nullable=False),
        sa.Column("method", sa.String(20), nullable=False),
        sa.Column("useful_life_months", sa.Integer(), nullable=True),
        sa.Column("degressive_rate", sa.Numeric(7, 4), nullable=True),
        sa.Column("total_units", sa.Numeric(14, 2), nullable=True),
        sa.Column("units_per_year", sa.JSON(), nullable=False),
        sa.Column("special_per_year", sa.JSON(), nullable=False),
        sa.Column("cost_reduction", sa.Numeric(14, 2), nullable=False),
        sa.Column("income_addition", sa.Numeric(14, 2), nullable=True),
        sa.Column("residual_value", sa.Numeric(14, 2), nullable=False),
        sa.Column("keep_memo_value", sa.Boolean(), nullable=False),
        sa.Column("independently_usable", sa.Boolean(), nullable=False),
        sa.Column("profit_limit_confirmed", sa.Boolean(), nullable=False),
        sa.Column("business_use_confirmed", sa.Boolean(), nullable=False),
        _reference("special_account_id", "account", "RESTRICT", nullable=True),
        _reference("reduction_account_id", "account", "RESTRICT", nullable=True),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_by", sa.String(120), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_by", sa.String(120), nullable=False),
        sa.UniqueConstraint("fixed_asset_id", name="uq_asset_tax_valuation_asset"),
        sa.CheckConstraint(
            "method IN ('linear', 'degressive', 'leistung', 'gwg', 'sammelposten', 'digital')",
            name="ck_asset_tax_valuation_method",
        ),
        sa.CheckConstraint(
            "cost_reduction >= 0 AND residual_value >= 0",
            name="ck_asset_tax_valuation_amounts",
        ),
    )
    op.create_index("ix_asset_tax_valuation_company_id", "asset_tax_valuation", ["company_id"])

    op.create_table(
        "asset_tax_movement",
        sa.Column("id", sa.Integer(), primary_key=True),
        _reference("tenant_id", "tenant", "CASCADE"),
        _reference("company_id", "company", "CASCADE"),
        _reference("valuation_id", "asset_tax_valuation", "CASCADE"),
        _reference("fiscal_year_id", "fiscal_year", "RESTRICT"),
        _reference("tax_adjustment_id", "tax_adjustment", "RESTRICT", nullable=True),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("amount", sa.Numeric(14, 2), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_by", sa.String(120), nullable=False),
        sa.UniqueConstraint(
            "valuation_id", "fiscal_year_id", "kind", name="uq_asset_tax_movement_year_kind"
        ),
        sa.CheckConstraint("amount >= 0", name="ck_asset_tax_movement_amount"),
        sa.CheckConstraint(
            "kind IN ('planned', 'special', 'cost_reduction', 'extraordinary', "
            "'lower_value', 'write_up', 'disposal')",
            name="ck_asset_tax_movement_kind",
        ),
    )
    op.create_index("ix_asset_tax_movement_company_id", "asset_tax_movement", ["company_id"])
    op.create_index(
        "ix_asset_tax_movement_tax_adjustment_id", "asset_tax_movement", ["tax_adjustment_id"]
    )


def downgrade() -> None:
    # Gebildete Sätze ohne ihre Bewegungen wären von Hand erfasste Sätze ohne Herkunft.
    op.execute(
        "DELETE FROM tax_adjustment_line WHERE adjustment_id IN "
        "(SELECT id FROM tax_adjustment WHERE kind = 'fixed_assets')"
    )
    op.drop_table("asset_tax_movement")
    op.execute("DELETE FROM tax_adjustment WHERE kind = 'fixed_assets'")
    op.drop_table("asset_tax_valuation")
    op.drop_table("tax_adjustment_asset")
