"""Sachbezüge: Beim Firmenwagen zählt die erste Überlassung, nicht die Anschaffung.

Revision ID: 20270102_0093
Revises: 20270101_0092
Create Date: 2027-01-02
"""

from __future__ import annotations

from alembic import op

revision = "20270102_0093"
down_revision = "20270101_0092"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("payroll_benefit", "acquisition_date", new_column_name="first_provided_on")


def downgrade() -> None:
    op.alter_column("payroll_benefit", "first_provided_on", new_column_name="acquisition_date")
