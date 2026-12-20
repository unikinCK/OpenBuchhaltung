"""Schlanker Client für die REST-API v2 einer selbst betriebenen Documenso-Instanz (ADR-014).

Documenso läuft als eigener Dienst und wird nur über HTTP angesprochen; sein Code (AGPL) ist
nicht Teil von OpenBuchhaltung. Weiterleitungen folgt der Client nicht, damit der API-Token nie
an einen anderen Host geht.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4

logger = logging.getLogger(__name__)

HTTP_TIMEOUT_SECONDS = 30
MAX_JSON_BYTES = 5 * 1024 * 1024
MAX_PDF_BYTES = 100 * 1024 * 1024


class DocumensoError(RuntimeError):
    """Documenso ist nicht eingerichtet, nicht erreichbar oder lehnt die Anfrage ab."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True, slots=True)
class DocumensoConfig:
    base_url: str
    public_url: str
    api_token: str


def signing_enabled(app_config: Mapping[str, Any]) -> bool:
    return bool(
        str(app_config.get("DOCUMENSO_URL") or "").strip()
        and str(app_config.get("DOCUMENSO_API_TOKEN") or "").strip()
    )


def _base_url(raw: object, variable: str) -> str:
    url = str(raw or "").strip().rstrip("/")
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username:
        raise DocumensoError(f"{variable} muss eine http(s)-Adresse ohne Zugangsdaten sein.")
    return url


def load_documenso_config(app_config: Mapping[str, Any]) -> DocumensoConfig:
    if not signing_enabled(app_config):
        raise DocumensoError(
            "Unterschriften sind nicht eingerichtet: DOCUMENSO_URL und DOCUMENSO_API_TOKEN setzen."
        )
    base_url = _base_url(app_config.get("DOCUMENSO_URL"), "DOCUMENSO_URL")
    public = app_config.get("DOCUMENSO_PUBLIC_URL")
    return DocumensoConfig(
        base_url=base_url,
        public_url=_base_url(public, "DOCUMENSO_PUBLIC_URL") if public else base_url,
        api_token=str(app_config["DOCUMENSO_API_TOKEN"]).strip(),
    )


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # noqa: ANN002, ANN003
        return None


_OPENER = build_opener(_NoRedirect)


class DocumensoClient:
    def __init__(self, config: DocumensoConfig) -> None:
        self.config = config

    # --- Aufrufe ---------------------------------------------------------------------

    def create_envelope(self, payload: dict[str, Any], *, file_name: str, content: bytes) -> str:
        """Legt einen Entwurf mit einer PDF-Datei an und liefert die Envelope-ID."""
        boundary = f"obh-{uuid4().hex}"
        safe_name = "".join("_" if char in '"\\\r\n' else char for char in file_name)
        body = b"".join(
            (
                f"--{boundary}\r\n"
                'Content-Disposition: form-data; name="payload"\r\n\r\n'.encode(),
                json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                f"\r\n--{boundary}\r\n"
                f'Content-Disposition: form-data; name="files"; filename="{safe_name}"\r\n'
                "Content-Type: application/pdf\r\n\r\n".encode(),
                content,
                f"\r\n--{boundary}--\r\n".encode(),
            )
        )
        result = self._json(
            "POST",
            "/envelope/create",
            data=body,
            content_type=f"multipart/form-data; boundary={boundary}",
        )
        envelope_id = str(result.get("id") or "")
        if not envelope_id:
            raise DocumensoError("Documenso hat keine Kennung für das Dokument geliefert.")
        return envelope_id

    def distribute(self, envelope_id: str) -> None:
        self._post("/envelope/distribute", {"envelopeId": envelope_id})

    def get_envelope(self, envelope_id: str) -> dict[str, Any]:
        return self._json("GET", f"/envelope/{quote(envelope_id, safe='')}")

    def cancel(self, envelope_id: str, reason: str | None = None) -> None:
        body = {"envelopeId": envelope_id}
        if reason:
            body["reason"] = reason
        self._post("/envelope/cancel", body)

    def delete(self, envelope_id: str) -> None:
        self._post("/envelope/delete", {"envelopeId": envelope_id})

    def download_signed(self, envelope_item_id: str) -> bytes:
        content = self._request(
            "GET",
            f"/envelope/item/{quote(envelope_item_id, safe='')}/download?version=signed",
            accept="application/pdf",
            max_bytes=MAX_PDF_BYTES,
        )
        if not content.startswith(b"%PDF-"):
            raise DocumensoError("Documenso hat kein PDF geliefert.")
        return content

    # --- HTTP ------------------------------------------------------------------------

    def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        return self._json(
            "POST", path, data=json.dumps(body).encode("utf-8"), content_type="application/json"
        )

    def _json(
        self, method: str, path: str, *, data: bytes | None = None, content_type: str | None = None
    ) -> dict[str, Any]:
        raw = self._request(method, path, data=data, content_type=content_type)
        try:
            result = json.loads(raw or b"{}")
        except ValueError as exc:
            raise DocumensoError("Documenso lieferte keine gültige JSON-Antwort.") from exc
        if not isinstance(result, dict):
            raise DocumensoError("Documenso lieferte eine unerwartete Antwort.")
        return result

    def _request(
        self,
        method: str,
        path: str,
        *,
        data: bytes | None = None,
        content_type: str | None = None,
        accept: str = "application/json",
        max_bytes: int = MAX_JSON_BYTES,
    ) -> bytes:
        request = Request(f"{self.config.base_url}/api/v2{path}", data=data, method=method)
        request.add_header("Authorization", f"Bearer {self.config.api_token}")
        request.add_header("Accept", accept)
        if content_type:
            request.add_header("Content-Type", content_type)
        try:
            with _OPENER.open(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
                raw = response.read(max_bytes + 1)
        except HTTPError as exc:
            raise _http_error(exc) from exc
        except (URLError, TimeoutError, OSError) as exc:
            logger.warning("Documenso nicht erreichbar: %s", exc)
            raise DocumensoError(f"Documenso nicht erreichbar ({type(exc).__name__}).") from exc
        if len(raw) > max_bytes:
            raise DocumensoError("Die Antwort von Documenso ist zu groß.")
        return raw


def _http_error(exc: HTTPError) -> DocumensoError:
    detail = ""
    try:
        body = json.loads(exc.read(MAX_JSON_BYTES) or b"{}")
        if isinstance(body, dict):
            detail = " ".join(str(body.get("message") or body.get("error") or "").split())[:300]
    except (ValueError, OSError):
        pass
    logger.warning("Documenso HTTP %s: %s", exc.code, detail)
    if exc.code == 401:
        message = "Documenso lehnt den API-Token ab (DOCUMENSO_API_TOKEN prüfen)"
    else:
        message = f"Documenso meldet HTTP {exc.code}"
    return DocumensoError(f"{message}: {detail}" if detail else f"{message}.", status=exc.code)


def build_client(app_config: Mapping[str, Any]) -> DocumensoClient:
    """Erzeugt den Client; in Tests durch einen Fake ersetzt."""
    return DocumensoClient(load_documenso_config(app_config))
