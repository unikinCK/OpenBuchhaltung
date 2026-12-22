"""ctypes-Anbindung an ``libotto``: lädt Dokumente vom OTTER-Server der Finanzverwaltung.

``libotto`` gehört zum ERiC-Paket und liegt im selben ``lib``-Verzeichnis (ADR-011). Wie ERiC wird
sie nur im Runner-Prozess geladen (``app.services.eric_runner``, Modus ``fetch``).
"""

from __future__ import annotations

import ctypes
import sys
from pathlib import Path

from app.services.eric import EricError, resolve_library_dir

OTTO_OK = 0


def library_file_name() -> str:
    if sys.platform == "darwin":
        return "libotto.dylib"
    if sys.platform.startswith("win"):
        return "otto.dll"
    return "libotto.so"


class OttoClient:
    """Eine Otto-Instanz; als Kontextmanager mit Freigabe am Ende."""

    def __init__(self, library_path: str | Path, log_dir: str | Path) -> None:
        self.library_file = resolve_library_dir(library_path) / library_file_name()
        self.log_dir = Path(log_dir)
        self._lib: ctypes.CDLL | None = None
        self._instance = ctypes.c_void_p()

    def __enter__(self) -> OttoClient:
        self.log_dir.mkdir(parents=True, exist_ok=True)
        try:
            lib = ctypes.CDLL(str(self.library_file))
        except OSError as exc:
            raise EricError(f"Otto-Bibliothek nicht ladbar: {exc}") from exc
        self._declare(lib)
        self._lib = lib
        self._check(
            lib.OttoInstanzErzeugen(
                str(self.log_dir).encode("utf-8"), None, None, ctypes.byref(self._instance)
            )
        )
        return self

    def __exit__(self, *exc_info: object) -> None:
        if self._lib is not None and self._instance:
            self._lib.OttoInstanzFreigeben(self._instance)
        self._lib = None

    @staticmethod
    def _declare(lib: ctypes.CDLL) -> None:
        handle, text = ctypes.c_void_p, ctypes.c_char_p
        signatures = {
            "OttoInstanzErzeugen": ([text, handle, handle, ctypes.POINTER(handle)], ctypes.c_int),
            "OttoInstanzFreigeben": ([handle], ctypes.c_int),
            "OttoRueckgabepufferErzeugen": ([handle, ctypes.POINTER(handle)], ctypes.c_int),
            "OttoRueckgabepufferGroesse": ([handle], ctypes.c_uint64),
            "OttoRueckgabepufferInhalt": ([handle], handle),
            "OttoRueckgabepufferFreigeben": ([handle], ctypes.c_int),
            "OttoDatenAbholen": (
                [handle, text, ctypes.c_uint32, text, text, text, text, handle],
                ctypes.c_int,
            ),
            "OttoHoleFehlertext": ([ctypes.c_int], text),
        }
        for name, (argtypes, restype) in signatures.items():
            function = getattr(lib, name)
            function.argtypes = argtypes
            function.restype = restype

    def _check(self, code: int) -> None:
        if code != OTTO_OK:
            text = self._lib.OttoHoleFehlertext(code) if self._lib else None
            detail = text.decode("utf-8", "replace") if text else "Otto-Fehler"
            raise EricError(f"{detail} ({code})", code)

    def fetch(
        self, object_id: str, *, size: int, certificate_path: str, pin: str, hersteller_id: str
    ) -> bytes:
        """Holt ein Dokument vollständig ab; Otto entschlüsselt es mit dem Zertifikat."""
        if self._lib is None:
            raise EricError("Otto ist nicht initialisiert.")
        buffer = ctypes.c_void_p()
        self._check(self._lib.OttoRueckgabepufferErzeugen(self._instance, ctypes.byref(buffer)))
        try:
            self._check(
                self._lib.OttoDatenAbholen(
                    self._instance,
                    object_id.encode("utf-8"),
                    # Nur ein Richtwert für den Puffer.
                    min(max(size, 0), 2**32 - 1),
                    certificate_path.encode("utf-8"),
                    pin.encode("utf-8"),
                    hersteller_id.encode("ascii"),
                    None,
                    buffer,
                )
            )
            length = self._lib.OttoRueckgabepufferGroesse(buffer)
            content = self._lib.OttoRueckgabepufferInhalt(buffer)
            return ctypes.string_at(content, length) if content and length else b""
        finally:
            self._lib.OttoRueckgabepufferFreigeben(buffer)
