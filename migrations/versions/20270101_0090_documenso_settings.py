"""Anbindung an Documenso in der Verwaltung einstellbar (ADR-014).

Revision ID: 20270101_0090
Revises: 20261230_0089
Create Date: 2027-01-01

``documenso_settings``: genau eine Zeile für die Installation mit interner und öffentlicher Adresse,
API-Token und Webhook-Geheimnis (Fernet-verschlüsselt). Gesetzte ``DOCUMENSO_*``-Umgebungsvariablen
gehen weiterhin vor; übernommen wird von dort nichts.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20270101_0090"
down_revision = "20261230_0089"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "documenso_settings",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("base_url", sa.String(length=500), nullable=True),
        sa.Column("public_url", sa.String(length=500), nullable=True),
        sa.Column("api_token_encrypted", sa.Text(), nullable=True),
        sa.Column("webhook_secret_encrypted", sa.Text(), nullable=True),
        sa.Column("updated_by", sa.String(length=120), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_documenso_settings_single_row"),
    )


def downgrade() -> None:
    op.drop_table("documenso_settings")
