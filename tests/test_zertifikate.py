"""Zertifikate werden geprueft, und ein gescheiterter Browserstart ist verstaendlich."""

from __future__ import annotations

import os
import ssl
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
import trustme
from playwright.async_api import Browser, async_playwright

from sitemap_tracker import __main__ as programm
from sitemap_tracker import app as app_modul
from sitemap_tracker.app import SitemapTrackerApp
from sitemap_tracker.i18n import load_locale, t
from sitemap_tracker.models import settings as settings_modul
from sitemap_tracker.models.crawl_result import CrawlResult, PageStatus
from sitemap_tracker.models.robots import RobotsChecker
from sitemap_tracker.models.settings import Settings
from sitemap_tracker.models.sitemap_reader import discover_sitemap, load_sitemap_urls
from sitemap_tracker.services.browser_start import BrowserStartError, browser_optionen, starte_browser, startfehler
from sitemap_tracker.services.crawler import Crawler
from sitemap_tracker.services.file_checker import FileChecker
from sitemap_tracker.services.preview_service import PreviewService
from sitemap_tracker.services.source_fetcher import fetch_and_locate

SITEMAP = b'<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>%s/a</loc></url></urlset>'


@pytest.fixture(autouse=True)
def _sprache() -> None:
    load_locale("de")


@pytest.fixture
def https_server() -> Iterator[str]:
    """Ein lokaler HTTPS-Server, dessen Aussteller niemand kennt."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            inhalt = b"<html><title>Testseite</title><a href='/ziel'>Ziel</a></html>"
            typ = "text/html"
            if self.path == "/robots.txt":
                inhalt, typ = b"User-agent: *\nDisallow: /geheim", "text/plain"
            elif self.path == "/sitemap.xml":
                inhalt, typ = SITEMAP % f"https://{self.headers['Host']}".encode(), "application/xml"
            self.send_response(200)
            self.send_header("Content-Type", typ)
            self.send_header("Content-Length", str(len(inhalt)))
            self.end_headers()
            self.wfile.write(inhalt)

        do_HEAD = do_GET  # noqa: N815

        def log_message(self, *args: object) -> None:
            pass

    kontext = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    kontext.minimum_version = ssl.TLSVersion.TLSv1_2
    trustme.CA().issue_cert("localhost").configure_cert(kontext)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.socket = kontext.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"https://localhost:{server.server_port}"
    server.shutdown()
    server.server_close()


async def _crawl(url: str, *, render: bool = False, **optionen: bool) -> CrawlResult:
    ergebnisse: list[CrawlResult] = []
    crawler = Crawler(start_url=url, max_depth=0, render=render, respect_robots=False, timeout=15, **optionen)
    await crawler.crawl(on_result=ergebnisse.append, log=lambda _: None)
    return ergebnisse[0]


async def _browser_oder_skip() -> None:
    """Ueberspringt nur lokal: in der CI muss der Browser da sein."""
    async with async_playwright() as p:
        try:
            await (await p.chromium.launch(**browser_optionen(headless=True))).close()
        except Exception as e:
            if "Executable doesn't exist" not in str(e):
                return  # vorhanden, das Startproblem prueft der Test selbst
            assert not os.environ.get("CI"), "In der CI fehlt Chromium"
            pytest.skip("Chromium von Playwright ist nicht installiert")


class TestHttp:
    async def test_crawl_lehnt_unbekannten_aussteller_ab(self, https_server: str) -> None:
        ergebnis = await _crawl(https_server)
        assert ergebnis.status is PageStatus.ERROR
        assert ergebnis.error_message == t("error.certificate")
        # Ein neuer Versuch aendert nichts, sonst dauerte es ueber zwei Sekunden.
        assert ergebnis.load_time_ms < 2000

    async def test_crawl_ohne_pruefung(self, https_server: str) -> None:
        ergebnis = await _crawl(https_server, verify_tls=False)
        assert ergebnis.http_status_code == 200

    async def test_robots(self, https_server: str) -> None:
        geprueft, ungeprueft = RobotsChecker(), RobotsChecker()
        await geprueft.load(https_server)
        await ungeprueft.load(https_server, verify_tls=False)
        assert geprueft.is_allowed(f"{https_server}/geheim")
        assert not ungeprueft.is_allowed(f"{https_server}/geheim")

    async def test_sitemap(self, https_server: str) -> None:
        assert await discover_sitemap(https_server) is None
        gefunden = await discover_sitemap(https_server, verify_tls=False)
        assert gefunden == f"{https_server}/sitemap.xml"
        assert not await load_sitemap_urls(gefunden, start_url=https_server)
        assert await load_sitemap_urls(gefunden, start_url=https_server, verify_tls=False)

    async def test_dateipruefung(self, https_server: str) -> None:
        links = {f"{https_server}/a.pdf": https_server}
        geprueft = await FileChecker(start_url=https_server).check(links)
        ungeprueft = await FileChecker(start_url=https_server, verify_tls=False).check(links)
        assert geprueft.results[0].error_message == t("error.certificate")
        assert not ungeprueft.results[0].error_message

    async def test_quelltext(self, https_server: str) -> None:
        with pytest.raises(httpx.ConnectError):
            await fetch_and_locate(https_server, "/ziel")
        assert (await fetch_and_locate(https_server, "/ziel", verify_tls=False)).line == 1


class TestBrowser:
    async def test_crawl(self, https_server: str) -> None:
        await _browser_oder_skip()
        geprueft = await _crawl(https_server, render=True)
        assert geprueft.error_message == t("error.certificate")
        ungeprueft = await _crawl(https_server, render=True, verify_tls=False)
        assert ungeprueft.http_status_code == 200

    async def test_vorschau(self, https_server: str, tmp_path: Path) -> None:
        await _browser_oder_skip()
        dienst = PreviewService(verify_tls=False, cache_dir=tmp_path)
        try:
            bild = await dienst.capture(https_server)
            assert bild is not None and bild.startswith(b"\x89PNG")
            dienst.verify_tls = True
            assert await dienst.capture(f"{https_server}/andere") is None
            assert dienst.last_error == t("error.certificate")
        finally:
            await dienst.close()

    async def test_mitgeliefertes_chromium(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Ohne installiertes Chrome: Sandbox laeuft, oder die Meldung nennt die Ursache."""
        await _browser_oder_skip()
        async with async_playwright() as p:
            start = p.chromium.launch

            async def ohne_chrome(**optionen: Any) -> Browser:
                if "channel" in optionen:
                    raise RuntimeError("kein Chrome")
                return await start(**optionen)

            monkeypatch.setattr(p.chromium, "launch", ohne_chrome)
            try:
                browser = await starte_browser(p, headless=True)
            except BrowserStartError as e:
                assert sys.platform.startswith("linux")
                assert str(e) == t("error.browser_sandbox")
                print("Ausgang: Sandbox gesperrt, Meldung stimmt")
                return
            seite = await browser.new_page()
            await seite.set_content("<title>laeuft</title>")
            assert await seite.title() == "laeuft"
            await browser.close()
            print("Ausgang: Chromium laeuft mit Sandbox")

    def test_gesperrte_sandbox_wird_erklaert(self) -> None:
        roh = Exception("[pid=1][err] FATAL:zygote_host_impl_linux.cc] No usable sandbox! If you are running ...")
        assert isinstance(startfehler(roh), BrowserStartError)
        assert "AppArmor" in str(startfehler(roh))
        anderer = Exception("Executable doesn't exist")
        assert startfehler(anderer) is anderer

    @pytest.mark.skipif(sys.platform == "win32", reason="Root gibt es nur unter POSIX")
    def test_sandbox_ist_an(self) -> None:
        assert browser_optionen(True)["chromium_sandbox"] is (os.geteuid() != 0)


class TestSchalter:
    @pytest.fixture(autouse=True)
    def _eigene_datei(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        for modul in (settings_modul, app_modul):
            monkeypatch.setattr(modul, "SETTINGS_FILE", tmp_path / "settings.json")
        monkeypatch.setattr(settings_modul, "SETTINGS_DIR", tmp_path)

    def test_alte_datei_ohne_schluessel_prueft(self) -> None:
        settings_modul.SETTINGS_FILE.write_text('{"timeout": 12}', encoding="utf-8")
        assert Settings.load().timeout == 12
        assert Settings.load().verify_tls is True

    async def test_insecure_landet_nicht_in_den_einstellungen(self) -> None:
        app = SitemapTrackerApp(insecure=True)
        assert app.verify_tls is False
        async with app.run_test():
            app._on_settings_closed({"verify_tls": True, "timeout": 7})
        assert app.verify_tls is False
        assert (Settings.load().timeout, Settings.load().verify_tls) == (7, True)

    async def test_einstellung_schaltet_ab(self) -> None:
        app = SitemapTrackerApp()
        assert app.verify_tls is True
        async with app.run_test():
            app._on_settings_closed({"verify_tls": False})
        assert app.verify_tls is False
        assert SitemapTrackerApp().verify_tls is False

    def test_kommandozeile(self, monkeypatch: pytest.MonkeyPatch) -> None:
        erhalten: dict[str, object] = {}

        class Attrappe:
            def __init__(self, **kw: object) -> None:
                erhalten.update(kw)

            def run(self) -> None:
                pass

        monkeypatch.setattr(app_modul, "SitemapTrackerApp", Attrappe)
        monkeypatch.setattr(programm, "_enable_faulthandler", lambda: None)
        monkeypatch.setattr(programm, "_migrate_user_data", lambda: None)
        for argumente, erwartet in ((["x"], False), (["x", "--insecure"], True)):
            monkeypatch.setattr(sys, "argv", argumente)
            programm.main()
            assert erhalten["insecure"] is erwartet
