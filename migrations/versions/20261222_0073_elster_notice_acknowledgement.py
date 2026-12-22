"""Bestätigung der ELSTER-Hinweise je Benutzer und Fassung.

Revision ID: 20261222_0073
Revises: 20261220_0072
Create Date: 2026-12-22
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261222_0073"
down_revision = "20261220_0072"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "elster_notice_acknowledgement",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "user_id", sa.Integer(), sa.ForeignKey("user.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("notice_version", sa.String(length=20), nullable=False),
        sa.Column("notice_sha256", sa.String(length=64), nullable=False),
        sa.Column("acknowledged_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "user_id", "notice_version", name="uq_elster_notice_acknowledgement_user_version"
        ),
    )


def downgrade() -> None:
    op.drop_table("elster_notice_acknowledgement")
