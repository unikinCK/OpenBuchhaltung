"""Kleiner IMAP-Testserver mit TLS: genug Protokoll für das Belegpostfach.

Merkt sich alle Befehle, damit die Tests belegen können, dass der Abruf nur liest.
"""

from __future__ import annotations

import base64
import re
import socket
import socketserver
import ssl
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def server_certificate(directory: Path) -> Path:
    """Selbst signiertes Zertifikat für ``localhost``; Schlüssel und Zertifikat in einer Datei."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=2))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    path = directory / "imap.pem"
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        + certificate.public_bytes(serialization.Encoding.PEM)
    )
    return path


@dataclass
class Mail:
    uid: int
    raw: bytes
    received: datetime
    size: int | None = None  # abweichende Größenangabe des Servers


@dataclass
class ImapState:
    username: str = "belege@example.com"
    password: str = "test-passwort"
    # Ordner in der Schreibweise des Protokolls (modifiziertes UTF-7)
    folders: dict[str, list[Mail]] = field(default_factory=dict)
    uid_validity: int = 4000000001
    login_reply: str | None = None
    commands: list[str] = field(default_factory=list)


class _Handler(socketserver.StreamRequestHandler):
    def send(self, line: str | bytes) -> None:
        self.wfile.write((line if isinstance(line, bytes) else line.encode()) + b"\r\n")

    def handle(self) -> None:
        try:
            self._serve()
        except (OSError, ValueError):
            pass

    def _serve(self) -> None:
        state: ImapState = self.server.state
        if not self.server.starttls:
            self._wrap()
        self.send("* OK bereit")
        folder: list[Mail] = []
        while line := self.rfile.readline():
            tag, _, rest = line.decode().strip().partition(" ")
            state.commands.append(rest)
            command = rest.split(" ", 1)[0].upper()
            if command == "CAPABILITY":
                extra = " STARTTLS" if self.server.offer_starttls else ""
                self.send(f"* CAPABILITY IMAP4rev1 AUTH=PLAIN{extra}")
                self.send(f"{tag} OK fertig")
            elif command == "STARTTLS":
                self.send(f"{tag} OK fertig")
                self._wrap()
            elif command in {"LOGIN", "AUTHENTICATE"}:
                if command == "LOGIN":
                    user, password = (
                        re.sub(r"\\(.)", r"\1", part[1:-1] if part[0] == '"' else part)
                        for part in re.findall(r'"(?:\\.|[^"\\])*"|\S+', rest)[1:]
                    )
                else:
                    self.send("+ ")
                    _, user, password = base64.b64decode(self.rfile.readline()).decode().split("\0")
                if state.login_reply:
                    self.send(f"{tag} {state.login_reply}")
                elif (user, password) == (state.username, state.password):
                    self.send(f"{tag} OK fertig")
                else:
                    self.send(f"{tag} NO [AUTHENTICATIONFAILED] {rest}")
            elif command == "LIST":
                self.send('* LIST (\\Noselect) "/" "Archiv"')
                for name in state.folders:
                    self.send(f'* LIST (\\HasNoChildren) "/" "{name}"')
                self.send(f"{tag} OK fertig")
            elif command in {"EXAMINE", "SELECT"}:
                name = rest.split(" ", 1)[1].strip('"')
                if name not in state.folders:
                    self.send(f"{tag} NO gibt es nicht")
                    continue
                folder = state.folders[name]
                self.send(f"* {len(folder)} EXISTS")
                self.send(f"* OK [UIDVALIDITY {state.uid_validity}]")
                self.send(f"{tag} OK [READ-ONLY]")
            elif rest.upper().startswith("UID SEARCH"):
                match = re.search(r"SINCE (\d+)-(\w+)-(\d+)", rest)
                found = folder
                if match:
                    since = (int(match[3]), MONTHS.index(match[2]) + 1, int(match[1]))
                    found = [m for m in folder if m.received.timetuple()[:3] >= since]
                self.send("* SEARCH " + " ".join(str(mail.uid) for mail in found))
                self.send(f"{tag} OK fertig")
            elif rest.upper().startswith("UID FETCH"):
                _, _, uids, what = rest.split(" ", 3)
                wanted = {int(uid) for uid in uids.split(",")}
                for number, mail in enumerate(folder, 1):
                    if mail.uid not in wanted:
                        continue
                    if partial := re.search(r"BODY\.PEEK\[\]<0\.(\d+)>", what):
                        body = mail.raw[: int(partial[1])]
                        self.send(f"* {number} FETCH (UID {mail.uid} BODY[]<0> {{{len(body)}}}")
                        self.wfile.write(body)
                        self.send(")")
                    else:
                        date = (
                            f"{mail.received.day:02d}-{MONTHS[mail.received.month - 1]}-"
                            f"{mail.received:%Y %H:%M:%S} +0000"
                        )
                        self.send(
                            f"* {number} FETCH (UID {mail.uid} RFC822.SIZE "
                            f'{mail.size or len(mail.raw)} INTERNALDATE "{date}")'
                        )
                self.send(f"{tag} OK fertig")
            elif command == "LOGOUT":
                self.send("* BYE")
                self.send(f"{tag} OK fertig")
                return
            else:
                self.send(f"{tag} BAD unbekannt")

    def _wrap(self) -> None:
        self.request = self.server.tls.wrap_socket(self.request, server_side=True)
        self.rfile = self.request.makefile("rb")
        self.wfile = self.request.makefile("wb", buffering=0)


class ImapServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, certificate: Path, *, starttls: bool = False, offer: bool = True) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.state = ImapState()
        self.starttls = starttls
        self.offer_starttls = starttls and offer
        self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.tls.load_cert_chain(certificate)
        threading.Thread(target=self.serve_forever, args=(0.01,), daemon=True).start()

    @property
    def port(self) -> int:
        return self.server_address[1]

    def shutdown_request(self, request) -> None:
        try:
            request.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.close_request(request)
