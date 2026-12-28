"""Schreibt Dateien, die nur der angemeldete Benutzer lesen darf."""

from __future__ import annotations

import os
from pathlib import Path


def schreibe_privat(datei: Path, text: str) -> None:
    """Schreibt Text als UTF-8 mit den Rechten 0600.

    Unter Windows gelten die Rechte des Benutzerordners.

    Args:
        datei:
            Zieldatei, wird ueberschrieben.
        text:
            Der Inhalt.
    """
    deskriptor = os.open(datei, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(deskriptor, "w", encoding="utf-8") as ausgabe:
        if os.name == "posix":
            os.chmod(datei, 0o600)  # bestehende Dateien behalten sonst ihre alten Rechte
        ausgabe.write(text)
