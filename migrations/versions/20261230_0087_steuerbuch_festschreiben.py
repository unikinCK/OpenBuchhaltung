"""Steuerbuch festschreiben: Siegel je Satz und je Wirtschaftsjahr, Storno (ADR-016).

``tax_adjustment`` bekommt nur neue, leere Spalten; vorhandene Sätze bleiben offen. Auf SQLite ohne
Neuaufbau der Tabelle, denn ihr Löschen nähme die Zeilen der Sätze mit.

Revision ID: 20261230_0087
Revises: 20261229_0085
Create Date: 2026-12-30
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261230_0087"
down_revision = "20261229_0085"
branch_labels = None
depends_on = None

SEALED = "sealed tax adjustments are immutable"
CLOSED = "tax ledger closings are immutable"
# Alles außer den Angaben zum Wiederöffnen.
CLOSING_COLUMNS = (
    "id",
    "tenant_id",
    "company_id",
    "fiscal_year_id",
    "version",
    "content_hash_version",
    "content_hash",
    "closed_at",
    "closed_by",
)
CHILD_TABLES = ("tax_adjustment_line", "tax_adjustment_asset")
OPERATIONS = {"INSERT": ("NEW",), "UPDATE": ("OLD", "NEW"), "DELETE": ("OLD",)}
POSTGRESQL_FUNCTIONS = (
    "obk_protect_sealed_tax_adjustment",
    "obk_protect_sealed_tax_adjustment_child",
    "obk_protect_tax_ledger_closing",
)


def _triggers() -> list[tuple[str, str]]:
    """Name und Tabelle aller Trigger."""
    # Neue Sätze und neue Zeilen im Verzeichnis der Festschreibungen sind immer erlaubt.
    pairs = [
        (table, operation)
        for table in ("tax_adjustment", "tax_ledger_closing")
        for operation in ("UPDATE", "DELETE")
    ]
    pairs += [(table, operation) for table in CHILD_TABLES for operation in OPERATIONS]
    return [(f"obk_{table}_no_{operation.lower()}", table) for table, operation in pairs]


def _create_sqlite_triggers() -> None:
    changed = " OR ".join(f"OLD.{name} IS NOT NEW.{name}" for name in CLOSING_COLUMNS)
    statements = [
        (
            f"obk_tax_adjustment_no_{name.lower()}",
            name,
            "tax_adjustment",
            "OLD.content_hash IS NOT NULL",
            SEALED,
        )
        for name in ("UPDATE", "DELETE")
    ]
    for table in CHILD_TABLES:
        for name, rows in OPERATIONS.items():
            ids = ", ".join(f"{row}.adjustment_id" for row in rows)
            statements.append(
                (
                    f"obk_{table}_no_{name.lower()}",
                    name,
                    table,
                    f"EXISTS (SELECT 1 FROM tax_adjustment WHERE id IN ({ids}) "
                    "AND content_hash IS NOT NULL)",
                    SEALED,
                )
            )
    statements += [
        (
            "obk_tax_ledger_closing_no_update",
            "UPDATE",
            "tax_ledger_closing",
            f"OLD.reopened_at IS NOT NULL OR OLD.content IS NOT NEW.content OR {changed}",
            CLOSED,
        ),
        ("obk_tax_ledger_closing_no_delete", "DELETE", "tax_ledger_closing", "1", CLOSED),
    ]
    for name, operation, table, condition, message in statements:
        op.execute(
            sa.text(
                f"CREATE TRIGGER {name} BEFORE {operation} ON {table} WHEN {condition} "
                f"BEGIN SELECT RAISE(ABORT, '{message}'); END"
            )
        )


def _create_postgresql_triggers() -> None:
    changed = " OR ".join(f"OLD.{name} IS DISTINCT FROM NEW.{name}" for name in CLOSING_COLUMNS)
    fail = "USING ERRCODE = 'integrity_constraint_violation'"
    result = "IF TG_OP = 'DELETE' THEN RETURN OLD; END IF; RETURN NEW;"
    bodies = {
        "obk_protect_sealed_tax_adjustment": f"""
            BEGIN
                IF OLD.content_hash IS NOT NULL THEN
                    RAISE EXCEPTION '{SEALED}' {fail};
                END IF;
                {result}
            END;
        """,
        # Die Zeilensperre ordnet Änderungen und Festschreiben nacheinander.
        "obk_protect_sealed_tax_adjustment_child": f"""
            DECLARE
                parents integer[];
                parent_hash text;
            BEGIN
                IF TG_OP = 'INSERT' THEN
                    parents := ARRAY[NEW.adjustment_id];
                ELSIF TG_OP = 'DELETE' THEN
                    parents := ARRAY[OLD.adjustment_id];
                ELSE
                    parents := ARRAY[OLD.adjustment_id, NEW.adjustment_id];
                END IF;
                FOR parent_hash IN
                    SELECT content_hash FROM tax_adjustment
                    WHERE id = ANY(parents) ORDER BY id FOR SHARE
                LOOP
                    IF parent_hash IS NOT NULL THEN
                        RAISE EXCEPTION '{SEALED}' {fail};
                    END IF;
                END LOOP;
                {result}
            END;
        """,
        "obk_protect_tax_ledger_closing": f"""
            BEGIN
                IF TG_OP = 'DELETE' THEN
                    RAISE EXCEPTION '{CLOSED}' {fail};
                END IF;
                IF OLD.reopened_at IS NOT NULL
                    OR OLD.content::text IS DISTINCT FROM NEW.content::text
                    OR {changed} THEN
                    RAISE EXCEPTION '{CLOSED}' {fail};
                END IF;
                RETURN NEW;
            END;
        """,
    }
    for name, body in bodies.items():
        op.execute(
            sa.text(f"CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$ {body} $$")
        )
    for name, table in _triggers():
        function = {
            "tax_adjustment": POSTGRESQL_FUNCTIONS[0],
            "tax_ledger_closing": POSTGRESQL_FUNCTIONS[2],
        }.get(table, POSTGRESQL_FUNCTIONS[1])
        operation = name.rsplit("_", 1)[1].upper()
        op.execute(
            sa.text(
                f"CREATE TRIGGER {name} BEFORE {operation} ON {table} "
                f"FOR EACH ROW EXECUTE FUNCTION {function}()"
            )
        )


def upgrade() -> None:
    dialect = op.get_bind().dialect.name
    op.create_table(
        "tax_ledger_closing",
        sa.Column("id", sa.Integer(), primary_key=True),
        *(
            sa.Column(
                f"{target}_id",
                sa.Integer(),
                sa.ForeignKey(f"{target}.id", ondelete=ondelete),
                nullable=False,
            )
            for target, ondelete in (
                ("tenant", "CASCADE"),
                ("company", "CASCADE"),
                ("fiscal_year", "RESTRICT"),
            )
        ),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("content", sa.JSON(), nullable=False),
        sa.Column("content_hash_version", sa.Integer(), nullable=False),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("closed_by", sa.String(120), nullable=False),
        sa.Column("reopened_at", sa.DateTime(timezone=True)),
        sa.Column("reopened_by", sa.String(120)),
        sa.Column("reopen_reason", sa.Text()),
        sa.UniqueConstraint("fiscal_year_id", "version", name="uq_tax_ledger_closing_version"),
        sa.CheckConstraint(
            "(reopened_at IS NULL AND reopened_by IS NULL AND reopen_reason IS NULL) OR "
            "(reopened_at IS NOT NULL AND reopened_by IS NOT NULL AND reopen_reason IS NOT NULL)",
            name="ck_tax_ledger_closing_reopened",
        ),
    )
    op.create_index("ix_tax_ledger_closing_company_id", "tax_ledger_closing", ["company_id"])
    op.create_index(
        "uq_tax_ledger_closing_active",
        "tax_ledger_closing",
        ["fiscal_year_id"],
        unique=True,
        sqlite_where=sa.text("reopened_at IS NULL"),
        postgresql_where=sa.text("reopened_at IS NULL"),
    )

    for column in (
        sa.Column("sealed_at", sa.DateTime(timezone=True)),
        sa.Column("sealed_by", sa.String(120)),
        sa.Column("content_hash_version", sa.Integer()),
        sa.Column("content_hash", sa.String(64)),
    ):
        op.add_column("tax_adjustment", column)
    if dialect == "sqlite":
        op.execute(
            "ALTER TABLE tax_adjustment ADD COLUMN reversal_of_id INTEGER "
            "REFERENCES tax_adjustment (id) ON DELETE RESTRICT"
        )
    else:
        op.add_column(
            "tax_adjustment",
            sa.Column(
                "reversal_of_id",
                sa.Integer(),
                sa.ForeignKey(
                    "tax_adjustment.id",
                    name="fk_tax_adjustment_reversal_of_id",
                    ondelete="RESTRICT",
                ),
            ),
        )
    op.create_index(
        "uq_tax_adjustment_reversal_of", "tax_adjustment", ["reversal_of_id"], unique=True
    )

    if dialect == "sqlite":
        _create_sqlite_triggers()
    elif dialect == "postgresql":
        _create_postgresql_triggers()
    else:
        raise RuntimeError(f"Unsupported database dialect for tax ledger triggers: {dialect}")


def downgrade() -> None:
    """Entfernt nur die Siegel; Stornos bleiben als gewöhnliche Sätze stehen."""
    dialect = op.get_bind().dialect.name
    for name, table in _triggers():
        target = f" ON {table}" if dialect == "postgresql" else ""
        op.execute(sa.text(f"DROP TRIGGER IF EXISTS {name}{target}"))
    if dialect == "postgresql":
        for function in POSTGRESQL_FUNCTIONS:
            op.execute(sa.text(f"DROP FUNCTION IF EXISTS {function}()"))

    op.drop_index("uq_tax_adjustment_reversal_of", table_name="tax_adjustment")
    if dialect != "sqlite":
        op.drop_constraint(
            "fk_tax_adjustment_reversal_of_id", "tax_adjustment", type_="foreignkey"
        )
    for column in (
        "reversal_of_id",
        "content_hash",
        "content_hash_version",
        "sealed_by",
        "sealed_at",
    ):
        # ALTER TABLE … DROP COLUMN, auch auf SQLite: kein Neuaufbau der Tabelle.
        op.execute(sa.text(f"ALTER TABLE tax_adjustment DROP COLUMN {column}"))
    op.drop_table("tax_ledger_closing")
