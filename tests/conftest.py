"""Gemeinsame Testvorbereitung: Schema einmal migrieren, danach nur noch kopieren.

Fast jeder Test legt über ``create_app`` eine eigene leere SQLite-Datei an. Ohne diese
Vorbereitung liefen dabei jedes Mal sämtliche Migrationen, was den größten Teil der
Laufzeit der Testsuite ausmachte. Hier entsteht je Testprozess eine Vorlage über den
echten Migrationsweg; neue Datenbanken starten als Kopie davon, samt Triggern und
``alembic_version``. Die Prüfungen in ``_bootstrap_schema`` laufen danach unverändert.

Tests, die den Migrationsweg selbst prüfen, schalten das mit
``@pytest.mark.real_migrations`` ab.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool

from app import db


@pytest.fixture(scope="session")
def _migrated_template(tmp_path_factory: pytest.TempPathFactory):
    """Liefert die Vorlage; sie entsteht erst, wenn ein Test sie braucht."""
    path = tmp_path_factory.mktemp("schema") / "template.db"

    def build() -> Path:
        if not path.exists():
            # Erst unter anderem Namen: Eine abgebrochene Migration darf keine Vorlage werden.
            partial = path.with_suffix(".partial")
            partial.unlink(missing_ok=True)
            engine = create_engine(f"sqlite+pysqlite:///{partial}", poolclass=NullPool)
            command.upgrade(db._alembic_config(engine), "head")
            partial.rename(path)
        return path

    return build


@pytest.fixture(autouse=True)
def _schema_from_template(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, _migrated_template
) -> None:
    if request.node.get_closest_marker("real_migrations"):
        return

    original = db._bootstrap_schema

    def bootstrap(engine, *, auto_migrate: bool = True, cli_context: bool = False) -> None:
        database = engine.url.database
        is_sqlite_file = engine.dialect.name == "sqlite" and database not in (None, "", ":memory:")
        if auto_migrate and is_sqlite_file:
            target = Path(database)
            # Vor der ersten Verbindung kopieren, solange niemand die Datei offen hat.
            if not target.exists() or target.stat().st_size == 0:
                with monkeypatch.context() as patch:
                    # migrations/env.py zieht DATABASE_URL der übergebenen Adresse vor.
                    patch.delenv("DATABASE_URL", raising=False)
                    template = _migrated_template()
                shutil.copyfile(template, target)
        original(engine, auto_migrate=auto_migrate, cli_context=cli_context)

    monkeypatch.setattr(db, "_bootstrap_schema", bootstrap)
