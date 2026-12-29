"""Startoptionen fuer Chromium, gemeinsam fuer Crawl und Vorschau."""

from __future__ import annotations

import os
import sys
from typing import TYPE_CHECKING, TypedDict

from ..i18n import t

if TYPE_CHECKING:
    from playwright.async_api import Browser, Playwright, ProxySettings


class BrowserOptionen(TypedDict):
    """Argumente fuer ``chromium.launch``."""

    headless: bool
    args: list[str]
    chromium_sandbox: bool


class BrowserStartError(Exception):
    """Chromium startet nicht, die Meldung nennt Ursache und Abhilfe."""


def startfehler(error: Exception) -> Exception:
    """Uebersetzt den Abbruch wegen gesperrter Sandbox in eine verstaendliche Meldung.

    Ubuntu ab 23.10 erlaubt die noetigen User-Namespaces nur Programmen mit
    AppArmor-Profil. Google Chrome bringt eines mit, das Chromium von Playwright nicht.

    Args:
        error:
            Die Ausnahme von ``chromium.launch``.

    Returns:
        Ein ``BrowserStartError`` bei gesperrter Sandbox, sonst ``error`` unveraendert.
    """
    if "no usable sandbox" in str(error).lower():
        return BrowserStartError(t("error.browser_sandbox"))
    return error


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


async def starte_browser(playwright: Playwright, *, headless: bool, proxy: str = "") -> Browser:
    """Startet das installierte Google Chrome, sonst das Chromium von Playwright.

    Args:
        playwright:
            Die laufende Playwright-Instanz.
        headless:
            Ohne sichtbares Fenster starten.
        proxy:
            Optionale Proxy-URL. Chromium liest sie nicht aus der Umgebung.

    Returns:
        Der gestartete Browser.

    Raises:
        BrowserStartError:
            Das System sperrt die Sandbox.
    """
    einstellungen: ProxySettings | None = {"server": proxy} if proxy else None
    try:
        return await playwright.chromium.launch(channel="chrome", proxy=einstellungen, **browser_optionen(headless))
    except Exception:
        pass
    try:
        return await playwright.chromium.launch(proxy=einstellungen, **browser_optionen(headless))
    except Exception as e:
        raise startfehler(e) from e
