"""Sitemap-Autodiscovery und -Loader.

Findet die offizielle Sitemap einer Website automatisch und laedt alle
enthaltenen URLs. Wird verwendet um gecrawlte URLs mit der offiziellen
Sitemap abzugleichen. Kann auch lokale XML-Dateien einlesen.
"""

from __future__ import annotations

import os
import xml.etree.ElementTree as ET
from collections.abc import Callable
from urllib.parse import urlparse, urlunparse

import httpx

from .crawl_result import friendly_error_message
from .http_client import MAX_SITEMAP_BYTES, AntwortZuGrossError, erstelle_client, hole
from .text_safety import tm
from .url_utils import ist_web_url

# Standard-Namespace fuer Sitemaps
SITEMAP_NS = "http://www.sitemaps.org/schemas/sitemap/0.9"

# Obergrenzen je Website. Ein Index darf auf sich selbst oder im Kreis verweisen.
MAX_SITEMAPS = 2_000
MAX_SITEMAP_URLS = 1_000_000

# Typische Sitemap-Pfade fuer Auto-Discovery (in Prioritaetsreihenfolge)
_COMMON_SITEMAP_PATHS = [
    "/sitemap.xml",
    "/sitemap_index.xml",
    "/sitemap/sitemap.xml",
    "/sitemapindex.xml",
    "/sitemap/index.xml",
]


async def discover_sitemap(
    base_url: str,
    robots_sitemaps: list[str] | None = None,
    cookies: list[dict[str, str]] | None = None,
    log: Callable[[str], None] | None = None,
    proxy: str = "",
    verify_tls: bool = True,
) -> str | None:
    """Findet die Sitemap-URL fuer eine Domain automatisch.

    Strategie:
    1. robots.txt Sitemap-Eintraege pruefen (bereits geladen vom Crawler)
    2. Typische Pfade durchprobieren (/sitemap.xml, ...)
    3. Erste gueltige URL zurueckgeben oder None

    Args:
        base_url: Basis-URL der Website.
        robots_sitemaps: Sitemap-URLs aus robots.txt (bereits geladen).
        cookies: Optionale Cookies.
        log: Optionale Log-Funktion.
        proxy: Optionale Proxy-URL.
        verify_tls: Zertifikate pruefen.

    Returns:
        Die gefundene Sitemap-URL oder None.
    """
    if log is None:

        def log(msg):
            return None

    parsed = urlparse(base_url)
    origin = urlunparse((parsed.scheme, parsed.netloc, "", "", "", ""))

    async with erstelle_client(base_url, cookies=cookies, timeout=15.0, proxy=proxy, verify_tls=verify_tls) as client:
        # Phase 1: robots.txt Sitemap-Eintraege (bereits vom Crawler geladen)
        if robots_sitemaps:
            for sitemap_url in robots_sitemaps:
                log(tm("sitemap_reader.check_robots", url=sitemap_url))
                if await _is_valid_sitemap(client, sitemap_url):
                    log(tm("sitemap_reader.found", url=sitemap_url))
                    return sitemap_url
                log(tm("sitemap_reader.unreachable", url=sitemap_url))

        # Phase 2: Typische Pfade durchprobieren
        log(tm("sitemap_reader.trying_paths"))
        for path in _COMMON_SITEMAP_PATHS:
            candidate = f"{origin}{path}"
            log(tm("sitemap_reader.testing", url=candidate))
            if await _is_valid_sitemap(client, candidate):
                log(tm("sitemap_reader.found", url=candidate))
                return candidate

    log(tm("sitemap_reader.not_found"))
    return None


async def load_sitemap_urls(
    sitemap_url: str,
    cookies: list[dict[str, str]] | None = None,
    log: Callable[[str], None] | None = None,
    start_url: str = "",
    proxy: str = "",
    verify_tls: bool = True,
) -> set[str]:
    """Laedt eine Sitemap-XML und gibt alle URLs als Set zurueck.

    Unterstuetzt Sitemap-Index (rekursiv) und einfache Sitemaps.

    Args:
        sitemap_url: URL der Sitemap.
        cookies: Optionale Cookies.
        log: Optionale Log-Funktion.
        start_url: Vom Anwender eingegebene Adresse, nur ihr Host bekommt die Cookies.
        proxy: Optionale Proxy-URL.
        verify_tls: Zertifikate pruefen.

    Returns:
        Set aller URLs aus der Sitemap.
    """
    if log is None:

        def log(msg):
            return None

    urls: set[str] = set()

    async with erstelle_client(
        start_url, cookies=cookies if start_url else None, timeout=30.0, proxy=proxy, verify_tls=verify_tls
    ) as client:
        await _load_sitemap_recursive(client, sitemap_url, urls, log, depth=0, geladen=set())

    return urls


async def _load_sitemap_recursive(
    client: httpx.AsyncClient,
    sitemap_url: str,
    urls: set[str],
    log: Callable[[str], None],
    depth: int,
    geladen: set[str],
) -> None:
    """Laedt eine Sitemap rekursiv (fuer Sitemap-Indizes).

    Args:
        client: httpx Client-Instanz.
        sitemap_url: URL der Sitemap.
        urls: Set zum Sammeln der URLs.
        log: Log-Funktion.
        depth: Aktuelle Rekursionstiefe (max 3).
        geladen: Bereits abgerufene Sitemaps dieses Laufs.
    """
    if sitemap_url in geladen:
        return
    if depth > 3:
        log(tm("sitemap_reader.max_depth", url=sitemap_url))
        return
    if len(geladen) >= MAX_SITEMAPS or len(urls) >= MAX_SITEMAP_URLS:
        return
    geladen.add(sitemap_url)

    try:
        antwort = await hole(client, sitemap_url, MAX_SITEMAP_BYTES)
        response = antwort.response
        if response.status_code != 200:
            log(tm("sitemap_reader.http_error", code=response.status_code, url=sitemap_url))
            return

        if not antwort.vollstaendig:
            raise AntwortZuGrossError(MAX_SITEMAP_BYTES)
        xml_content = antwort.text
    except Exception as e:
        log(tm("sitemap_reader.fetch_error", error=friendly_error_message(e)))
        return

    try:
        root = ET.fromstring(xml_content)
    except ET.ParseError as e:
        log(tm("sitemap_reader.xml_error", error=e))
        return

    # Sitemap-Index: enthaelt <sitemap><loc>...</loc></sitemap>
    sub_sitemaps = root.findall(f"{{{SITEMAP_NS}}}sitemap/{{{SITEMAP_NS}}}loc")
    if not sub_sitemaps:
        # Fallback ohne Namespace
        sub_sitemaps = root.findall("sitemap/loc")

    if sub_sitemaps:
        log(tm("sitemap_reader.index_count", count=len(sub_sitemaps)))
        for entry in sub_sitemaps:
            sub_url = (entry.text or "").strip()
            if ist_web_url(sub_url):
                await _load_sitemap_recursive(client, sub_url, urls, log, depth + 1, geladen)
        if depth == 0 and (len(geladen) >= MAX_SITEMAPS or len(urls) >= MAX_SITEMAP_URLS):
            log(tm("sitemap_reader.limit", sitemaps=len(geladen), urls=len(urls)))
        return

    # Normale Sitemap: enthaelt <url><loc>...</loc></url>
    url_entries = root.findall(f"{{{SITEMAP_NS}}}url/{{{SITEMAP_NS}}}loc")
    if not url_entries:
        # Fallback ohne Namespace
        url_entries = root.findall("url/loc")

    for entry in url_entries:
        url = (entry.text or "").strip()
        if ist_web_url(url) and len(urls) < MAX_SITEMAP_URLS:
            urls.add(url)

    log(tm("sitemap_reader.loaded", count=len(url_entries), url=sitemap_url))


def load_sitemap_from_file(
    file_path: str,
    log: Callable[[str], None] | None = None,
) -> tuple[str, set[str]]:
    """Laedt eine lokale Sitemap-XML-Datei und gibt Basis-URL + URLs zurueck.

    Liest die XML-Datei, extrahiert alle <loc>-Eintraege und ermittelt die
    gemeinsame Basis-URL aus den gefundenen URLs.

    Args:
        file_path: Pfad zur lokalen XML-Datei.
        log: Optionale Log-Funktion.

    Returns:
        Tuple aus (basis_url, set_der_urls). Bei Fehler ("", leeres Set).
    """
    if log is None:

        def log(msg):
            return None

    if not os.path.isfile(file_path):
        log(tm("sitemap_reader.file_not_found", path=file_path))
        return "", set()

    try:
        with open(file_path, encoding="utf-8") as f:
            xml_content = f.read()
    except Exception as e:
        log(tm("sitemap_reader.file_read_error", error=e))
        return "", set()

    try:
        root = ET.fromstring(xml_content)
    except ET.ParseError as e:
        log(tm("sitemap_reader.file_xml_error", error=e))
        return "", set()

    # URLs extrahieren (mit und ohne Namespace)
    url_entries = root.findall(f"{{{SITEMAP_NS}}}url/{{{SITEMAP_NS}}}loc")
    if not url_entries:
        url_entries = root.findall("url/loc")

    urls: set[str] = set()
    for entry in url_entries:
        url = (entry.text or "").strip()
        if ist_web_url(url):
            urls.add(url)

    if not urls:
        log(tm("sitemap_reader.file_no_urls"))
        return "", set()

    # Basis-URL aus den URLs ermitteln (Schema + Domain der ersten URL)
    first_url = next(iter(urls))
    parsed = urlparse(first_url)
    base_url = urlunparse((parsed.scheme, parsed.netloc, "/", "", "", ""))

    log(tm("sitemap_reader.file_loaded", count=len(urls)))
    log(tm("sitemap_reader.file_base_url", url=base_url))

    return base_url, urls


async def _is_valid_sitemap(client: httpx.AsyncClient, url: str) -> bool:
    """Prueft ob eine URL eine gueltige Sitemap zurueckliefert.

    Args:
        client: httpx Client-Instanz.
        url: Die zu pruefende URL.

    Returns:
        True wenn die URL HTTP 200 liefert und XML-Inhalt enthaelt.
    """
    try:
        response = await client.head(url)
        if response.status_code == 200:
            content_type = response.headers.get("content-type", "")
            if "xml" in content_type or "text" in content_type:
                return True
            # Manche Server liefern keinen korrekten Content-Type bei HEAD
            antwort = await hole(client, url, 512)
            if antwort.response.status_code == 200:
                text = antwort.text
                return "<?xml" in text or "<urlset" in text or "<sitemapindex" in text
    except Exception:
        pass
    return False
