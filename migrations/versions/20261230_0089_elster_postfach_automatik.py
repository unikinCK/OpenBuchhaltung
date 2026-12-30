"""Täglicher automatischer Abruf des ELSTER-Postfachs mit Laufprotokoll und Gelesen-Markierung.

Revision ID: 20261230_0089
Revises: 20261230_0088
Create Date: 2026-12-30

``elster_postbox_auto_fetch``: Schalter je Gesellschaft. ``elster_postbox_run``: Ergebnis jedes
automatischen Laufs. ``elster_postbox_item.seen_at``: Dokumente, die noch niemand als gelesen
markiert hat, meldet das Dashboard; vorhandene Einträge gelten als gelesen.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261230_0089"
down_revision = "20261230_0088"
branch_labels = None
depends_on = None


def _owner_columns() -> list[sa.Column]:
    return [
        sa.Column("id", sa.Integer(), primary_key=True),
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
        "elster_postbox_auto_fetch",
        *_owner_columns(),
        sa.Column(
            "user_id",
            sa.Integer(),
            sa.ForeignKey("user.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("changed_by", sa.String(length=120), nullable=False),
        sa.Column("changed_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("company_id", name="uq_elster_postbox_auto_fetch_company"),
    )
    op.create_table(
        "elster_postbox_run",
        *_owner_columns(),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("stored", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("noted", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("unconfirmed", sa.Integer(), nullable=False, server_default="0"),
        sa.CheckConstraint(
            "status IN ('ok', 'error')", name="ck_elster_postbox_run_status_known"
        ),
    )
    op.create_index(
        "ix_elster_postbox_run_company", "elster_postbox_run", ["company_id", "started_at"]
    )
    with op.batch_alter_table("elster_postbox_item") as batch:
        batch.add_column(sa.Column("seen_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("seen_by", sa.String(length=120), nullable=True))
    # Was schon da ist, hat jemand von Hand abgerufen und gesehen.
    op.execute("UPDATE elster_postbox_item SET seen_at = created_at WHERE seen_at IS NULL")


def downgrade() -> None:
    with op.batch_alter_table("elster_postbox_item") as batch:
        batch.drop_column("seen_by")
        batch.drop_column("seen_at")
    op.drop_index("ix_elster_postbox_run_company", table_name="elster_postbox_run")
    op.drop_table("elster_postbox_run")
    op.drop_table("elster_postbox_auto_fetch")
