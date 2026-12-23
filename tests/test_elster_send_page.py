"""Prüfen und Senden über ERiC in der Oberfläche, samt Schutz vor falscher Abgabe (ADR-011)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.auth import hash_password
from app.services.elster import (
    ALREADY_FILED_MESSAGE,
    ElsterError,
    list_elster_submissions,
    preflight_vat_return,
    submit_vat_return,
)
from app.services.elster_notices import NOTICE_VERSION, acknowledge_notices
from app.services.vat_returns import save_vat_return
from domain.models import User, VatReturn
from tests.test_vat_returns import _create_test_app, _make_eric_config, _seed, _seed_bookings


def _setup(
    tmp_path: Path, *, environment: str = "test", role: str = "Buchhalter", period="2026-05", **kw
):
    app = _create_test_app(tmp_path)
    app.config.update({**_make_eric_config(tmp_path, **kw), "ELSTER_ENVIRONMENT": environment})
    with app.extensions["db_session_factory"]() as db:
        company = _seed(db)
        _seed_bookings(db, company)
        vat_return = save_vat_return(
            session=db, company_id=company.id, period_label=period, changed_by="pytest"
        )
        user = User(
            username="anna", password_hash=hash_password("admin123"), role=role, tenant_id=None
        )
        db.add(user)
        db.flush()
        acknowledge_notices(session=db, user_id=user.id, version=NOTICE_VERSION, confirmed=True)
        db.commit()
        vat_return_id = vat_return.id
    client = app.test_client()
    client.post("/auth/login", data={"username": "anna", "password": "admin123"})
    return app, client, vat_return_id


def _text(response) -> str:
    assert response.status_code == 200
    return re.sub(r"\s+", " ", response.get_data(as_text=True))


def _send(client, vat_return_id: int, environment: str, **extra):
    return _text(
        client.post(
            f"/ustva/{vat_return_id}/elster-senden",
            data={"environment": environment, "confirmed": "1", **extra},
            follow_redirects=True,
        )
    )


def _state(app, vat_return_id: int):
    with app.extensions["db_session_factory"]() as db:
        vat_return = db.get(VatReturn, vat_return_id)
        items = list_elster_submissions(session=db, company_id=vat_return.company_id)
        return vat_return.status, [(i.environment, i.transport, i.status) for i in items]


def test_check_page_sends_nothing_and_test_send_is_no_filing(tmp_path: Path) -> None:
    app, client, vat_return_id = _setup(tmp_path)
    overview = _text(client.get("/ustva"))
    assert f"/ustva/{vat_return_id}/elster-senden" in overview
    assert "ELSTER-Test</button>" not in overview

    page = _text(client.get(f"/ustva/{vat_return_id}/elster-senden"))
    assert "Testmodus:" in page
    assert "fehlerfrei" in page
    assert "Als Test an ELSTER senden" in page
    assert _state(app, vat_return_id) == ("erstellt", [])

    sent = _send(client, vat_return_id, "test")
    assert "Beim Finanzamt gilt sie nicht als abgegeben" in sent
    assert "Transferticket: ERIC-" in sent
    assert _state(app, vat_return_id) == ("erstellt", [("test", "eric", "transmitted")])
    assert "<td>nur getestet</td>" in _text(client.get("/ustva"))
    # Der Status stimmt auch, wenn die Liste der Übermittlungen gefiltert ist.
    assert "<td>nur getestet</td>" in _text(client.get("/ustva?elster_status=failed"))


def test_production_send_happens_once(tmp_path: Path) -> None:
    app, client, vat_return_id = _setup(tmp_path, environment="production")
    page = _text(client.get(f"/ustva/{vat_return_id}/elster-senden"))
    assert "Echtbetrieb:" in page
    assert "Verbindlich an das Finanzamt senden" in page

    assert "Das Finanzamt hat die Meldung erhalten" in _send(client, vat_return_id, "production")
    expected = ("uebermittelt", [("production", "eric", "transmitted")])
    assert _state(app, vat_return_id) == expected
    assert "<td>übermittelt</td>" in _text(client.get("/ustva"))

    page = _text(client.get(f"/ustva/{vat_return_id}/elster-senden"))
    assert "beim Finanzamt eingegangen" in page
    assert 'name="confirmed"' not in page
    assert ALREADY_FILED_MESSAGE in _send(client, vat_return_id, "production")
    assert _state(app, vat_return_id) == expected

    with app.extensions["db_session_factory"]() as db:
        checked = preflight_vat_return(
            session=db,
            vat_return_id=vat_return_id,
            environment="production",
            transport="eric",
            requested_by="anna",
            config=app.config,
        )
    assert ALREADY_FILED_MESSAGE in checked["errors"]


def test_production_instance_can_send_a_test_first(tmp_path: Path) -> None:
    app, client, vat_return_id = _setup(tmp_path, environment="production")
    url = f"/ustva/{vat_return_id}/elster-senden"
    assert "Als Test senden</button>" in _text(client.get(url))

    sent = _send(client, vat_return_id, "test")
    assert "Beim Finanzamt gilt sie nicht als abgegeben" in sent
    tested = ("test", "eric", "transmitted")
    assert _state(app, vat_return_id) == ("erstellt", [tested])
    with app.extensions["db_session_factory"]() as db:
        company_id = db.get(VatReturn, vat_return_id).company_id
        payload = list_elster_submissions(session=db, company_id=company_id)[0].payload_xml
    assert "<Testmerker>700000004</Testmerker>" in payload

    # Der Test verhindert die Abgabe nicht, und nach der Abgabe entfällt er.
    assert "Verbindlich an das Finanzamt senden</button>" in sent
    filed = _send(client, vat_return_id, "production")
    assert "Das Finanzamt hat die Meldung erhalten" in filed
    assert "Als Test senden</button>" not in filed
    status, submissions = _state(app, vat_return_id)
    assert status == "uebermittelt"
    assert sorted(submissions) == [("production", "eric", "transmitted"), tested]


def test_no_test_button_without_certificate_or_role(tmp_path: Path) -> None:
    app, client, vat_return_id = _setup(tmp_path, environment="production", role="Pruefer")
    url = f"/ustva/{vat_return_id}/elster-senden"
    assert "Als Test senden</button>" not in _text(client.get(url))
    with app.extensions["db_session_factory"]() as db:
        db.query(User).filter_by(username="anna").one().role = "Buchhalter"
        db.commit()
    assert "Als Test senden</button>" in _text(client.get(url))
    app.config["ELSTER_CERTIFICATE_PATH"] = None
    assert "Als Test senden</button>" not in _text(client.get(url))


def test_test_instance_never_files_for_real(tmp_path: Path) -> None:
    app, _, vat_return_id = _setup(tmp_path)
    with app.extensions["db_session_factory"]() as db:
        with pytest.raises(ElsterError, match="ELSTER_ENVIRONMENT=production"):
            submit_vat_return(
                session=db,
                vat_return_id=vat_return_id,
                environment="production",
                transport="eric",
                changed_by="anna",
                config=app.config,
            )
    assert _state(app, vat_return_id) == ("erstellt", [("production", "eric", "failed")])


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ({"confirmed": ""}, "Bitte bestätigen Sie das Senden."),
        ({"environment": "production"}, "Umgebung hat sich geändert"),
    ],
)
def test_send_needs_confirmation_for_this_environment(
    tmp_path: Path, data: dict[str, str], message: str
) -> None:
    app, client, vat_return_id = _setup(tmp_path)
    form = {"environment": "test", "confirmed": "1", **data}
    url = f"/ustva/{vat_return_id}/elster-senden"
    assert message in _text(client.post(url, data=form, follow_redirects=True))
    assert _state(app, vat_return_id) == ("erstellt", [])


def test_failed_check_and_rejection_are_shown(tmp_path: Path) -> None:
    app, client, vat_return_id = _setup(tmp_path, status="failed")
    page = _text(client.get(f"/ustva/{vat_return_id}/elster-senden"))
    assert "nicht bestanden" in page
    assert "ERiC-Prüfung fehlgeschlagen: ERiC runner failed 2026-05" in page
    assert 'name="confirmed"' not in page

    rejected = _send(client, vat_return_id, "test")
    assert "ELSTER hat die Meldung nicht angenommen: ERiC runner failed 2026-05" in rejected
    assert _state(app, vat_return_id) == ("erstellt", [("test", "eric", "failed")])


def test_missing_certificate_still_allows_the_check(tmp_path: Path) -> None:
    app, client, vat_return_id = _setup(tmp_path)
    app.config["ELSTER_CERTIFICATE_PATH"] = None
    page = _text(client.get(f"/ustva/{vat_return_id}/elster-senden"))
    assert "fehlerfrei" in page
    assert "Zum Senden fehlt ein gültiges ELSTER-Zertifikat" in page
    assert 'name="confirmed"' not in page
    assert "Es ist kein ELSTER-Zertifikat hinterlegt." in _send(client, vat_return_id, "test")


def test_unconfirmed_notices_lead_to_the_notices(tmp_path: Path) -> None:
    app, client, vat_return_id = _setup(tmp_path)
    with app.extensions["db_session_factory"]() as db:
        db.add(
            User(
                username="neu",
                password_hash=hash_password("admin123"),
                role="Buchhalter",
                tenant_id=None,
            )
        )
        db.commit()
    other = app.test_client()
    other.post("/auth/login", data={"username": "neu", "password": "admin123"})
    url = f"/ustva/{vat_return_id}/elster-senden"
    assert other.get(url).location.startswith("/ustva/elster-hinweise?company_id=")
    sent = other.post(url, data={"environment": "test", "confirmed": "1"})
    assert sent.location.startswith("/ustva/elster-hinweise?company_id=")
    assert _state(app, vat_return_id) == ("erstellt", [])


def test_auditor_may_check_but_not_send(tmp_path: Path) -> None:
    app, client, vat_return_id = _setup(tmp_path, role="Pruefer")
    page = _text(client.get(f"/ustva/{vat_return_id}/elster-senden"))
    assert "darf prüfen, aber nicht senden" in page
    _send(client, vat_return_id, "test")
    assert _state(app, vat_return_id) == ("erstellt", [])


def test_other_tenant_has_no_access(tmp_path: Path) -> None:
    app, client, vat_return_id = _setup(tmp_path)
    assert client.get("/ustva/9999/elster-senden").status_code == 404

    from domain.models import Tenant

    with app.extensions["db_session_factory"]() as db:
        tenant = Tenant(name="Fremd")
        db.add(tenant)
        db.flush()
        db.query(User).filter_by(username="anna").one().tenant_id = tenant.id
        db.commit()
    assert client.get(f"/ustva/{vat_return_id}/elster-senden").status_code in (403, 404)
    client.post(
        f"/ustva/{vat_return_id}/elster-senden", data={"environment": "test", "confirmed": "1"}
    )
    assert _state(app, vat_return_id) == ("erstellt", [])
