"""Fremder Inhalt darf weder Cookies abgreifen noch die Oberflaeche steuern."""

from __future__ import annotations

import json
import os
import stat
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from xml.dom import minidom

import pytest
from rich.text import Text

from sitemap_tracker.app import SitemapTrackerApp
from sitemap_tracker.i18n import load_locale
from sitemap_tracker.models import http_client, sitemap_reader
from sitemap_tracker.models.crawl_result import CrawlResult, PageStatus
from sitemap_tracker.models.history import History, HistoryEntry
from sitemap_tracker.models.robots import RobotsChecker
from sitemap_tracker.models.sitemap_reader import discover_sitemap, load_sitemap_urls
from sitemap_tracker.models.sitemap_writer import SitemapWriter
from sitemap_tracker.models.text_safety import tm
from sitemap_tracker.models.url_utils import ist_web_url, ohne_umgebungspraefix, same_host
from sitemap_tracker.screens.source_view import SourceViewScreen
from sitemap_tracker.services import crawler as crawler_module
from sitemap_tracker.services.browser_start import browser_optionen
from sitemap_tracker.services.crawler import Crawler
from sitemap_tracker.services.file_checker import FileChecker
from sitemap_tracker.services.proxy_detect import probe_proxy
from sitemap_tracker.services.reporter import Reporter
from sitemap_tracker.services.source_fetcher import fetch_and_locate
from sitemap_tracker.widgets.stats_panel import StatsPanel
from sitemap_tracker.widgets.url_table import UrlTable, _format_last_modified

COOKIES = [{"name": "sitzung", "value": "geheim"}]
ANGRIFF = "[@click=app.quit]klick[/]"


@pytest.fixture(autouse=True)
def _sprache() -> None:
    load_locale("de")


class Server:
    """Ein lokaler Webserver, der Anfragen samt Cookie protokolliert."""

    def __init__(self, name: str) -> None:
        self.seiten: dict[str, tuple[int, dict[str, str], bytes]] = {}
        self.anfragen: list[tuple[str, str]] = []
        aussen = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                aussen.anfragen.append((self.path, self.headers.get("Cookie", "")))
                status, kopf, inhalt = aussen.seiten.get(self.path, (404, {}, b""))
                self.send_response(status)
                for schluessel, wert in {"Content-Length": str(len(inhalt)), **kopf}.items():
                    self.send_header(schluessel, wert)
                self.end_headers()
                if self.command == "GET":
                    self.wfile.write(inhalt)

            def do_HEAD(self) -> None:
                self.do_GET()

            def log_message(self, *args: object) -> None: ...

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://{name}:{self.http.server_port}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def html(self, pfad: str, inhalt: str) -> None:
        self.seiten[pfad] = (200, {"Content-Type": "text/html"}, inhalt.encode())

    def xml(self, pfad: str, inhalt: str) -> None:
        self.seiten[pfad] = (200, {"Content-Type": "application/xml"}, inhalt.encode())

    def leite_um(self, pfad: str, ziel: str) -> None:
        self.seiten[pfad] = (302, {"Location": ziel}, b"")

    def cookies(self) -> set[str]:
        return {cookie for _, cookie in self.anfragen}


@pytest.fixture
def eigen() -> Iterator[Server]:
    server = Server("127.0.0.1")
    yield server
    server.http.shutdown()


@pytest.fixture
def fremd() -> Iterator[Server]:
    server = Server("localhost")
    yield server
    server.http.shutdown()


class TestCookies:
    async def test_crawl_haelt_cookies_beim_start_host(self, eigen: Server, fremd: Server) -> None:
        eigen.leite_um("/", f"{fremd.url}/")
        fremd.html("/", "<p>x</p>")
        await Crawler(eigen.url, cookies=COOKIES, respect_robots=False, max_retries=0).crawl()
        assert eigen.cookies() == {"sitzung=geheim"}
        assert fremd.cookies() == {""}

    async def test_robots_gateway_und_quelltext(self, eigen: Server, fremd: Server) -> None:
        for pfad in ("/robots.txt", "/", "/seite"):
            eigen.leite_um(pfad, f"{fremd.url}{pfad}")
            fremd.html(pfad, "x")
        await RobotsChecker().load(eigen.url, cookies=COOKIES)
        await probe_proxy(f"{eigen.url}/", cookies=COOKIES)
        await fetch_and_locate(f"{eigen.url}/seite", "x", cookies=COOKIES)
        assert len(fremd.anfragen) == 3
        assert fremd.cookies() == {""}
        assert eigen.cookies() == {"sitzung=geheim"}

    async def test_sitemap_aus_robots_auf_fremdem_host(self, eigen: Server, fremd: Server) -> None:
        fremd.xml("/s.xml", f"<urlset><url><loc>{eigen.url}/a</loc></url></urlset>")
        ziel = await discover_sitemap(eigen.url, robots_sitemaps=[f"{fremd.url}/s.xml"], cookies=COOKIES)
        assert ziel == f"{fremd.url}/s.xml"
        assert await load_sitemap_urls(ziel, cookies=COOKIES, start_url=eigen.url) == {f"{eigen.url}/a"}
        assert fremd.cookies() == {""}

    async def test_dateipruefung(self, eigen: Server, fremd: Server) -> None:
        eigen.html("/a.pdf", "x")
        fremd.html("/b.pdf", "x")
        pruefer = FileChecker(cookies=COOKIES, start_url=eigen.url, rate_per_minute=0)
        ergebnis = await pruefer.check({f"{eigen.url}/a.pdf": "", f"{fremd.url}/b.pdf": ""})
        assert ergebnis.ok_count == 2
        assert eigen.cookies() == {"sitzung=geheim"}
        assert fremd.cookies() == {""}

    async def test_localhost_als_start_host_bekommt_sie(self, fremd: Server) -> None:
        fremd.html("/", "x")
        await Crawler(fremd.url, cookies=COOKIES, respect_robots=False).crawl()
        assert fremd.cookies() == {"sitzung=geheim"}

    def test_https_cookies_gehen_nicht_ueber_http(self) -> None:
        speicher = http_client.gebundene_cookies(COOKIES, "https://kunde.example/")
        assert [(c.domain, c.secure) for c in speicher.jar] == [("kunde.example", True)]

    def test_history_speichert_keine_cookies(self) -> None:
        History.HISTORY_FILE.write_text(json.dumps([{"url": "https://alt.example/", "cookies": COOKIES}]))
        History.add(HistoryEntry(url="https://kunde.example/"))
        inhalt = History.HISTORY_FILE.read_text(encoding="utf-8")
        assert "alt.example" in inhalt
        assert "geheim" not in inhalt

    @pytest.mark.skipif(os.name != "posix", reason="Dateirechte gibt es nur unter POSIX")
    def test_history_ist_nur_fuer_den_benutzer_lesbar(self) -> None:
        History.HISTORY_FILE.write_text("[]")
        History.HISTORY_FILE.chmod(0o644)
        History.add(HistoryEntry(url="https://kunde.example/"))
        assert stat.S_IMODE(History.HISTORY_FILE.stat().st_mode) == 0o600


class TestZiele:
    @pytest.mark.parametrize(
        "url", ["file:///c:/x", "//server/x", "http://", "http://[", "https://a@b.example/", "https://b.example:x/"]
    )
    def test_keine_webadresse(self, url: str) -> None:
        assert not ist_web_url(url)

    def test_zugangsdaten_taeuschen_keinen_host_vor(self) -> None:
        assert not same_host("kunde.example:x@boese.example", "kunde.example")
        assert ohne_umgebungspraefix("kunde.example:x@boese.example") == "boese.example"
        assert same_host("[::1]:80", "[::1]")

    def test_crawler_bleibt_auf_dem_host(self) -> None:
        crawler = Crawler("https://www.kunde.example/")
        assert not crawler._ist_datei_derselben_site("https://kunde.example:x@boese.example/a.pdf")
        assert crawler._ist_datei_derselben_site("https://kunde.example/a.pdf")
        # Wird erst durch die Normalisierung von der Datei zur Seite.
        assert not crawler._enqueue("https://kunde.example/a%3Bx.pdf", 1, "")
        assert not crawler._enqueue("https://boese.example/a", 1, "")
        assert crawler._enqueue("https://www.kunde.example/a", 1, "")

    @pytest.mark.parametrize("ziel", ["http://127.0.0.1:9/", "http://192.168.0.1/", "http://router/", "http://[::1]/"])
    async def test_oeffentliche_website_erreicht_kein_lokales_ziel(self, ziel: str) -> None:
        async with http_client.erstelle_client("https://kunde.example/") as client:
            with pytest.raises(http_client.ZielNichtErlaubtError):
                await http_client.hole(client, ziel, 100)

    async def test_kaputte_adressen_brechen_den_crawl_nicht_ab(self, eigen: Server) -> None:
        eigen.html("/", '<a href="http://[">a</a><iframe src="http://["></iframe><a href="/b">b</a>')
        eigen.html("/b", "x")
        crawler = Crawler(eigen.url, respect_robots=False)
        assert crawler.add_seed_urls({"http://[", f"{eigen.url}/b"}) == 1
        ergebnisse = await crawler.crawl()
        assert {r.url: r.status for r in ergebnisse} == {
            f"{eigen.url}/": PageStatus.OK,
            f"{eigen.url}/b": PageStatus.OK,
        }


class TestGrenzen:
    @pytest.mark.parametrize(
        ("muster", "pfad", "gesperrt"),
        [
            ("/*CR-Doku.pdf$", "/a/CR-Doku.pdf", True),
            ("/*CR-Doku.pdf$", "/a/CR-Doku.pdf?x", False),
            ("/a$", "/a", True),
            ("/a$", "/ab", False),
            ("/a*b*c", "/a1b2c3", True),
            ("/a*b*c", "/a1c2b", False),
            ("/ab*b$", "/ab", False),
            ("*", "/x", True),
        ],
    )
    def test_robots_muster(self, muster: str, pfad: str, gesperrt: bool) -> None:
        robots = RobotsChecker()
        robots._parse(f"User-agent: *\nDisallow: {muster}\nSitemap: file:///etc/passwd")
        assert robots.is_allowed(f"https://kunde.example{pfad}") is not gesperrt
        assert robots.sitemaps == []

    def test_viele_sterne_frieren_nicht_ein(self) -> None:
        robots = RobotsChecker()
        robots._parse("User-agent: *\nDisallow: /" + "*a" * 12 + "b$")
        start = time.perf_counter()
        assert robots.is_allowed("https://kunde.example/" + "a" * 40)
        assert time.perf_counter() - start < 0.5

    async def test_sitemap_index_im_kreis(self, eigen: Server, monkeypatch: pytest.MonkeyPatch) -> None:
        eintraege = "".join(f"<sitemap><loc>{eigen.url}/{i}.xml</loc></sitemap>" for i in range(9))
        eigen.xml("/i.xml", f"<sitemapindex><sitemap><loc>{eigen.url}/i.xml</loc></sitemap>{eintraege}</sitemapindex>")
        for i in range(9):
            eigen.xml(f"/{i}.xml", f"<urlset><url><loc>{eigen.url}/{i}</loc></url></urlset>")
        assert len(await load_sitemap_urls(f"{eigen.url}/i.xml")) == 9
        assert len(eigen.anfragen) == 10
        monkeypatch.setattr(sitemap_reader, "MAX_SITEMAPS", 4)
        meldungen: list[str] = []
        assert len(await load_sitemap_urls(f"{eigen.url}/i.xml", log=meldungen.append)) == 3
        assert any("4" in m and "3" in m for m in meldungen[-1:])

    async def test_zu_grosse_antwort(self, eigen: Server, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(crawler_module, "MAX_SEITE_BYTES", 1000)
        eigen.html("/", "x" * 200_000)
        ergebnis = (await Crawler(eigen.url, respect_robots=False).crawl())[0]
        assert ergebnis.status is PageStatus.ERROR
        assert len(eigen.anfragen) == 1

    async def test_obergrenze_der_urls_wird_gemeldet(self, eigen: Server, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(crawler_module, "MAX_URLS", 3)
        eigen.html("/", "".join(f'<a href="/{i}">x</a>' for i in range(9)))
        meldungen: list[str] = []
        ergebnisse = await Crawler(eigen.url, respect_robots=False, rate_per_minute=0).crawl(log=meldungen.append)
        assert len(ergebnisse) == 3
        assert "3" in meldungen[-1]

    def test_browser_laeuft_mit_sandbox(self) -> None:
        optionen = browser_optionen(headless=True)
        assert "--no-sandbox" not in optionen["args"]
        assert optionen["chromium_sandbox"] or os.name == "posix"

    def test_lange_zeile_zeigt_die_fundstelle(self) -> None:
        html = f"a\n{'x' * 50_000}TREFFER{'y' * 50_000}\n\x1b[2Jb\r"
        zeilen = SourceViewScreen(html=html, line=2, column=50_001, source_url="", target_url="")._zeilen
        assert len(zeilen) == 3
        assert "TREFFER" in zeilen[1]
        assert len(zeilen[1]) < 2_100
        assert zeilen[2] == "[2Jb"


class TestAnzeige:
    @pytest.mark.parametrize(
        "werte",
        [
            (ANGRIFF, "x"),
            ("http://x.example/" + ANGRIFF, "x"),
            ("http://x.example/\\" + ANGRIFF, "x"),
            ("a [@click=app.quit", "] b"),  # erst beide Werte zusammen ergeben ein Tag
            ("endet mit \\", "x"),
            ("endet mit \\\\\\", "x"),
        ],
    )
    def test_log_wertet_fremdtext_nicht_aus(self, werte: tuple[str, str]) -> None:
        app = SitemapTrackerApp()
        zeile = app.linkify_urls(tm("crawler.error", url=werte[0], message=werte[1]))
        text = Text.from_markup(zeile)
        aktionen = [s.style.meta.get("@click", "") for s in text.spans if not isinstance(s.style, str)]
        assert "app.quit" not in str(aktionen) + str(text.spans)
        assert text.plain.strip().startswith("ERR")

    def test_nur_webadressen_werden_klickbar(self) -> None:
        app = SitemapTrackerApp()
        for ziel in ("file:///c:/windows/system32/calc.exe", "\\\\server\\x", "ms-settings:x"):
            assert "@click" not in app.link_markup("Text", ziel)
        assert not app._link_registry
        assert "open_link" in app.link_markup("Text", "https://kunde.example/")
        assert "open_link" in app.file_link_markup("bericht.json")

    async def test_oberflaeche_zeigt_fremdtext_woertlich(self) -> None:
        boese = CrawlResult(
            url=f"https://kunde.example/a;{ANGRIFF}",
            status=PageStatus.ERROR,
            http_status_code=404,
            last_modified="[/x]\x1b]0;x\x07",
            response_headers={"server": "a\x1b[2Jb"},
            referring_pages=[{"url": "file:///c:/x.exe", "link_text": f"\x1b[31m{ANGRIFF}"}],
        )
        app = SitemapTrackerApp()
        async with app.run_test(size=(160, 50)) as pilot:
            app.query_one(UrlTable).update_result(boese)
            app.query_one(StatsPanel).show_url_detail(boese)
            app.notify(f"{ANGRIFF}\x1b[2J [/kaputt]", timeout=1)
            app._write_log(tm("log.crawl_error", error=ANGRIFF))
            await pilot.pause()
            assert "file:///c:/x.exe" not in app._link_registry.values()
            meldung = list(app._notifications)[-1]
            assert not meldung.markup
            assert "\x1b" not in meldung.message
            zeichen = "".join(s.text for zeile in app.screen._compositor.render_strips() for s in zeile)
            assert "\x1b" not in zeichen
            assert "@click=app.quit" in zeichen
            app.push_screen(
                SourceViewScreen(html=f"<b>\x1b[2J{ANGRIFF}", line=1, source_url=ANGRIFF, target_url="[/x]")
            )
            await pilot.pause()

    def test_last_modified_ohne_datum(self) -> None:
        assert _format_last_modified("[/x]\x1b[2J").plain == "[/x][2J"


class TestExport:
    def test_jira_tabellen(self) -> None:
        fehler = CrawlResult(
            url="https://kunde.example/a|b]",
            http_status_code=404,
            status=PageStatus.ERROR,
            referring_pages=[
                {"url": "https://kunde.example/x) [b](y", "link_text": "a](https://boese.example) |{html}"}
            ],
        )
        wiki = Reporter._jira_table_wiki([fehler]).splitlines()[1]
        assert "[https://kunde.example/a%7Cb%5D]" in wiki
        assert "a\\](https://boese.example) \\|\\{html\\}" in wiki
        markdown = Reporter._jira_table_markdown([fehler]).splitlines()[2]
        assert "a\\](https://boese.example) \\|{html}](https://kunde.example/x%29%20%5Bb%5D%28y)" in markdown

    def test_sitemap_mit_steuerzeichen_im_header(self, tmp_path: Path) -> None:
        seite = CrawlResult(
            url="https://kunde.example/",
            http_status_code=200,
            content_type="text/html",
            status=PageStatus.OK,
            last_modified="Sat\x01",
        )
        ziel = tmp_path / "sitemap.xml"
        SitemapWriter([seite], base_url="https://kunde.example/").write(str(ziel))
        minidom.parse(str(ziel))
