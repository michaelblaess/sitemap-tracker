"""Startoptionen fuer Chromium, gemeinsam fuer Crawl und Vorschau."""

from __future__ import annotations

import os
import sys
from typing import TypedDict


class BrowserOptionen(TypedDict):
    """Argumente fuer ``chromium.launch``."""

    headless: bool
    args: list[str]
    chromium_sandbox: bool


def browser_optionen(headless: bool) -> BrowserOptionen:
    """Startoptionen mit eingeschalteter Sandbox.

    Die Seiten sind fremder Inhalt, die Sandbox trennt sie vom System. Nur als root
    unter Linux (ueblich in Containern) startet Chromium mit Sandbox nicht.

    Args:
        headless:
            Ohne sichtbares Fenster starten.

    Returns:
        Die Argumente fuer ``chromium.launch``.
    """
    als_root = sys.platform.startswith("linux") and os.geteuid() == 0
    return {
        "headless": headless,
        "args": ["--disable-gpu", "--disable-dev-shm-usage"],
        "chromium_sandbox": not als_root,
    }
