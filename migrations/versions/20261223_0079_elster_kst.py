"""ELSTER-Übermittlung der Körperschaftsteuererklärung.

Revision ID: 20261223_0079
Revises: 20261223_0078
Create Date: 2026-12-23
"""

from __future__ import annotations

from alembic import op

revision = "20261223_0079"
down_revision = "20261223_0078"
branch_labels = None
depends_on = None

PROCEDURE_CHECK = "ck_elster_submission_procedure_known"
KNOWN_BEFORE = "'ustva', 'ust_jahreserklaerung', 'zm', 'lsta', 'gewst'"


def _replace_check(known: str) -> None:
    with op.batch_alter_table("elster_submission") as batch_op:
        batch_op.drop_constraint(PROCEDURE_CHECK, type_="check")
        batch_op.create_check_constraint(PROCEDURE_CHECK, f"procedure IN ({known})")


def upgrade() -> None:
    _replace_check(f"{KNOWN_BEFORE}, 'kst'")


def downgrade() -> None:
    # Das alte Schema kennt dieses Verfahren nicht.
    op.execute("DELETE FROM elster_submission WHERE procedure = 'kst'")
    _replace_check(KNOWN_BEFORE)
