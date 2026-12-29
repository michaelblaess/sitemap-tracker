"""Hauptanwendung fuer Sitemap Tracker."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import re
import traceback
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widget import Widget
from textual.widgets import Footer, Header
from textual_themes import register_all
from textual_widgets import (
    DISCLAIMER_VERSION,
    ClickableLinksMixin,
    CrashGuard,
    DisclaimerScreen,
    DisclaimerStore,
    HorizontalSplitter,
    LogPanel,
    LogRouter,
    UrlInputScreen,
    VerticalSplitter,
)

from . import __author__, __version__, __year__
from .i18n import current_language, t
from .models.crawl_result import CrawlResult, CrawlStats, PageStatus
from .models.history import History, HistoryEntry
from .models.settings import CRASH_LOG_NAME, SETTINGS_FILE, Settings, parse_cookies
from .models.sitemap_reader import discover_sitemap, load_sitemap_from_file, load_sitemap_urls
from .models.sitemap_writer import SitemapWriter
from .models.text_safety import Markup, als_markup, ohne_steuerzeichen, tm
from .models.url_utils import ist_web_url
from .services.crawler import Crawler
from .services.preview_service import PreviewService
from .services.proxy_detect import probe_proxy
from .services.reporter import Reporter
from .services.site_score import SiteScore, compute_site_score
from .widgets.crawl_header import CrawlHeader
from .widgets.preview_panel import PreviewPanel
from .widgets.stats_panel import StatsPanel
from .widgets.url_table import UrlTable

if TYPE_CHECKING:
    # Nur fuer die Annotation - der Screen wird erst in action_check_files
    # importiert, damit der Start nicht unnoetig Module zieht.
    from .screens.file_check import FileCheckScreen

# Rohe URL in einer Log-Zeile. Endet vor "[" und Backslash, sonst geriete die
# Maskierung des folgenden Texts in den Link und das Tag dahinter wuerde aktiv.
_URL_IM_LOG = re.compile(r"(?<![=\]\"])(https?://[^\s\[\]<>\"'\\]+)")

# Log-Hoehe: min/max/default (Zeilen)
LOG_HEIGHT_DEFAULT = 15
LOG_HEIGHT_MIN = 5
LOG_HEIGHT_MAX = 35
LOG_HEIGHT_STEP = 3


class SitemapTrackerApp(CrashGuard, ClickableLinksMixin, LogRouter, App):
    """TUI-Anwendung zum Crawlen von Websites und Erzeugen von Sitemaps."""

    CSS_PATH = "app.tcss"
    TITLE = f"Sitemap Tracker v{__version__}"

    BINDINGS = [
        Binding("q", "quit", "placeholder"),
        Binding("c", "start_crawl", "placeholder"),
        Binding("x", "action_x", "placeholder"),
        Binding("m", "save_sitemap", "placeholder"),
        Binding("p,P", "check_files", "placeholder", key_display="p"),
        Binding("s", "show_settings", "placeholder"),
        Binding("h", "show_history", "placeholder"),
        Binding("e", "toggle_errors", "placeholder"),
        Binding("j", "jira_report", "placeholder"),
        Binding("g", "save_forms", "placeholder"),
        Binding("f", "sitemap_diff", "placeholder"),
        Binding("d", "copy_detail", "placeholder"),
        Binding("l", "toggle_log", "placeholder"),
        Binding("z", "show_summary", "placeholder"),
        Binding("v", "view_source", "placeholder"),
        Binding("question_mark", "show_http_codes", "placeholder", key_display="?"),
        Binding("plus", "log_bigger", "+", key_display="+", show=False),
        Binding("minus", "log_smaller", "-", key_display="-", show=False),
        Binding("i", "show_about", "placeholder"),
    ]

    def __init__(
        self,
        start_url: str = "",
        sitemap_file: str = "",
        output_path: str = "",
        max_depth: int | None = None,
        concurrency: int | None = None,
        rate_per_minute: int | None = None,
        timeout: int | None = None,
        render: bool = False,
        headless: bool = True,
        respect_robots: bool = True,
        user_agent: str = "",
        cookies: list[dict[str, str]] | None = None,
        insecure: bool = False,
    ) -> None:
        super().__init__()

        # Sprache fuer den CrashGuard-Fehlerdialog (faengt unbehandelte
        # Exceptions ab statt die App komplett abstuerzen zu lassen).
        self.crash_guard_lang = current_language()

        # Alle Retro-Themes aus textual-themes registrieren (31 Themes,
        # via Ctrl+P → "theme" auswaehlbar).
        register_all(self)

        # Persistierte Einstellungen laden
        self._settings = Settings.load()
        # Zustimmung zum Haftungshinweis liegt neben den Einstellungen.
        self._disclaimer = DisclaimerStore(SETTINGS_FILE.parent / "disclaimer.json")

        self.start_url = start_url
        self.sitemap_file = sitemap_file
        self.output_path = output_path
        # Crawl-Parameter: CLI ueberschreibt, sonst aus den Settings
        self.max_depth = max_depth if max_depth is not None else self._settings.max_depth
        self.concurrency = concurrency if concurrency is not None else self._settings.concurrency
        self.timeout = timeout if timeout is not None else self._settings.timeout
        # Wiederholungen bei Verbindungsproblemen (nur aus den Settings).
        self.max_retries = self._settings.max_retries
        # Drosselung: CLI gewinnt, sonst die Einstellung; abgeschaltet entspricht
        # 0 Requests/Minute, also kein Limit.
        self.rate_per_minute = (
            rate_per_minute
            if rate_per_minute is not None
            else (self._settings.rate_per_minute if self._settings.rate_limit_enabled else 0)
        )
        # CLI --no-headless erzwingt headless=False; sonst aus den Settings.
        self.headless = headless if not headless else (not self._settings.no_headless)
        # CLI --user-agent gewinnt, sonst Settings (leer = Crawler-Default).
        self.user_agent = user_agent or self._settings.user_agent
        # CLI --cookie gewinnt, sonst aus dem Settings-String geparst.
        self.cookies = cookies if cookies else parse_cookies(self._settings.cookies)

        # render/respect_robots: CLI ueberschreibt Settings
        # CLI --render setzt render=True, sonst aus Settings laden
        self.render_js = render if render else self._settings.render
        # CLI --ignore-robots setzt respect_robots=False, sonst aus Settings laden
        self.respect_robots = respect_robots if not respect_robots else self._settings.respect_robots

        # Theme aus Settings uebernehmen. Ein gespeichertes Theme kann
        # verschwunden sein: die Bibliothek wurde herabgestuft, das Theme
        # umbenannt, oder es kam aus einer noch nicht veroeffentlichten
        # Fassung. Ohne diese Pruefung wirft Textual InvalidThemeError und
        # die Anwendung startet gar nicht mehr.
        self._discarded_theme = ""
        if self._settings.theme in self.available_themes:
            self.theme = self._settings.theme
        elif self._settings.theme:
            self._discarded_theme = self._settings.theme

        self._crawler: Crawler | None = None
        self._crawl_running: bool = False
        self._results: list[CrawlResult] = []
        # Site-Score des zuletzt abgeschlossenen Crawls (fuer die
        # Zusammenfassung). None solange kein Crawl abgeschlossen wurde.
        self._last_score: SiteScore | None = None
        # Verlinkte, nicht gecrawlte Dateien des letzten Laufs (URL -> Fundort).
        # Lebt nur in dieser Sitzung - nach einem Neustart oder History-Restore
        # muss erneut gecrawlt werden.
        self._document_links: dict[str, str] = {}
        self._official_sitemap_urls: set[str] = set()
        # Startklar nach History-Auswahl -> Footer-Taste "c" blinkt, bis der
        # Crawl startet. Wird in _on_history_selected gesetzt.
        self._crawl_ready: bool = False
        self._attention_on: bool = False
        # Startverzeichnis fuer den "Speichern unter"-Dialog der Sitemap.
        # Desktop bevorzugen, aber auf Home zurueckfallen, wenn es fehlt (z.B.
        # Linux/macOS ohne ~/Desktop) - sonst crasht der FileSave-Dialog.
        _desktop = Path.home() / "Desktop"
        self._last_export_dir: str = str(_desktop if _desktop.is_dir() else Path.home())
        self._log_height: int = LOG_HEIGHT_DEFAULT
        self._stats_timer = None
        self.show_preview: bool = self._settings.show_preview
        # Optionaler Corporate-Proxy (Zscaler) fuer httpx + Playwright.
        self.proxy_url: str = self._settings.proxy_url
        # CLI --insecure gilt nur fuer diesen Lauf und landet nie in den Settings.
        self._insecure = insecure
        self.verify_tls: bool = self._settings.verify_tls and not insecure
        self._preview_service: PreviewService | None = None
        # Source-View-Registry: ID -> (source_url, target_url, link_text) —
        # siehe source_link_markup / action_show_source. Der Link-Text wird
        # als letzter Fallback an _locate gereicht, damit auch HTML-Links
        # ohne direkte URL-Auspraegung gefunden werden.
        self._source_registry: dict[int, tuple[str, str, str]] = {}
        self._source_counter: int = 0

        # Uebersetzte Binding-Labels setzen
        self._init_bindings()

    def _init_bindings(self) -> None:
        """Setzt die uebersetzten Labels fuer alle Bindings."""
        binding_labels = {
            "quit": t("binding.quit"),
            "start_crawl": t("binding.crawl"),
            "action_x": t("binding.cancel"),
            "save_sitemap": t("binding.save_sitemap"),
            "check_files": t("binding.check_files"),
            "show_settings": t("binding.settings"),
            "show_history": t("binding.history"),
            "toggle_errors": t("binding.errors_only"),
            "jira_report": t("binding.jira"),
            "save_forms": t("binding.forms"),
            "sitemap_diff": t("binding.sitemap_diff"),
            "copy_detail": t("binding.copy_detail"),
            "toggle_log": t("binding.log"),
            "show_summary": t("binding.summary"),
            "view_source": t("binding.view_source"),
            "show_http_codes": t("binding.http_codes"),
            "show_about": t("binding.info"),
        }
        # Tooltips fuer fortgeschrittene Befehle - werden im Footer beim
        # Maus-Hover ueber der Taste angezeigt.
        # Tooltips fuer ALLE Footer-Bindings — werden beim Maus-Hover gezeigt.
        binding_tooltips = {
            "quit": t("tooltip.quit"),
            "start_crawl": t("tooltip.crawl"),
            "action_x": t("tooltip.cancel"),
            "save_sitemap": t("tooltip.save_sitemap"),
            "check_files": t("tooltip.check_files"),
            "show_settings": t("tooltip.settings"),
            "show_history": t("tooltip.history"),
            "toggle_errors": t("tooltip.errors_only"),
            "copy_detail": t("tooltip.copy_detail"),
            "toggle_log": t("tooltip.log"),
            "show_summary": t("tooltip.summary"),
            "view_source": t("tooltip.view_source"),
            "show_http_codes": t("tooltip.http_codes"),
            "show_about": t("tooltip.info"),
            "jira_report": t("tooltip.jira"),
            "save_forms": t("tooltip.forms"),
            "sitemap_diff": t("tooltip.sitemap_diff"),
        }
        for key, bindings_list in self._bindings.key_to_bindings.items():
            for i, binding in enumerate(bindings_list):
                if binding.action in binding_labels:
                    self._bindings.key_to_bindings[key][i] = dataclasses.replace(
                        binding,
                        description=binding_labels[binding.action],
                        tooltip=binding_tooltips.get(binding.action, ""),
                    )

    def compose(self) -> ComposeResult:
        """Erstellt das UI-Layout."""
        yield Header()
        yield CrawlHeader(
            id="summary",
            render=self.render_js,
            respect_robots=self.respect_robots,
            concurrency=self.concurrency,
            timeout=self.timeout,
            max_depth=self.max_depth,
        )

        with Horizontal(id="main-container"):
            with Vertical(id="left-panel"):
                yield UrlTable(id="url-table")
                yield HorizontalSplitter(target_id="url-table", min_size=5, id="log-splitter")
                yield LogPanel(
                    lang=current_language(),
                    export_name="sitemap-tracker",
                    id="crawl-log",
                )

            yield VerticalSplitter(target_id="left-panel", min_size=40, id="main-splitter")
            with Vertical(id="right-panel"):
                yield PreviewPanel(id="preview-panel")
                yield StatsPanel(id="stats-panel")

        yield Footer()

    def _handle_exception(self, error: Exception) -> None:
        """Schreibt den Traceback auf Platte, bevor der Fehlerdialog laeuft.

        Der CrashGuard zeigt den Traceback nur im Dialog an. Faellt dieser beim
        Neuaufbau selbst mit (struktureller Defekt), geht der Bericht verloren und
        der naechste Absturz ist wieder undiagnostizierbar - unter Windows bleibt
        dann nur Maus-Steuerzeichen-Muell im Terminal zurueck. Die Datei ueberlebt
        auch den harten Absturzpfad von Textual.
        """
        with contextlib.suppress(Exception):
            self._persist_crash(error)
        super()._handle_exception(error)

    def _persist_crash(self, error: BaseException) -> None:
        """Haengt den Traceback mit Zeitstempel an die Absturz-Datei an."""
        report = "".join(traceback.format_exception(type(error), error, error.__traceback__))
        path = SETTINGS_FILE.parent / CRASH_LOG_NAME
        path.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        header = f"\n===== {stamp} - sitemap-tracker v{__version__} =====\n"
        with path.open("a", encoding="utf-8") as handle:
            handle.write(header + report)

    def _ask_disclaimer(self) -> None:
        """Holt den Haftungshinweis ein, solange er nicht (in dieser Fassung) bestaetigt ist."""
        if self._disclaimer.accepted_version == DISCLAIMER_VERSION:
            return
        self.push_screen(
            DisclaimerScreen(
                app_name=f"sitemap-tracker {__version__}",
                lang=current_language(),
                author=__author__,
                footer=f"© {__year__} {__author__} · github.com/michaelblaess/sitemap-tracker",
            ),
            callback=self._on_disclaimer,
        )

    def _on_disclaimer(self, accepted: bool | None) -> None:
        """Ohne Zustimmung wird das Programm beendet - der Hinweis ist nicht optional."""
        if not accepted:
            self.exit()
            return
        self._disclaimer.record()

    def on_mount(self) -> None:
        """Initialisierung nach dem Starten."""
        # Vorschau-Panel nur einblenden, wenn die Vorschau aktiviert ist.
        if not self.show_preview:
            self.query_one("#preview-panel", PreviewPanel).display = False

        mode = t("mode.playwright") if self.render_js else t("mode.httpx")
        robots_info = t("log.robots_on") if self.respect_robots else t("log.robots_off")
        self._write_log(tm("log.version", version=__version__))
        self._log_theme()
        self._write_log(
            tm(
                "log.config",
                mode=mode,
                concurrency=self.concurrency,
                timeout=self.timeout,
                max_depth=self.max_depth,
                robots=robots_info,
            )
        )
        # Last-Hinweis frueh ins Protokoll: ohne Limit haengt die Rate allein
        # davon ab, wie schnell das Ziel antwortet.
        if self.rate_per_minute > 0:
            self._write_log(tm("log.rate_on", count=self.rate_per_minute))
        else:
            self._write_log(tm("log.rate_off", count=self.concurrency))

        if self.sitemap_file:
            import os

            filename = os.path.basename(self.sitemap_file)
            self.sub_title = filename
        elif self.start_url:
            self.sub_title = self.start_url

        self._ask_disclaimer()

        # Focus auf Tabelle
        try:
            from textual.widgets import DataTable

            table = self.query_one("#url-data", DataTable)
            table.focus()
        except Exception:
            pass

        # Blinkender Footer-Hinweis lenkt den Blick auf die naechste sinnvolle
        # Aktion: ist nach einer History-Auswahl eine URL startklar, blinkt "c".
        # Manuelles Toggle per Timer statt ANSI-blink (Windows-Terminal-robust).
        self.set_interval(0.6, self._tick_attention)

    def _tick_attention(self) -> None:
        """Schaltet die Highlight-Klasse auf der Crawl-Taste an/aus (Blink)."""
        target = "start_crawl" if self._crawl_ready and not self._crawl_running else ""
        self._attention_on = not self._attention_on if target else False
        key = self._footer_key("start_crawl")
        if key is not None:
            key.set_class(target == "start_crawl" and self._attention_on, "-attention")

    def _footer_key(self, action: str) -> Widget | None:
        """Findet die Footer-Taste zu einer Aktion (oder None).

        Args:
            action:
                Name der Action (z.B. "start_crawl").

        Returns:
            Das FooterKey-Widget oder None, falls der Footer gerade fehlt.
        """
        with contextlib.suppress(Exception):
            for footer_key in self.query("FooterKey"):
                if getattr(footer_key, "action", "") == action:
                    return footer_key
        return None

    def _update_x_binding_label(self, label: str) -> None:
        """Aktualisiert das Binding-Label fuer die x-Taste.

        Args:
            label: Neues Label (z.B. "Abbrechen" oder "Fehlerbericht").
        """
        bindings_list = self._bindings.key_to_bindings.get("x", [])
        for i, binding in enumerate(bindings_list):
            if binding.action == "action_x":
                self._bindings.key_to_bindings["x"][i] = dataclasses.replace(binding, description=label)
                break
        self.refresh_bindings()

    def action_start_crawl(self) -> None:
        """Bindet die c-Taste: fragt die URL ab und startet dann den Crawl.

        Im Sitemap-Datei-Modus wird ohne Abfrage direkt gecrawlt. Sonst
        oeffnet sich der URL-Dialog - mit der zuletzt verwendeten URL
        vorbelegt, sodass der User sie uebernehmen ODER aendern kann.
        """
        if self._crawl_running:
            self.notify(t("notify.crawl_running"), severity="warning")
            return
        if self.sitemap_file:
            self._run_crawl()
            return
        self.push_screen(
            UrlInputScreen(initial=self.start_url, lang=current_language()),
            callback=self._on_url_entered,
        )

    def _on_url_entered(self, url: str | None) -> None:
        """Callback des URL-Dialogs: uebernimmt die URL und startet den Crawl.

        Args:
            url: Die im Dialog eingegebene URL oder None bei Abbruch.
        """
        if url is None:
            return
        self.start_url = url
        self.sub_title = url
        self._run_crawl()

    @work(exclusive=True, group="crawl")
    async def _run_crawl(self) -> None:
        """Fuehrt den Crawl-Vorgang aus."""
        if self._crawl_running:
            self.notify(t("notify.crawl_running"), severity="warning")
            return

        # Lokale Sitemap-Datei: URLs laden und start_url daraus ermitteln
        if self.sitemap_file and not self.start_url:
            self._write_log(tm("log.load_sitemap_file", path=self.sitemap_file))
            base_url, file_urls = load_sitemap_from_file(
                self.sitemap_file,
                log=lambda msg: self._write_log(msg),
            )
            if not file_urls:
                self.notify(t("notify.no_urls_in_file"), severity="error")
                return
            self.start_url = base_url
            self._file_seed_urls = file_urls

        if not self.start_url:
            return

        self._crawl_running = True
        self._crawl_ready = False
        self._results.clear()
        # Score des vorigen Crawls verwerfen - die "z"-Taste bleibt aus, bis der
        # neue Crawl abgeschlossen ist.
        self._last_score = None
        self._update_x_binding_label(t("binding.cancel"))

        # URL-Tabelle leeren
        url_table = self.query_one("#url-table", UrlTable)
        url_table.clear_results()

        # Detail-Panel rechts (StatsPanel + ggf. Preview) zuruecksetzen —
        # sonst zeigen sie noch die markierte URL vom vorigen Crawl.
        with contextlib.suppress(Exception):
            self.query_one("#stats-panel", StatsPanel).clear_detail()
        with contextlib.suppress(Exception):
            self.query_one("#preview-panel", PreviewPanel).clear()

        # Log-Panel (samt Splitter) einblenden und leeren
        log_panel = self.query_one("#crawl-log", LogPanel)
        log_panel.show()
        log_panel.clear_log()
        self.query_one("#log-splitter", HorizontalSplitter).remove_class("hidden")

        mode = t("mode.playwright") if self.render_js else t("mode.httpx_short")
        self._write_log(tm("log.start_crawl", url=self.start_url))
        self._write_log(tm("log.crawl_config", mode=mode, max_depth=self.max_depth, concurrency=self.concurrency))
        if not self.verify_tls:
            self._write_log(t("log.tls_off"))

        # Vorab-Pruefung: faengt ein Proxy/Auth-Gateway/SSO die Anfragen ab?
        # Landet die Start-URL nach Redirects auf einer FREMDEN Registrable-
        # Domain, ist ein Crawl sinnlos (keine Inhaltsseiten erreichbar). Dann
        # warnen und abbrechen, bevor die History gefuellt und gecrawlt wird.
        proxy = await probe_proxy(
            self.start_url,
            cookies=self.cookies,
            user_agent=self.user_agent,
            timeout=self.timeout,
            proxy=self.proxy_url,
            verify_tls=self.verify_tls,
        )
        if proxy is not None:
            self._write_log(tm("log.proxy_detected", host=proxy.host))
            self.sub_title = t("subtitle.proxy_detected")
            self._crawl_running = False
            from .screens.proxy_warning import ProxyWarningScreen

            self.push_screen(ProxyWarningScreen(proxy))
            return

        # History-Eintrag speichern
        History.add(
            HistoryEntry(
                url=self.start_url,
                max_depth=self.max_depth,
                concurrency=self.concurrency,
                timeout=self.timeout,
                render=self.render_js,
                respect_robots=self.respect_robots,
                user_agent=self.user_agent,
            )
        )

        crawler = Crawler(
            start_url=self.start_url,
            max_depth=self.max_depth,
            concurrency=self.concurrency,
            timeout=self.timeout,
            render=self.render_js,
            headless=self.headless,
            respect_robots=self.respect_robots,
            cookies=self.cookies,
            user_agent=self.user_agent,
            max_retries=self.max_retries,
            proxy=self.proxy_url,
            verify_tls=self.verify_tls,
            rate_per_minute=self.rate_per_minute,
        )
        self._crawler = crawler

        url_table = self.query_one("#url-table", UrlTable)
        header = self.query_one("#summary", CrawlHeader)
        header.set_url(self.link_markup(self.start_url, self.start_url))

        def on_result(result: CrawlResult) -> None:
            """Callback fuer jedes Crawl-Ergebnis."""
            url_table.update_result(result)
            # Lokale Referenz: im Closure ist crawler garantiert nicht None.
            header.update_stats(crawler.stats)

        def on_log(msg: str) -> None:
            """Callback fuer Log-Nachrichten."""
            self._write_log(msg)

        # Offizielle Sitemap autodiscovern (vor dem Crawl)
        self._official_sitemap_urls.clear()
        self._write_log(tm("log.searching_sitemap"))
        try:
            from .models.robots import RobotsChecker

            robots = RobotsChecker()
            await robots.load(self.start_url, cookies=self.cookies, proxy=self.proxy_url, verify_tls=self.verify_tls)
            robots_sitemaps = robots.sitemaps if robots.is_loaded else []

            sitemap_url = await discover_sitemap(
                self.start_url,
                robots_sitemaps=robots_sitemaps,
                cookies=self.cookies,
                log=on_log,
                proxy=self.proxy_url,
                verify_tls=self.verify_tls,
            )
            if sitemap_url:
                self._official_sitemap_urls = await load_sitemap_urls(
                    sitemap_url,
                    cookies=self.cookies,
                    log=on_log,
                    start_url=self.start_url,
                    proxy=self.proxy_url,
                    verify_tls=self.verify_tls,
                )
                self._write_log(tm("log.official_sitemap_loaded", count=len(self._official_sitemap_urls)))
        except Exception as e:
            self._write_log(tm("log.sitemap_autodiscovery_failed", error=e))

        url_table.set_sitemap_urls(self._official_sitemap_urls)

        # Sitemap-URLs als Seed-URLs in den Crawler einspeisen,
        # damit auch nicht-verlinkte Seiten gecrawlt werden
        if self._official_sitemap_urls:
            added = self._crawler.add_seed_urls(self._official_sitemap_urls)
            if added:
                self._write_log(tm("log.seed_urls_sitemap", count=added))

        # URLs aus lokaler Datei als Seed-URLs einspeisen
        if hasattr(self, "_file_seed_urls") and self._file_seed_urls:
            added = self._crawler.add_seed_urls(self._file_seed_urls)
            if added:
                self._write_log(tm("log.seed_urls_file", count=added))
            self._file_seed_urls = set()  # Nach Verwendung leeren

        self.sub_title = t("subtitle.crawling", url=self.start_url)

        try:
            self._results = await self._crawler.crawl(
                on_result=on_result,
                log=on_log,
            )
        except Exception as e:
            self._write_log(tm("log.crawl_error", error=e))
            self.notify(t("notify.crawl_error", error=e), severity="error")
        finally:
            self._crawl_running = False
            self._update_x_binding_label(t("binding.error_report"))

        # Abgebrochen: die bereits gecrawlten Zeilen bleiben in der Tabelle stehen.
        # Ohne die cancelled-Abfrage lief hier der komplette Abschluss weiter -
        # samt "Crawl abgeschlossen", History-Statistik und Zusammenfassung, denn
        # self._crawler wird erst ganz am Ende auf None gesetzt.
        if crawler.cancelled or not self._crawler:
            self._write_log(tm("log.crawl_cancelled"))
            self.sub_title = t("subtitle.cancelled")
            self._crawler = None
            return

        stats = self._crawler.stats
        header.update_stats(stats)

        # Baum-Tab am Ende des Crawls einmal aufbauen
        url_table.rebuild_tree(self.start_url)

        # Cursor auf die Root-Zeile setzen — sonst bleibt er auf der zuletzt
        # gecrawlten URL (Auto-Scroll) stehen. Anschliessend Detailansicht
        # nachziehen (waehrend des Crawls bewusst aus).
        url_table.move_cursor_to_top()
        self._refresh_detail_for_cursor()

        # Statistiken in den juengsten History-Eintrag nachtragen
        History.update_latest_stats(
            total_crawled=stats.total_crawled,
            total_2xx=stats.total_2xx,
            total_3xx=stats.total_3xx,
            total_4xx=stats.total_4xx,
            total_5xx=stats.total_5xx,
        )

        http_200 = [r for r in self._results if r.http_status_code == 200]
        self._write_log(tm("log.crawl_complete", duration=stats.duration_display))
        self._write_log(
            tm(
                "log.crawl_stats",
                crawled=stats.total_crawled,
                s2xx=stats.total_2xx,
                s3xx=stats.total_3xx,
                s4xx=stats.total_4xx,
                s5xx=stats.total_5xx,
                sitemap=len(http_200),
            )
        )

        if stats.urls_per_second > 0:
            self._write_log(tm("log.crawl_speed", speed=stats.urls_per_second))

        self.sub_title = t("subtitle.crawled", count=stats.total_crawled)

        # Site-Score berechnen und merken (fuer die "z"-Zusammenfassung).
        self._last_score = compute_site_score(self._results, stats)
        # Sitemap-Zusammensetzung ueber den Writer ermitteln (Single Source of
        # Truth fuer die Redirect-Aufloesung) und in den Score uebernehmen.
        sitemap_urls, resolved = SitemapWriter(self._results, base_url=self.start_url).plan()
        self._last_score.sitemap_urls = sitemap_urls
        self._last_score.resolved_redirects = resolved
        self._warn_if_all_redirected(stats)
        # Datei-Links sichern, BEVOR der Crawler verworfen wird - sonst waeren
        # sie fuer die Pruefung (Taste p) verloren.
        if self._crawler is not None:
            self._document_links = self._crawler.document_links
        self._refresh_summary_binding()

        # Auto-Save wenn --output angegeben
        if self.output_path:
            self._do_save_sitemap(self.output_path)

        self._crawler = None

        # Zusammenfassung als Modal anzeigen - aber nur in der interaktiven
        # Nutzung, nicht im Auto-Save-/Headless-Lauf (--output), der ohne
        # Bedienung durchlaufen soll.
        if not self.output_path:
            from .screens.scan_summary import ScanSummaryScreen

            self.push_screen(ScanSummaryScreen(self._last_score), callback=self._on_summary_closed)

    @staticmethod
    def all_pages_redirected(stats: CrawlStats) -> bool:
        """Prueft, ob der Crawl ausschliesslich Weiterleitungen geliefert hat.

        Kommt KEINE einzige 200er-Seite zurueck, obwohl Seiten geholt wurden,
        ist das kein normaler Zustand: die Sitemap nimmt nur 200er auf und
        bleibt damit zwangslaeufig leer. In der Praxis steckt dahinter eine
        Bot-Abwehr, die bei zu vielen gleichzeitigen Zugriffen jede Anfrage auf
        eine Sperrseite umleitet - belegt am 04.08.2026 an derselben Site:
        mit 16 parallelen Anfragen ohne Drosselung 0 von 257 Seiten mit 200,
        mit 8 Anfragen und Drosselung 276 von 341.

        Bewusst eng gefasst (2xx == 0 UND 3xx > 0), damit die Warnung nicht bei
        einer Site mit hohem, aber legitimem Weiterleitungsanteil feuert.

        Args:
            stats:
                Die Statistik des abgeschlossenen Laufs.

        Returns:
            True, wenn ausschliesslich weitergeleitet wurde.
        """
        return stats.total_2xx == 0 and stats.total_3xx > 0

    def _warn_if_all_redirected(self, stats: CrawlStats) -> None:
        """Warnt deutlich, wenn der Lauf keine einzige 200er-Seite ergab.

        Ohne diesen Hinweis endet der Lauf scheinbar normal, und erst das
        Speichern meldet lapidar "keine Seiten fuer Sitemap" - die Ursache
        bleibt dabei voellig im Dunkeln.

        Args:
            stats:
                Die Statistik des abgeschlossenen Laufs.
        """
        if not self.all_pages_redirected(stats):
            return
        self._write_log(tm("log.all_redirected", count=stats.total_3xx))
        self._write_log(tm("log.all_redirected_hint"))
        self.notify(t("notify.all_redirected", count=stats.total_3xx), severity="error", timeout=15)

    def _refresh_summary_binding(self) -> None:
        """Aktualisiert die Footer-Sichtbarkeit der Zusammenfassungs-Taste."""
        with contextlib.suppress(Exception):
            self.refresh_bindings()

    def action_show_summary(self) -> None:
        """Zeigt die Zusammenfassung des letzten Crawls erneut an."""
        if self._last_score is None:
            self.notify(t("notify.no_summary"), severity="warning")
            return
        from .screens.scan_summary import ScanSummaryScreen

        self.push_screen(ScanSummaryScreen(self._last_score), callback=self._on_summary_closed)

    def _on_summary_closed(self, result: str | None) -> None:
        """Callback der Zusammenfassung: bei "save" den Sitemap-Dialog oeffnen."""
        if result == "save":
            self.action_save_sitemap()

    def action_action_x(self) -> None:
        """Doppelbelegung: Waehrend Crawl abbrechen, danach Fehlerbericht erzeugen."""
        if self._crawl_running and self._crawler:
            self._do_cancel_crawl()
        elif self._results:
            self._do_save_error_report()

    def _do_cancel_crawl(self) -> None:
        """Bricht den laufenden Crawl ab."""
        if not self._crawl_running or not self._crawler:
            self.notify(t("notify.no_crawl_active"), severity="warning")
            return

        self._crawler.cancel()
        self._write_log(tm("log.cancel_crawl"))
        self.notify(t("notify.crawl_cancelling"))
        # Sichtbare Rueckmeldung, solange der Lauf ausleuft - der Toast ist nach
        # ein paar Sekunden weg, die Kopfzeile bleibt.
        self.sub_title = t("subtitle.cancelling")

    def _do_save_error_report(self) -> None:
        """Erzeugt und speichert einen JSON-Fehlerbericht."""
        if not self._results:
            self.notify(t("notify.no_results"), severity="warning")
            return

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        hostname = urlparse(self.start_url).hostname or "unknown"
        hostname = hostname.replace(".", "-")
        filename = f"fehler_{hostname}_{timestamp}.json"

        errors = [r for r in self._results if r.is_error]
        if not errors:
            self._write_log(tm("log.no_errors_report"))
            self.notify(t("notify.no_errors"), severity="information")
            return

        # Stats vom letzten Crawl holen
        from .models.crawl_result import CrawlStats

        stats = CrawlStats()
        # Stats aus den Ergebnissen rekonstruieren
        stats.total_crawled = len(
            [r for r in self._results if r.status not in (PageStatus.PENDING, PageStatus.MAX_DEPTH, PageStatus.SKIPPED)]
        )
        stats.total_discovered = len(self._results)
        for r in self._results:
            if r.http_status_code:
                cat = r.http_status_code // 100
                if cat == 2:
                    stats.total_2xx += 1
                elif cat == 3:
                    stats.total_3xx += 1
                elif cat == 4:
                    stats.total_4xx += 1
                elif cat == 5:
                    stats.total_5xx += 1
        stats.total_errors = (
            stats.total_4xx
            + stats.total_5xx
            + len(
                [
                    r
                    for r in self._results
                    if r.status in (PageStatus.ERROR, PageStatus.TIMEOUT) and r.http_status_code < 400
                ]
            )
        )

        Reporter.save_error_report(self._results, stats, self.start_url, filename)
        self._write_log(tm("log.error_report_written", filename=self.file_link_markup(filename), count=len(errors)))
        self.notify(t("notify.error_report", filename=filename, count=len(errors)))

    def action_check_files(self) -> None:
        """Oeffnet den Dialog zur Pruefung verlinkter Dateien (PDF, Office ...).

        Geprueft werden die beim Crawl eingesammelten Datei-Links. Der Crawl
        selbst holt sie nicht ab, deshalb faellt eine tote Datei sonst nicht
        auf - genau der Fall vom 04.08.2026 mit einem zeitweise nicht
        abrufbaren PDF.
        """
        if not self._document_links:
            self.notify(t("filecheck.no_files"), severity="warning")
            return

        from .screens.file_check import FileCheckScreen
        from .services.file_checker import FileChecker

        # Dieselben Ruecksichten wie beim Crawl - ein Schwung ungebremster
        # Anfragen laeuft sonst in dieselbe Bot-Abwehr.
        checker = FileChecker(
            timeout=self._settings.timeout,
            concurrency=self._settings.concurrency,
            rate_per_minute=self._settings.rate_per_minute if self._settings.rate_limit_enabled else 0,
            user_agent=self._settings.user_agent,
            proxy=self._settings.proxy_url,
            verify_tls=self.verify_tls,
            cookies=self.cookies,
            start_url=self.start_url,
        )
        self.push_screen(FileCheckScreen(self._document_links, checker))

    def on_file_check_screen_finished(self, event: FileCheckScreen.Finished) -> None:
        """Schreibt das Pruefergebnis ins Log - inklusive klickbarer Links.

        Benannter Handler statt ``@on``-Dekorator: der Screen wird erst in
        ``action_check_files`` importiert, die Klasse steht zur
        Definitionszeit also gar nicht zur Verfuegung.
        """
        summary = event.summary
        # Dateien auf einer fremden Umgebung sind auch dann ein Befund, wenn
        # sie erreichbar sind - der Link zeigt aus PROD in die Testumgebung.
        if summary.fremde_umgebung:
            self._write_log(tm("log.filecheck_foreign", count=len(summary.fremde_umgebung)))
            for ergebnis in summary.fremde_umgebung:
                self._write_log(
                    tm(
                        "log.filecheck_failed_item",
                        status=urlparse(ergebnis.url).netloc,
                        link=self.link_markup(ergebnis.url, ergebnis.url),
                        source=ergebnis.fundort or "-",
                    )
                )
        fehler = summary.failed
        if not fehler:
            self._write_log(tm("log.filecheck_all_ok", total=summary.total))
            return
        self._write_log(
            tm(
                "log.filecheck_done",
                total=summary.total,
                ok=summary.ok_count,
                failed=len(fehler),
            )
        )
        for ergebnis in fehler:
            self._write_log(
                tm(
                    "log.filecheck_failed_item",
                    status=ergebnis.error_message or ergebnis.status_code,
                    link=self.link_markup(ergebnis.url, ergebnis.url),
                    source=ergebnis.fundort or "-",
                )
            )

    def action_save_sitemap(self) -> None:
        """Oeffnet den Speichern-unter-Dialog fuer die Sitemap-XML."""
        if not self._results:
            self.notify(t("notify.no_results_crawl"), severity="warning")
            return

        from textual_fspicker import FileSave, Filters

        # Dateinamen-Vorschlag generieren.
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        hostname = urlparse(self.start_url).hostname or "unknown"
        hostname = hostname.replace(".", "-")
        suggested = f"sitemap_{hostname}_{timestamp}.xml"

        self.push_screen(
            FileSave(
                location=self._last_export_dir,
                title=t("save_dialog.title"),
                save_button=t("save_dialog.save_button"),
                cancel_button=t("save_dialog.cancel_button"),
                default_file=suggested,
                filters=Filters(
                    (t("save_dialog.filter_xml"), lambda p: p.suffix.lower() == ".xml"),
                    (t("save_dialog.filter_all"), lambda p: True),
                ),
            ),
            callback=self._on_sitemap_target_chosen,
        )

    def _on_sitemap_target_chosen(self, target: Path | None) -> None:
        """Callback des Speichern-Dialogs: schreibt die Sitemap an den Zielpfad.

        Args:
            target:
                Der gewaehlte Zielpfad oder None bei Abbruch.
        """
        if target is None:
            return
        self._last_export_dir = str(target.parent)
        self._do_save_sitemap(str(target))

    def _do_save_sitemap(self, output_path: str) -> None:
        """Erzeugt und speichert die Sitemap.

        Args:
            output_path: Ausgabe-Pfad.
        """
        writer = SitemapWriter(self._results, base_url=self.start_url)
        written = writer.write(output_path)

        if not written:
            # Der haeufigste Grund fuer eine leere Sitemap ist, dass jede Seite
            # weitergeleitet wurde - dann die Ursache nennen statt nur das
            # Symptom, sonst sucht der Anwender den Fehler beim Speichern.
            redirected = sum(
                1 for r in self._results if r.status in (PageStatus.REDIRECT, PageStatus.REDIRECT_EXTERNAL)
            )
            if redirected and not any(r.http_status_code == 200 for r in self._results):
                self._write_log(tm("log.all_redirected", count=redirected))
                self._write_log(tm("log.all_redirected_hint"))
                self.notify(
                    t("notify.no_pages_all_redirected", count=redirected),
                    severity="error",
                    timeout=15,
                )
                return
            self._write_log(tm("log.no_pages_sitemap"))
            self.notify(t("notify.no_pages_for_sitemap"), severity="warning")
            return

        for path in written:
            self._write_log(tm("log.sitemap_written", path=self.file_link_markup(path)))

        # Aufgeloeste Redirect-Ziele (Alias-Faelle) einzeln ins Log
        for target in writer.resolved_targets:
            self._write_log(tm("log.sitemap_redirect_target", url=self.link_markup(target, target)))

        http_200 = [r for r in self._results if r.http_status_code == 200]
        total = len(http_200) + len(writer.resolved_targets)
        redirects = len(writer.resolved_targets)
        if redirects:
            self.notify(t("notify.sitemap_saved_redirects", path=written[0], count=total, redirects=redirects))
        else:
            self.notify(t("notify.sitemap_saved", path=written[0], count=total))

    def action_show_settings(self) -> None:
        """Zeigt den Settings-Dialog (Sprache + Crawl-Optionen).

        Liest die Werte AUS DEM PERSISTENT-STORAGE (``self._settings``) und
        NICHT aus den Runtime-Attributen — die werden naemlich beim
        History-Restore temporaer mit den Crawl-Parametern des historischen
        Eintrags ueberschrieben. Settings = was als naechster Default geht;
        Runtime = was der naechste Crawl konkret nutzt.
        """
        from .screens.settings import SitemapSettingsScreen

        current: dict[str, object] = {
            "language": self._settings.language,
            "respect_robots": self._settings.respect_robots,
            "render": self._settings.render,
            "show_preview": self._settings.show_preview,
            "concurrency": self._settings.concurrency,
            "rate_limit_enabled": self._settings.rate_limit_enabled,
            "rate_per_minute": self._settings.rate_per_minute,
            "timeout": self._settings.timeout,
            "max_depth": self._settings.max_depth,
            "max_retries": self._settings.max_retries,
            "no_headless": self._settings.no_headless,
            "user_agent": self._settings.user_agent,
            "cookies": self._settings.cookies,
            "proxy_url": self._settings.proxy_url,
            "verify_tls": self._settings.verify_tls,
            "jira_format": self._settings.jira_format,
        }
        self.push_screen(
            SitemapSettingsScreen(current, lang=current_language()),
            callback=self._on_settings_closed,
        )

    def _on_settings_closed(self, result: dict[str, object] | None) -> None:
        """Uebernimmt die geaenderten Settings und persistiert sie.

        Args:
            result: Geaendertes Settings-Dict oder None bei Abbruch.
        """
        if result is None:
            return

        self.respect_robots = bool(result.get("respect_robots", self.respect_robots))
        self.render_js = bool(result.get("render", self.render_js))
        # Werte aus dem Settings-Dict sind als object typisiert - ueber str()
        # in int wandeln (deckt int und numerische Strings ab).
        self.concurrency = int(str(result.get("concurrency", self.concurrency)))
        self.timeout = int(str(result.get("timeout", self.timeout)))
        self.max_depth = int(str(result.get("max_depth", self.max_depth)))
        self.max_retries = int(str(result.get("max_retries", self.max_retries)))

        new_preview = bool(result.get("show_preview", self.show_preview))
        # Runtime-Flag sofort uebernehmen — sonst feuert _load_preview weiter
        # und das Panel bleibt sichtbar bis zum Neustart.
        self.show_preview = new_preview
        with contextlib.suppress(Exception):
            panel = self.query_one("#preview-panel", PreviewPanel)
            panel.display = new_preview

        # Browser-/Request-Optionen: Runtime-Werte fuer den naechsten Crawl.
        self.headless = not bool(result.get("no_headless", not self.headless))
        self.user_agent = str(result.get("user_agent", self.user_agent))
        cookies_raw = str(result.get("cookies", ""))
        self.cookies = parse_cookies(cookies_raw)
        self.proxy_url = str(result.get("proxy_url", self.proxy_url))

        self._settings.respect_robots = self.respect_robots
        self._settings.render = self.render_js
        self._settings.concurrency = self.concurrency
        self._settings.timeout = self.timeout
        self._settings.max_depth = self.max_depth
        self._settings.max_retries = self.max_retries
        self._settings.show_preview = new_preview
        self._settings.no_headless = not self.headless
        self._settings.user_agent = self.user_agent
        self._settings.cookies = cookies_raw
        self._settings.proxy_url = self.proxy_url
        self._settings.verify_tls = bool(result.get("verify_tls", self._settings.verify_tls))
        self.verify_tls = self._settings.verify_tls and not self._insecure
        if self._preview_service is not None:
            self._preview_service.verify_tls = self.verify_tls
        self._settings.language = str(result.get("language", self._settings.language))
        self._settings.jira_format = str(result.get("jira_format", self._settings.jira_format))
        self._settings.rate_limit_enabled = bool(result.get("rate_limit_enabled", self._settings.rate_limit_enabled))
        self._settings.rate_per_minute = int(str(result.get("rate_per_minute", self._settings.rate_per_minute)))
        # Runtime-Wert fuer den naechsten Crawl (0 = ungebremst).
        self.rate_per_minute = self._settings.rate_per_minute if self._settings.rate_limit_enabled else 0
        self._settings.save()

        # CrawlHeader-Konfiguration an die geaenderten Werte anpassen
        with contextlib.suppress(Exception):
            header = self.query_one("#summary", CrawlHeader)
            header.update_config(self.render_js, self.respect_robots, self.concurrency, self.timeout, self.max_depth)

        self._write_log(tm("log.robots_respected") if self.respect_robots else t("log.robots_ignored"))
        self._write_log(tm("log.playwright_on") if self.render_js else t("log.playwright_off"))

    def action_toggle_errors(self) -> None:
        """Schaltet den Error-Filter in der Tabelle um."""
        if not self._results:
            self.notify(t("notify.no_results_dot"), severity="warning")
            return

        url_table = self.query_one("#url-table", UrlTable)
        active = url_table.toggle_error_filter()

        # Detail-Panel zuruecksetzen (ausgewaehlte URL evtl. nicht mehr sichtbar)
        stats_panel = self.query_one("#stats-panel", StatsPanel)
        stats_panel.clear_detail()

        # Footer-Label syncen: aktiver Filter -> "Alle anzeigen", sonst zurueck
        new_label = t("binding.errors_show_all") if active else t("binding.errors_only")
        for i, b in enumerate(self._bindings.key_to_bindings.get("e", [])):
            if b.action == "toggle_errors":
                self._bindings.key_to_bindings["e"][i] = dataclasses.replace(b, description=new_label)
                break
        self.refresh_bindings()

        if active:
            self._write_log(tm("log.filter_errors"))
            self.notify(t("notify.filter_errors"))
        else:
            self._write_log(tm("log.filter_all"))
            self.notify(t("notify.filter_all"))

    def action_show_history(self) -> None:
        """Zeigt den History-Dialog an."""
        from .screens.history import HistoryScreen

        self.push_screen(HistoryScreen(), self._on_history_selected)

    def _on_history_selected(self, entry: HistoryEntry | None) -> None:
        """Callback nach History-Auswahl.

        Aus der History wird nur die URL uebernommen. Die Crawl-Parameter
        (Threads, Timeout, Max-Tiefe, Rendering, robots.txt, Cookies,
        User-Agent) bleiben unangetastet — der naechste Crawl benutzt die
        aktuell in den Settings konfigurierten Werte. Sonst wuerde ein
        History-Pick die bewusst geaenderten Settings still ueberschreiben.

        Args:
            entry: Der ausgewaehlte HistoryEntry oder None.
        """
        if entry is None:
            return

        self.start_url = entry.url
        # Startklar: Footer-Taste "c" blinkt, bis der Crawl gestartet wird.
        self._crawl_ready = True

        # UI aktualisieren
        mode = t("mode.playwright") if self.render_js else t("mode.httpx")
        self.sub_title = self.start_url
        header = self.query_one("#summary", CrawlHeader)
        header.update_config(
            self.render_js,
            self.respect_robots,
            self.concurrency,
            self.timeout,
            self.max_depth,
        )
        header.set_url(self.link_markup(self.start_url, self.start_url))

        self._write_log(
            tm(
                "log.history_loaded",
                url=self.link_markup(self.start_url, self.start_url),
                mode=mode,
                max_depth=self.max_depth,
                concurrency=self.concurrency,
            )
        )

    def on_url_table_url_highlighted(self, event: UrlTable.UrlHighlighted) -> None:
        """Aktualisiert das Detail-Panel (und ggf. die Vorschau) bei Cursor-Bewegung.

        Waehrend eines laufenden Crawls bleibt die Detailansicht aus —
        Crawl-Performance hat Vorrang, und die Cursor-Position springt im
        Auto-Scroll-Modus sowieso staendig. Erst nach Crawl-Ende wird die
        Detailansicht durch ``_refresh_detail_for_cursor`` aktiviert.
        """
        if self._crawl_running:
            return
        stats_panel = self.query_one("#stats-panel", StatsPanel)
        stats_panel.show_url_detail(event.result)
        if self.show_preview:
            self._load_preview(event.result.url, self._preview_validator(event.result))
        # Footer-Sichtbarkeit von 'view_source' haengt an der markierten Zeile.
        self.refresh_bindings()

    def _refresh_detail_for_cursor(self) -> None:
        """Setzt die Detailansicht passend zur aktuell markierten Tabellen-Zeile."""
        url_table = self.query_one("#url-table", UrlTable)
        current = url_table.current_result()
        if current is None:
            return
        stats_panel = self.query_one("#stats-panel", StatsPanel)
        stats_panel.show_url_detail(current)
        if self.show_preview:
            self._load_preview(current.url, self._preview_validator(current))

    @staticmethod
    def _preview_validator(result: CrawlResult) -> str:
        """Baut den Vorschau-Cache-Validator aus der Crawl-Antwort.

        Prioritaet: ETag > Last-Modified > Content-Length/Dokumentgroesse.
        Leer, wenn nichts davon vorliegt (dann entscheidet nur das TTL).

        Args:
            result: Das CrawlResult der markierten URL.

        Returns:
            Validator-String (z.B. ``"etag:..."``) oder leer.
        """
        headers = {k.lower(): v for k, v in result.response_headers.items()}
        etag = headers.get("etag", "").strip()
        if etag:
            return f"etag:{etag}"
        # Last-Modified liegt als eigenes Feld vor (nicht in response_headers).
        if result.last_modified.strip():
            return f"lm:{result.last_modified.strip()}"
        if result.page_size:
            return f"len:{result.page_size}"
        return ""

    @work(exclusive=True, group="preview")
    async def _load_preview(self, url: str, validator: str = "") -> None:
        """Laedt den Seiten-Screenshot fuer das Vorschau-Panel.

        Args:
            url: Die zu fotografierende URL.
            validator: Cache-Validator aus der Crawl-Antwort (siehe
                ``_preview_validator``).
        """
        panel = self.query_one("#preview-panel", PreviewPanel)
        panel.show_loading()
        if self._preview_service is None:
            self._preview_service = PreviewService(proxy=self.proxy_url, verify_tls=self.verify_tls)
        # on_phase aktualisiert die Live-Phase im Panel. Der Worker laeuft im
        # Textual-Event-Loop, daher ist der direkte Widget-Zugriff sicher.
        data = await self._preview_service.capture(url, validator, on_phase=panel.set_phase)
        panel.show_preview(data)
        if data is None and self._preview_service.last_error:
            self._write_log(tm("log.preview_failed", error=self._preview_service.last_error))

    async def on_unmount(self) -> None:
        """Beendet den Vorschau-Sidecar sauber.

        Reihenfolge ist wichtig: erst laufende Preview-Worker abbrechen,
        dann Browser/Playwright schliessen. Sonst feuert ein in-flight
        ``page.goto()`` noch nach dem Browser-Close ein
        ``net::ERR_ABORTED`` als unbehandelte Future-Exception auf stderr.
        """
        cancelled_preview = False
        for worker in list(self.workers):
            if getattr(worker, "group", None) == "preview":
                worker.cancel()
                cancelled_preview = True
        # Kurz warten, damit die page.close()-finally-Bloecke durchlaufen
        # bevor wir den Browser killen.
        if cancelled_preview:
            await asyncio.sleep(0.2)
        if self._preview_service is not None:
            await self._preview_service.close()

    def action_toggle_log(self) -> None:
        """Blendet das Log-Panel (samt Splitter) ein/aus."""
        log_panel = self.query_one("#crawl-log", LogPanel)
        log_panel.toggle()
        self.query_one("#log-splitter", HorizontalSplitter).set_class(log_panel.has_class("-log-hidden"), "hidden")

    def on_log_panel_hidden(self, event: LogPanel.Hidden) -> None:
        """Log per Kontextmenue ausgeblendet — Splitter mit ausblenden."""
        self.query_one("#log-splitter", HorizontalSplitter).add_class("hidden")

    def action_log_bigger(self) -> None:
        """Vergroessert den Log-Bereich."""
        self._log_height = min(self._log_height + LOG_HEIGHT_STEP, LOG_HEIGHT_MAX)
        self._apply_log_height()

    def action_log_smaller(self) -> None:
        """Verkleinert den Log-Bereich."""
        self._log_height = max(self._log_height - LOG_HEIGHT_STEP, LOG_HEIGHT_MIN)
        self._apply_log_height()

    def _apply_log_height(self) -> None:
        """Setzt die Log-Hoehe konkret und gibt der URL-Tabelle den Restplatz.

        url-table auf 4fr zuruecksetzen, damit kein Leerraum entsteht, falls
        der Splitter zuvor eine konkrete Tabellenhoehe gesetzt hatte.
        """
        self.query_one("#crawl-log", LogPanel).styles.height = self._log_height
        self.query_one("#url-table", UrlTable).styles.height = "4fr"

    def on_horizontal_splitter_resized(self, event: HorizontalSplitter.Resized) -> None:
        """Nach dem Log-Splitter-Drag faengt der Log (1fr) den Restplatz auf."""
        self.query_one("#crawl-log", LogPanel).styles.height = "1fr"

    # --- Fremdtext in der Oberflaeche ---------------------------------------

    def link_markup(self, text: str, target: str) -> str:
        """Klickbarer Link auf eine Webadresse.

        Ziele stammen aus gecrawlten Seiten. Alles ausser http(s) wuerde das
        Betriebssystem mit einem beliebigen Programm oeffnen und bleibt Text.

        Args:
            text:
                Sichtbarer Linktext, wird maskiert.
            target:
                Die Zieladresse.

        Returns:
            Das Markup fuer den Link oder den blossen Text.
        """
        sicher = als_markup(text)
        return Markup(super().link_markup(sicher, target)) if ist_web_url(target) else sicher

    def file_link_markup(self, path: str) -> str:
        """Klickbarer Link auf eine Datei, die diese Anwendung selbst geschrieben hat."""
        return Markup(super().link_markup(als_markup(path), path))

    def linkify_urls(self, message: str) -> str:
        """Macht rohe URLs klickbar, ohne die Maskierung des Fremdtexts zu zerreissen."""
        return _URL_IM_LOG.sub(lambda m: self.link_markup(m.group(1), m.group(1)), message)

    def notify(self, message: str, **kwargs: Any) -> None:  # type: ignore[override]
        """Zeigt eine Meldung woertlich an, sie kann URLs und Servertexte enthalten."""
        kwargs["markup"] = False
        super().notify(ohne_steuerzeichen(message), **kwargs)

    # --- Source-Code-Viewer fuer defekte Links ----------------------------

    def source_link_markup(
        self,
        label: str,
        source_url: str,
        target_url: str,
        link_text: str = "",
    ) -> str:
        """Markup-Snippet, das auf Klick den HTML-Quellcode der Quell-Seite zeigt.

        Args:
            label:
                Sichtbarer Linktext (z.B. ``"Code anzeigen"``).
            source_url:
                Die verweisende Seite, deren HTML wir laden.
            target_url:
                Die defekte URL, deren Stelle im HTML wir suchen.
            link_text:
                Optional: der ``<a>``-Linktext aus dem Crawl — wird als
                Fallback an ``_locate`` gereicht, wenn die URL-Varianten
                nichts treffen.

        Returns:
            ``[@click=app.show_source({id})]label[/]`` — der Action-Handler
            unten loest die ID auf und oeffnet den ``SourceViewScreen``.
        """
        self._source_counter += 1
        link_id = self._source_counter
        self._source_registry[link_id] = (source_url, target_url, link_text)
        # Label escapen: enthaelt es eckige Klammern (z.B. "[show source]"),
        # frisst Rich-Markup sie sonst als Tag und der Linktext verschwindet.
        return Markup(f"[@click=app.show_source({link_id})]{als_markup(label)}[/]")

    def action_show_source(self, link_id: str) -> None:
        """Holt das HTML der Quelle und oeffnet den Code-View-Modal."""
        try:
            key = int(link_id)
        except (TypeError, ValueError):
            return
        entry = self._source_registry.get(key)
        if entry is None:
            return
        source_url, target_url, link_text = entry
        self._load_source_view(source_url, target_url, link_text)

    @work(exclusive=True, group="source_view")
    async def _load_source_view(self, source_url: str, target_url: str, link_text: str = "") -> None:
        """Holt die Quell-Seite, sucht die Linkstelle und zeigt den Modal."""
        from .screens.source_view import SourceViewScreen
        from .services.source_fetcher import fetch_and_locate

        self.notify(t("notify.source_loading"), severity="information", timeout=2)
        try:
            loc = await fetch_and_locate(
                source_url,
                target_url,
                link_text=link_text,
                cookies=self.cookies,
                user_agent=self.user_agent,
                proxy=self.proxy_url,
                verify_tls=self.verify_tls,
            )
        except Exception as exc:
            self.notify(t("notify.source_fetch_failed", error=str(exc)), severity="error")
            return
        self.push_screen(
            SourceViewScreen(
                html=loc.html,
                line=loc.line,
                column=loc.column,
                length=loc.length,
                source_url=source_url,
                target_url=target_url,
            )
        )

    def action_show_http_codes(self) -> None:
        """Zeigt die HTTP-Statuscode-Referenz aus textual-widgets an."""
        from textual_widgets import HttpStatusScreen

        self.push_screen(HttpStatusScreen(lang=current_language()))

    def action_show_about(self) -> None:
        """Zeigt den standardisierten About-Dialog aus textual-widgets an."""
        from textual_widgets import AboutScreen

        from . import __author__, __year__

        self.push_screen(
            AboutScreen(
                app_name="Sitemap Tracker",
                version=__version__,
                author=__author__,
                release=__year__,
                description=t("about.description"),
                lang=current_language(),
                license="Apache-2.0",
                url="https://github.com/michaelblaess/sitemap-tracker",
            )
        )

    def action_jira_report(self) -> None:
        """Kopiert eine JIRA-Wiki-Tabelle mit Fehlern in die Zwischenablage."""
        if not self._results:
            self.notify(t("notify.no_results"), severity="warning")
            return

        table_text = Reporter.generate_jira_table(self._results, self.start_url, fmt=self._settings.jira_format)

        if not table_text:
            self._write_log(tm("log.no_errors_jira"))
            self.notify(t("notify.no_errors"), severity="information")
            return

        self.copy_to_clipboard(table_text)
        error_count = len([r for r in self._results if r.is_error])
        self._write_log(tm("log.jira_copied", count=error_count))
        self.notify(t("notify.jira_copied", count=error_count))

    def action_save_forms(self) -> None:
        """Exportiert alle Seiten mit Formularen als JSON-Datei."""
        if not self._results:
            self.notify(t("notify.no_results"), severity="warning")
            return

        form_pages = [r for r in self._results if r.has_form and r.http_status_code == 200]
        if not form_pages:
            self._write_log(tm("log.no_forms"))
            self.notify(t("notify.no_forms"), severity="information")
            return

        timestamp = datetime.now().strftime("%Y-%m-%d")
        hostname = urlparse(self.start_url).hostname or "unknown"
        filename = f"formulare_{hostname}_{timestamp}.json"

        Reporter.save_forms_report(self._results, self.start_url, filename)
        self._write_log(tm("log.forms_written", filename=self.file_link_markup(filename), count=len(form_pages)))
        self.notify(t("notify.forms_saved", filename=filename, count=len(form_pages)))

    def action_sitemap_diff(self) -> None:
        """Kopiert den Sitemap-Diff (fehlende/ueberfluessige URLs) in die Zwischenablage."""
        if not self._results:
            self.notify(t("notify.no_results"), severity="warning")
            return

        if not self._official_sitemap_urls:
            self.notify(t("notify.no_official_sitemap"), severity="warning")
            return

        # Nur HTTP-200 Seiten vergleichen
        crawled_urls = {r.url for r in self._results if r.http_status_code == 200}

        not_in_sitemap = sorted(crawled_urls - self._official_sitemap_urls)
        not_crawled = sorted(self._official_sitemap_urls - crawled_urls)

        lines: list[str] = []
        lines.append(t("diff.header"))
        lines.append(t("diff.official_count", count=len(self._official_sitemap_urls)))
        lines.append(t("diff.crawled_count", count=len(crawled_urls)))
        lines.append("")

        lines.append(t("diff.not_in_sitemap", count=len(not_in_sitemap)))
        for url in not_in_sitemap:
            lines.append(url)

        lines.append("")
        lines.append(t("diff.not_crawled", count=len(not_crawled)))
        for url in not_crawled:
            lines.append(url)

        text = "\n".join(lines)
        self.copy_to_clipboard(text)
        self._write_log(tm("log.sitemap_diff_copied", missing=len(not_in_sitemap), not_crawled=len(not_crawled)))
        self.notify(t("notify.sitemap_diff", missing=len(not_in_sitemap), not_crawled=len(not_crawled)))

    def action_view_source(self) -> None:
        """Oeffnet die Quelltext-Ansicht fuer die markierte Fehlerseite.

        Tastatur-Aequivalent zum ``[Im Quelltext zeigen]``-Klick im
        Detail-Panel bzw. zum Kontextmenue-Eintrag - nimmt die erste
        verweisende Seite der aktuell markierten 4xx/5xx-Zeile.
        """
        url_table = self.query_one("#url-table", UrlTable)
        url_table.show_source_for_current()

    def action_copy_detail(self) -> None:
        """Kopiert die URL-Details der markierten URL in die Zwischenablage."""
        from .widgets.stats_panel import _sanitize_url

        stats_panel = self.query_one("#stats-panel", StatsPanel)
        result = stats_panel._selected_result

        if not result:
            self.notify(t("notify.no_url_selected"), severity="warning")
            return

        safe_url = _sanitize_url(result.url)
        lines = [
            t("copy.url", url=safe_url),
            t("copy.status", icon=result.status_icon, status=result.status.value),
        ]
        if result.redirect_url:
            lines.append(t("copy.redirect", url=_sanitize_url(result.redirect_url)))
        lines.extend(
            [
                t("copy.http", code=result.http_status_code if result.http_status_code else "-"),
                t("copy.depth", depth=result.depth),
                t("copy.links", count=result.links_found),
                t("copy.load_time", time=f"{result.load_time_ms:.0f}ms" if result.load_time_ms else "-"),
            ]
        )

        if result.content_type:
            lines.append(f"Content-Type: {result.content_type}")
        if result.last_modified:
            lines.append(f"Last-Modified: {result.last_modified}")
        if result.parent_url:
            lines.append(f"Parent: {_sanitize_url(result.parent_url)}")
        if result.error_message:
            lines.append(t("copy.error", message=result.error_message))

        if result.referring_pages:
            lines.append("")
            lines.append(t("copy.referring_pages"))
            for ref in result.referring_pages:
                link_text = ref.get("link_text", "Link")
                ref_url = _sanitize_url(ref.get("url", ""))
                lines.append(f'  "{link_text}" \u2192 {ref_url}')

        text = "\n".join(lines)
        self.copy_to_clipboard(text)
        self.notify(t("notify.details_copied"))

    def watch_theme(self, theme_name: str) -> None:
        """Speichert das Theme bei Aenderung persistent.

        Args:
            theme_name: Name des neuen Themes.
        """
        self._settings.theme = theme_name
        self._settings.save()
        self._log_theme()

    def _log_theme(self) -> None:
        """Schreibt das aktive Theme ins Log.

        Textual zeigt nirgends an, welches Theme gerade laeuft - nach einem
        Neustart weiss man also nicht, was man vor sich hat. Der technische
        Name steht mit dabei, weil genau der in den Einstellungen und in der
        Befehlspalette auftaucht.
        """
        with contextlib.suppress(Exception):
            from textual_themes import THEME_DISPLAY_NAMES

            name = self.theme or ""
            anzeige = THEME_DISPLAY_NAMES.get(name, name)
            beschriftung = f"{anzeige} ({name})" if anzeige != name else name
            self._write_log(tm("log.theme_active", name=beschriftung))
            if self._discarded_theme:
                self._write_log(tm("log.theme_unknown", name=self._discarded_theme))
                self._discarded_theme = ""

    def check_action(self, action: str, parameters: tuple) -> bool | None:
        """Steuert Sichtbarkeit von Bindings.

        Args:
            action: Name der Aktion.
            parameters: Aktionsparameter.

        Returns:
            True wenn sichtbar, None wenn versteckt.
        """
        if action == "action_x":
            if self._crawl_running:
                return True
            if self._results:
                return True
            return None
        if action == "start_crawl":
            return None if self._crawl_running else True
        if action == "save_sitemap":
            return True if self._results else None
        if action == "check_files":
            # Nur anbieten, wenn der letzte Lauf tatsaechlich Datei-Links
            # eingesammelt hat - sonst oeffnet der Dialog ins Leere.
            return True if self._document_links else None
        if action == "toggle_errors":
            return True if self._results else None
        if action == "view_source":
            if self._crawl_running or not self._results:
                return None
            try:
                return True if self.query_one("#url-table", UrlTable).has_source_for_current() else None
            except Exception:
                return None
        if action in ("jira_report", "copy_detail", "save_forms"):
            return True if self._results else None
        if action == "sitemap_diff":
            return True if self._results and self._official_sitemap_urls else None
        if action == "show_history":
            return None if self._crawl_running else True
        if action == "show_summary":
            return True if self._last_score is not None else None
        return True

    async def action_quit(self) -> None:
        """Beendet die App und raeumt auf."""
        if self._crawler:
            self._crawler.cancel()

            # Playwright TargetClosedError unterdruecken
            loop = asyncio.get_running_loop()
            original_handler = loop.get_exception_handler()

            def _suppress_target_closed(the_loop, context):
                exception = context.get("exception")
                if exception is not None:
                    exc_name = type(exception).__name__
                    if exc_name == "TargetClosedError":
                        return
                if original_handler:
                    original_handler(the_loop, context)
                else:
                    the_loop.default_exception_handler(context)

            loop.set_exception_handler(_suppress_target_closed)
            self._crawler = None
            self._crawl_running = False

        self.exit()

    def _write_log(self, line: str) -> None:
        """Schreibt eine Zeile ins Log-Panel.

        Rohe URLs in der Nachricht werden automatisch zu klickbaren Links
        (ohne CTRL, mit Hover-Highlight). Bereits gelinkte URLs bleiben
        unberuehrt — siehe ``ClickableLinksMixin.linkify_urls``.

        Args:
            line: Log-Nachricht (kann Rich-Markup enthalten).
        """
        with contextlib.suppress(Exception):
            self.query_one("#crawl-log", LogPanel).write_log(self.linkify_urls(line))
