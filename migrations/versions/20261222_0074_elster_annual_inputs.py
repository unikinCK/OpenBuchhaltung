"""Zusatzangaben zur USt-Jahreserklärung an der ELSTER-Übermittlung.

Revision ID: 20261222_0074
Revises: 20261222_0073
Create Date: 2026-12-22
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261222_0074"
down_revision = "20261222_0073"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("elster_submission", sa.Column("annual_inputs", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("elster_submission", "annual_inputs")
