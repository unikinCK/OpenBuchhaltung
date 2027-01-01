"""backup.sh gegen ein nachgestelltes ``docker``: Umfang der Sicherung mit und ohne Documenso."""

import hashlib
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "backup.sh"

pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None or not SCRIPT.exists(), reason="bash oder backup.sh fehlt"
)

FAKE_DOCKER = r"""#!/usr/bin/env bash
args="$*"
case "$args" in
  "compose version") exit 0 ;;
  *" ps --status running --services") printf '%s\n' $FAKE_RUNNING ;;
  *" config --services") printf '%s\n' $FAKE_SERVICES ;;
  *" exec -T db pg_dump "*) printf 'hauptdaten' ;;
  *" exec -T documenso-db pg_dump -U documenso -d documenso "*)
    printf 'unterschriften'; exit "${FAKE_DOCUMENSO_EXIT:-0}" ;;
  *" exec -T db psql "*) echo 0001 ;;
  *" run --rm --no-deps -T app tar "*) printf 'belege' ;;
  *" ps -q app") echo app1 ;;
  *" ps -a -q documenso") echo sign1 ;;
  "inspect "*" sign1") echo documenso/documenso:v1.2.3 ;;
  "inspect "*) echo app-image ;;
  *) echo "unerwarteter Aufruf: $args" >&2; exit 64 ;;
esac
"""


def _run(
    tmp_path: Path, *, services: str, running: str, documenso_exit: int = 0
) -> tuple[subprocess.CompletedProcess[str], Path, dict[str, str]]:
    shutil.copy(SCRIPT, tmp_path / "backup.sh")
    (tmp_path / "compose.yml").write_text("services: {}\n", encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(FAKE_DOCKER, encoding="utf-8")
    docker.chmod(0o755)
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "COMPOSE_FILE": "compose.yml",
        "BACKUP_DIR": str(tmp_path / "backups"),
        "FAKE_SERVICES": services,
        "FAKE_RUNNING": running,
        "FAKE_DOCUMENSO_EXIT": str(documenso_exit),
    }
    result = subprocess.run(
        ["bash", str(tmp_path / "backup.sh")], env=env, capture_output=True, text=True, timeout=60
    )
    targets = list((tmp_path / "backups").glob("openbuchhaltung-*"))
    assert len(targets) == 1, result.stderr
    lines = (targets[0] / "meta.txt").read_text(encoding="utf-8").splitlines()
    return result, targets[0], dict(line.split("=", 1) for line in lines)


def _checked_files(target: Path) -> set[str]:
    """Dateien aus SHA256SUMS; jede Prüfsumme muss zum Inhalt passen."""
    names = set()
    for line in (target / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        digest, name = line.split(maxsplit=1)
        assert hashlib.sha256((target / name).read_bytes()).hexdigest() == digest
        names.add(name)
    assert names == {path.name for path in target.iterdir()} - {"SHA256SUMS"}
    return names


BASE_FILES = {"db.dump", "instance.tar.gz", "meta.txt"}


def test_without_documenso_the_backup_is_unchanged(tmp_path: Path) -> None:
    result, target, meta = _run(tmp_path, services="app db", running="app db")

    assert result.returncode == 0, result.stderr
    assert _checked_files(target) == BASE_FILES
    assert meta["documenso"] == "nicht eingerichtet"
    assert "Warnung" not in result.stderr


def test_documenso_database_is_part_of_the_backup(tmp_path: Path) -> None:
    services = "app db documenso-db documenso"
    result, target, meta = _run(tmp_path, services=services, running=services)

    assert result.returncode == 0, result.stderr
    assert _checked_files(target) == BASE_FILES | {"documenso.dump"}
    assert (target / "documenso.dump").read_text(encoding="utf-8") == "unterschriften"
    assert (target / "db.dump").read_text(encoding="utf-8") == "hauptdaten"
    assert meta["documenso"] == "gesichert"
    assert meta["documenso_image"] == "documenso/documenso:v1.2.3"


def test_stopped_documenso_database_is_reported(tmp_path: Path) -> None:
    result, target, meta = _run(
        tmp_path, services="app db documenso-db documenso", running="app db"
    )

    assert result.returncode == 0, result.stderr
    assert "documenso-db läuft nicht" in result.stderr
    assert _checked_files(target) == BASE_FILES
    assert meta["documenso"].startswith("nicht gesichert")


def test_failed_documenso_dump_keeps_the_rest_but_fails(tmp_path: Path) -> None:
    services = "app db documenso-db documenso"
    result, target, meta = _run(tmp_path, services=services, running=services, documenso_exit=1)

    assert result.returncode == 1
    assert "konnte nicht gesichert werden" in result.stderr
    assert "Backup abgeschlossen" not in result.stdout
    assert _checked_files(target) == BASE_FILES
    assert meta["documenso"] == "fehlgeschlagen"
