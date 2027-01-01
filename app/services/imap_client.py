"""Nur lesender IMAP-Zugriff für das Belegpostfach (ADR-018).

Der Ordner wird mit ``EXAMINE`` geöffnet, Inhalte kommen per ``BODY.PEEK``: Der Abruf kann im
Postfach nichts ändern, auch nicht den Gelesen-Status.

Die Verbindung ist immer verschlüsselt (TLS ab Verbindungsbeginn oder STARTTLS) und prüft das
Zertifikat gegen den Servernamen. Schutz gegen SSRF: Der Name wird einmal aufgelöst, geprüft und
genau diese Adresse verbunden. Interne Adressen und andere Ports als 993 und 143 gehen nur für
Server, die der Betreiber in ``DOCUMENT_MAILBOX_ALLOWED_HOSTS`` freigibt; Link-Local-Adressen
(Cloud-Metadaten) nie.
"""

from __future__ import annotations

import base64
import imaplib
import ipaddress
import re
import socket
import ssl
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime

from app.services.document_fetch import AllowedHost, parse_allowed_hosts

SECURITY_SSL = "ssl"
SECURITY_STARTTLS = "starttls"
SECURITY_LABELS = {SECURITY_SSL: "TLS (Port 993)", SECURITY_STARTTLS: "STARTTLS (Port 143)"}
DEFAULT_PORTS = {SECURITY_SSL: 993, SECURITY_STARTTLS: 143}
TIMEOUT_SECONDS = 30.0
MAX_FOLDERS = 500
_FETCH_BATCH = 200
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_HOST_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.\-]*[A-Za-z0-9])?|[0-9A-Fa-f:]+")
# Vorübergehende Gründe für eine abgelehnte Anmeldung (RFC 5530): kein falsches Passwort.
_TEMPORARY_CODES = re.compile(rb"\[(UNAVAILABLE|INUSE|LIMIT|SERVERBUG|CONTACTADMIN)\b", re.I)


class ImapError(Exception):
    """Verbindung oder Abruf gescheitert."""


class ImapAuthError(ImapError):
    """Der Mailserver hat Benutzer oder Passwort abgelehnt."""


class ImapFolderError(ImapError):
    """Den Ordner gibt es nicht oder er lässt sich nicht öffnen."""


@dataclass(frozen=True, slots=True)
class ImapAccess:
    host: str
    port: int
    security: str
    username: str
    password: str

    def __repr__(self) -> str:  # das Passwort darf in keinem Log oder Traceback landen
        return f"ImapAccess({self.username!r} @ {self.host}:{self.port})"


@dataclass(frozen=True, slots=True)
class MessageInfo:
    uid: int
    size: int
    received_at: datetime | None


# ---------------------------------------------------------------------------
# Ordnernamen (modifiziertes UTF-7, RFC 3501 § 5.1.3)
# ---------------------------------------------------------------------------


def encode_folder(name: str) -> str:
    result: list[str] = []
    pending: list[str] = []

    def flush() -> None:
        if pending:
            raw = base64.b64encode("".join(pending).encode("utf-16-be")).decode("ascii")
            result.append("&" + raw.rstrip("=").replace("/", ",") + "-")
            pending.clear()

    for char in name:
        if " " <= char <= "~":
            flush()
            result.append("&-" if char == "&" else char)
        else:
            pending.append(char)
    flush()
    return "".join(result)


def decode_folder(raw: str) -> str:
    def decode(match: re.Match[str]) -> str:
        if not match[1]:
            return "&"
        data = match[1].replace(",", "/")
        try:
            return base64.b64decode(data + "=" * (-len(data) % 4)).decode("utf-16-be")
        except ValueError:
            return match[0]

    return re.sub(r"&([^-]*)-", decode, raw)


def _quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


_LIST_RE = re.compile(rb'\((?P<flags>[^)]*)\) (?:"(?:\\.|[^"\\])*"|NIL) (?P<name>.*)', re.S | re.I)


def _folder_from_list(item: object) -> str | None:
    """Ordnername aus einer LIST-Zeile; ``None`` für nicht auswählbare Ordner."""
    if isinstance(item, tuple):  # Name als Literal: (b'(...) "/" {12}', b'Name')
        head, name = item[0], item[1]
        match = _LIST_RE.match(head)
    elif isinstance(item, bytes):
        match = _LIST_RE.match(item)
        name = match["name"].strip() if match else b""
        if name.startswith(b'"') and name.endswith(b'"') and len(name) >= 2:
            name = re.sub(rb"\\(.)", rb"\1", name[1:-1])
    else:
        return None
    if match is None or not name:
        return None
    flags = match["flags"].lower()
    if b"\\noselect" in flags or b"\\nonexistent" in flags:
        return None
    return decode_folder(name.decode("utf-8", "replace"))


# ---------------------------------------------------------------------------
# Verbindung
# ---------------------------------------------------------------------------


def _resolve(host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


def _ssl_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


def _address_scope(address: str) -> str:
    """``public``, ``internal`` (privat, Loopback, CGNAT) oder ``blocked``."""
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.is_loopback:  # vor is_reserved: ::1 gilt auch als reserviert
        return "internal"
    if ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved:
        return "blocked"
    return "public" if ip.is_global else "internal"


def check_target(
    host: str, port: int, security: str, allowed: tuple[AllowedHost, ...]
) -> list[str]:
    """Prüft Server und Port gegen die Freigaben und liefert die zulässigen Adressen."""
    if security not in DEFAULT_PORTS:
        raise ImapError("Die Verschlüsselung muss TLS oder STARTTLS sein.")
    if not _HOST_RE.fullmatch(host):
        raise ImapError("Der Mailserver ist kein gültiger Servername.")
    # Ein Eintrag ohne Port gilt für die beiden üblichen IMAP-Ports.
    standard = port in DEFAULT_PORTS.values()
    explicit = any(
        entry.host == host.lower()
        and not entry.wildcard
        and (entry.port == port if entry.port is not None else standard)
        for entry in allowed
    )
    if not standard and not explicit:
        raise ImapError(
            "Zulässig sind die Ports 993 und 143. Andere Ports muss der Betreiber in "
            "DOCUMENT_MAILBOX_ALLOWED_HOSTS freigeben."
        )
    try:
        addresses = _resolve(host, port)
    except (OSError, UnicodeError) as exc:
        raise ImapError(f"Der Mailserver {host} ist nicht auflösbar.") from exc
    if not addresses:
        raise ImapError(f"Der Mailserver {host} ist nicht auflösbar.")
    for address in addresses:
        scope = _address_scope(address)
        if scope == "blocked" or (scope == "internal" and not explicit):
            raise ImapError(
                f"Der Mailserver {host} hat eine interne Adresse. Der Betreiber muss ihn dafür "
                "in DOCUMENT_MAILBOX_ALLOWED_HOSTS freigeben."
            )
    return list(dict.fromkeys(addresses))


class _PinnedIMAP4(imaplib.IMAP4):
    """Verbindet die vorher geprüfte Adresse; Zertifikat und SNI gelten dem Servernamen."""

    def __init__(
        self, host: str, port: int, *, address: str, context: ssl.SSLContext | None, timeout: float
    ) -> None:
        self._address = address
        self._context = context
        super().__init__(host, port, timeout=timeout)

    def _create_socket(self, timeout):
        sock = socket.create_connection((self._address, self.port), timeout)
        if self._context is None:
            return sock
        try:
            return self._context.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise


class ImapSession:
    """Angemeldete, nur lesende Sitzung; als Kontextmanager verwenden."""

    def __init__(
        self,
        access: ImapAccess,
        *,
        allowed_hosts: str | Iterable[str] | None = None,
        timeout: float = TIMEOUT_SECONDS,
    ) -> None:
        self._access = access
        try:
            self._allowed = parse_allowed_hosts(allowed_hosts)
        except ValueError as exc:
            raise ImapError("DOCUMENT_MAILBOX_ALLOWED_HOSTS ist ungültig.") from exc
        self._timeout = timeout
        self._connection: imaplib.IMAP4 | None = None

    def __enter__(self) -> ImapSession:
        access = self._access
        addresses = check_target(access.host, access.port, access.security, self._allowed)
        self._connection = self._connect(addresses)
        try:
            self._login()
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def close(self) -> None:
        connection, self._connection = self._connection, None
        if connection is None:
            return
        try:
            connection.logout()
        except (OSError, imaplib.IMAP4.error, ValueError):
            pass

    def _connect(self, addresses: list[str]) -> imaplib.IMAP4:
        access = self._access
        context = _ssl_context()
        error: Exception | None = None
        for address in addresses[:3]:
            connection = None
            try:
                connection = _PinnedIMAP4(
                    access.host,
                    access.port,
                    address=address,
                    context=context if access.security == SECURITY_SSL else None,
                    timeout=self._timeout,
                )
                if access.security == SECURITY_STARTTLS:
                    connection.starttls(ssl_context=context)
                return connection
            except ssl.SSLCertVerificationError as exc:
                self._shutdown(connection)
                raise ImapError(
                    f"Das TLS-Zertifikat von {access.host} ist ungültig: {exc.verify_message}."
                ) from exc
            except (OSError, imaplib.IMAP4.error, ValueError) as exc:
                self._shutdown(connection)
                error = exc
        if isinstance(error, ssl.SSLError):
            message = (
                f"{access.host} antwortet auf Port {access.port} nicht mit TLS. Bitte Port und "
                "Verschlüsselung prüfen."
            )
        elif isinstance(error, TimeoutError):
            message = f"{access.host} antwortet auf Port {access.port} nicht (Zeitlimit)."
        elif isinstance(error, imaplib.IMAP4.error) and access.security == SECURITY_STARTTLS:
            message = f"{access.host} bietet kein STARTTLS an. Ohne Verschlüsselung kein Abruf."
        else:
            message = f"Keine Verbindung zu {access.host} auf Port {access.port}."
        raise ImapError(message) from error

    @staticmethod
    def _shutdown(connection: imaplib.IMAP4 | None) -> None:
        if connection is not None:
            try:
                connection.shutdown()
            except OSError:
                pass

    def _login(self) -> None:
        access, connection = self._access, self._connection
        try:
            if access.username.isascii() and access.password.isascii():
                # imaplib setzt nur das Passwort in Anführungszeichen, nicht den Benutzer.
                connection.login(_quote(access.username), access.password)
            else:
                credentials = f"\0{access.username}\0{access.password}".encode()
                connection.authenticate("PLAIN", lambda _challenge: credentials)
        except (imaplib.IMAP4.abort, OSError) as exc:
            raise ImapError("Der Mailserver hat die Verbindung bei der Anmeldung beendet.") from exc
        except imaplib.IMAP4.error as exc:
            reply = exc.args[0] if exc.args else b""
            reply = reply if isinstance(reply, bytes) else str(reply).encode("utf-8", "replace")
            # ``from None``: Manche Server wiederholen den Befehl samt Passwort in der Antwort.
            if _TEMPORARY_CODES.search(reply):
                raise ImapError(
                    "Der Mailserver nimmt gerade keine Anmeldung an. Bitte später erneut versuchen."
                ) from None
            raise ImapAuthError(
                "Der Mailserver hat die Anmeldung abgelehnt. Bitte Benutzer und Passwort prüfen; "
                "manche Anbieter verlangen für IMAP ein eigenes App-Passwort oder erst eine "
                "Freischaltung."
            ) from None

    def _call(self, what: str, function, *args, **kwargs) -> list:
        try:
            status, data = function(*args, **kwargs)
        except (OSError, imaplib.IMAP4.error, ValueError) as exc:
            raise ImapError(f"{what} ist fehlgeschlagen ({exc.__class__.__name__}).") from exc
        if status != "OK":
            raise ImapError(f"{what} hat der Mailserver abgelehnt.")
        return data or []

    # -- Lesen --------------------------------------------------------------

    def folders(self) -> list[str]:
        data = self._call("Die Ordnerliste", self._connection.list)
        names = {name for item in data if (name := _folder_from_list(item))}
        return sorted(names, key=lambda name: (name.upper() != "INBOX", name.casefold()))[
            :MAX_FOLDERS
        ]

    def open_folder(self, folder: str) -> tuple[int, int]:
        """Öffnet den Ordner nur lesend; liefert UIDVALIDITY und Anzahl der Mails."""
        connection = self._connection
        try:
            status, data = connection.select(_quote(encode_folder(folder)), readonly=True)
        except (OSError, imaplib.IMAP4.error, ValueError) as exc:
            raise ImapError("Der Ordner lässt sich nicht öffnen.") from exc
        if status != "OK":
            raise ImapFolderError(f"Den Ordner „{folder}“ gibt es im Postfach nicht.")
        try:
            validity = int(connection.response("UIDVALIDITY")[1][0])
            count = int(data[0])
        except (TypeError, ValueError, IndexError) as exc:
            raise ImapError("Der Mailserver nennt keine UIDVALIDITY für den Ordner.") from exc
        return validity, count

    def search_since(self, since: date | None) -> list[int]:
        """UIDs der Mails, die ab ``since`` eingingen, älteste zuerst."""
        criteria = (
            ("SINCE", f"{since.day:02d}-{_MONTHS[since.month - 1]}-{since.year}")
            if since
            else ("ALL",)
        )
        data = self._call("Die Suche", self._connection.uid, "SEARCH", *criteria)
        return sorted({int(uid) for line in data if line for uid in line.split()})

    def message_infos(self, uids: list[int]) -> Iterator[MessageInfo]:
        for start in range(0, len(uids), _FETCH_BATCH):
            wanted = set(uids[start : start + _FETCH_BATCH])
            data = self._call(
                "Die Abfrage der Mails",
                self._connection.uid,
                "FETCH",
                ",".join(map(str, sorted(wanted))),
                "(UID RFC822.SIZE INTERNALDATE)",
            )
            for line in data:
                if not isinstance(line, bytes):
                    continue
                uid = re.search(rb"\bUID (\d+)", line)
                size = re.search(rb"\bRFC822\.SIZE (\d+)", line)
                if uid is None or size is None or int(uid[1]) not in wanted:
                    continue
                wanted.discard(int(uid[1]))
                yield MessageInfo(int(uid[1]), int(size[1]), _internal_date(line))

    def message(self, uid: int, *, max_bytes: int) -> bytes | None:
        """Rohdaten einer Mail; ``None``, wenn sie inzwischen nicht mehr im Ordner liegt.

        ``max_bytes`` begrenzt auch dann, wenn der Server eine falsche Größe gemeldet hat.
        """
        data = self._call(
            "Der Abruf einer Mail",
            self._connection.uid,
            "FETCH",
            str(uid),
            f"(UID BODY.PEEK[]<0.{max_bytes + 1}>)",
        )
        for item in data:
            if isinstance(item, tuple) and b"BODY[" in item[0].upper():
                return item[1]
        return None


def _internal_date(line: bytes) -> datetime | None:
    match = re.search(rb'INTERNALDATE "([^"]+)"', line)
    if match is None:
        return None
    try:
        return parsedate_to_datetime(match[1].decode("ascii").strip()).astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError, UnicodeError):
        return None
