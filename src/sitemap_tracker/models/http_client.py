"""Gemeinsamer HTTP-Zugang fuer alle Abrufe (Crawl, robots.txt, Sitemap, Dateien).

An einer Stelle geregelt, damit kein Abruf davon abweicht:

- Cookies gehoeren dem Host, den der Anwender eingegeben hat. Weiterleitungen und
  Adressen aus fremden Sitemaps bekommen sie nicht.
- Eine oeffentliche Website darf keine Abrufe im lokalen Netz des Anwenders ausloesen.
- Zertifikate werden geprueft, ausser der Anwender schaltet das ab.
- Antworten werden nur bis zu einer Obergrenze in den Speicher geladen.
"""

from __future__ import annotations

import ipaddress
import ssl
from dataclasses import dataclass
from functools import lru_cache
from http.cookiejar import Cookie

import httpx
import truststore

from ..i18n import t

MAX_SEITE_BYTES = 50 * 1024 * 1024
# Der Sitemap-Standard erlaubt 50 MB je Datei.
MAX_SITEMAP_BYTES = 60 * 1024 * 1024
# RFC 9309 verlangt mindestens 500 KiB, der Rest darf ignoriert werden.
MAX_ROBOTS_BYTES = 512 * 1024


class AntwortZuGrossError(Exception):
    """Die Antwort ueberschreitet die erlaubte Groesse."""

    def __init__(self, max_bytes: int) -> None:
        super().__init__(t("error.too_large", size=max_bytes // (1024 * 1024)))


class ZielNichtErlaubtError(Exception):
    """Eine oeffentliche Website verweist auf eine Adresse im lokalen Netz."""

    def __init__(self, host: str) -> None:
        super().__init__(t("error.internal_target", host=host))


@dataclass
class Antwort:
    """Das Ergebnis eines begrenzten Abrufs."""

    response: httpx.Response
    """Status, Header und Weiterleitungen (ohne Inhalt)."""

    text: str
    """Der dekodierte Inhalt, bei Ueberschreitung nur der Anfang."""

    groesse: int
    """Gelesene Bytes, bei Ueberschreitung die angekuendigte Groesse."""

    vollstaendig: bool
    """False, wenn die Obergrenze erreicht wurde."""


@lru_cache(maxsize=1)
def _pruefender_kontext() -> ssl.SSLContext:
    """TLS-Kontext, der gegen den Zertifikatsspeicher des Betriebssystems prueft.

    Dort liegen auch die Stammzertifikate von Firmenproxys, die in der mit httpx
    gelieferten Liste fehlen.
    """
    return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)


def ist_zertifikatsfehler(error: BaseException) -> bool:
    """Erkennt abgelehnte Zertifikate von httpx und Chromium.

    httpx uebernimmt nur den Meldungstext, und der kommt unter Windows in der Sprache
    des Systems. Deshalb zaehlt die urspruengliche Ausnahme.

    Args:
        error:
            Die aufgetretene Ausnahme.

    Returns:
        True bei einem abgelehnten Zertifikat.
    """
    aktuell: BaseException | None = error
    while aktuell is not None:
        if isinstance(aktuell, ssl.SSLCertVerificationError) or "net::ERR_CERT_" in str(aktuell):
            return True
        aktuell = aktuell.__cause__ or aktuell.__context__
    return False


def _host(url: str) -> str:
    """Host einer URL in ASCII-Schreibweise, leer bei ungueltiger URL."""
    try:
        return httpx.URL(url).raw_host.decode("ascii").lower()
    except (httpx.InvalidURL, UnicodeError):
        return ""


def _ist_lokal(host: str) -> bool:
    """Prueft, ob der Host schon am Namen als lokale Adresse erkennbar ist.

    Namen werden nicht aufgeloest: hinter einem Firmenproxy ginge das nicht, und
    interne Anmeldeseiten sind dort ein normales Weiterleitungsziel.
    """
    try:
        return not ipaddress.ip_address(host).is_global
    except ValueError:
        return "." not in host.rstrip(".") or host.rstrip(".").endswith(".localhost")


def gebundene_cookies(cookies: list[dict[str, str]] | None, url: str) -> httpx.Cookies:
    """Baut einen Cookie-Speicher, der nur fuer den Host von ``url`` gilt.

    Bei https-Zielen gehen die Cookies ausserdem nie ueber unverschluesseltes http.

    Args:
        cookies:
            Cookies als ``{"name": ..., "value": ...}``.
        url:
            Die vom Anwender eingegebene Adresse.

    Returns:
        Der Cookie-Speicher, leer bei ungueltiger URL.
    """
    speicher = httpx.Cookies()
    host = _host(url)
    if not host:
        return speicher
    if ":" in host:
        host = f"[{host}]"
    # http.cookiejar haengt an Namen ohne Punkt intern ".local" an.
    domain = host if "." in host else f"{host}.local"
    for eintrag in cookies or []:
        speicher.jar.set_cookie(
            Cookie(
                version=0,
                name=eintrag.get("name", ""),
                value=eintrag.get("value", ""),
                port=None,
                port_specified=False,
                domain=domain,
                domain_specified=False,
                domain_initial_dot=False,
                path="/",
                path_specified=True,
                secure=url.lower().startswith("https:"),
                expires=None,
                discard=True,
                comment=None,
                comment_url=None,
                rest={},
            )
        )
    return speicher


def erstelle_client(
    start_url: str,
    *,
    cookies: list[dict[str, str]] | None = None,
    timeout: float = 30.0,
    user_agent: str = "",
    proxy: str = "",
    verify_tls: bool = True,
) -> httpx.AsyncClient:
    """Erstellt den HTTP-Client fuer Abrufe rund um ``start_url``.

    Args:
        start_url:
            Die vom Anwender eingegebene Adresse. An ihren Host sind die Cookies
            gebunden, und sie entscheidet, ob lokale Ziele erlaubt sind.
        cookies:
            Optionale Cookies.
        timeout:
            Timeout in Sekunden.
        user_agent:
            Optionaler User-Agent.
        proxy:
            Optionale Proxy-URL.
        verify_tls:
            Zertifikate pruefen.

    Returns:
        Der konfigurierte Client, zu verwenden mit ``async with``.
    """
    lokal_erlaubt = _ist_lokal(_host(start_url))

    async def pruefe_ziel(request: httpx.Request) -> None:
        # httpx ruft den Haken auch vor jeder Weiterleitung auf.
        host = request.url.raw_host.decode("ascii").lower()
        if not lokal_erlaubt and _ist_lokal(host):
            raise ZielNichtErlaubtError(host)

    return httpx.AsyncClient(
        timeout=float(timeout),
        follow_redirects=True,
        verify=_pruefender_kontext() if verify_tls else False,
        cookies=gebundene_cookies(cookies, start_url),
        headers={"User-Agent": user_agent} if user_agent else None,
        proxy=proxy.strip() or None,
        event_hooks={"request": [pruefe_ziel]},
    )


async def hole(client: httpx.AsyncClient, url: str, max_bytes: int) -> Antwort:
    """Laedt eine URL und bricht nach ``max_bytes`` entpackten Bytes ab.

    Args:
        client:
            Der Client aus ``erstelle_client``.
        url:
            Die abzurufende URL.
        max_bytes:
            Obergrenze fuer den Inhalt.

    Returns:
        Die Antwort. Ob sie vollstaendig ist, steht in ``vollstaendig``.
    """
    async with client.stream("GET", url) as response:
        teile: list[bytes] = []
        gelesen = 0
        vollstaendig = True
        async for teil in response.aiter_bytes():
            teile.append(teil)
            gelesen += len(teil)
            if gelesen > max_bytes:
                vollstaendig = False
                break
    inhalt = b"".join(teile)[:max_bytes]
    # Der Inhalt ist schon entpackt, die Kodierung ergibt sich aus dem Content-Type.
    content_type = response.headers.get("content-type", "")
    text = httpx.Response(200, headers={"content-type": content_type}, content=inhalt).text
    groesse = gelesen
    if not vollstaendig:
        angekuendigt = response.headers.get("content-length", "")
        groesse = max(gelesen, int(angekuendigt) if angekuendigt.isdecimal() else 0)
    return Antwort(response=response, text=text, groesse=groesse, vollstaendig=vollstaendig)
