"""Settings-Dialog fuer den Sitemap Tracker.

Erbt vom standardisierten `BaseSettingsScreen` (textual-widgets): die Basis
liefert Look, Sprach-Tab und Save/Cancel; diese Klasse ergaenzt nur den
Crawl-Tab mit den App-spezifischen Optionen.
"""

from __future__ import annotations

from pathlib import Path

from textual import on
from textual.app import ComposeResult
from textual.containers import Horizontal, VerticalScroll
from textual.widgets import Checkbox, Input, Label, Select, Static, TabPane
from textual_slider import Slider
from textual_widgets import BaseSettingsScreen

from ..i18n import t
from ..models.history import History
from ..models.settings import CRASH_LOG_NAME, SETTINGS_FILE
from ..services.preview_service import CACHE_DIR as PREVIEW_CACHE_DIR


class SitemapSettingsScreen(BaseSettingsScreen):
    """App-Settings: Sprache (von der Basis) + Crawl-Optionen."""

    DEFAULT_CSS = """
    SitemapSettingsScreen .rate-value {
        padding: 0 1;
    }
    SitemapSettingsScreen .rate-value.off {
        color: $text-disabled;
    }
    SitemapSettingsScreen #set-rate {
        width: 1fr;
        margin: 0 1;
    }
    """

    def app_tabs(self) -> ComposeResult:
        """Ergaenzt den Crawl-Tab mit robots.txt, Playwright und Crawl-Parametern."""
        with TabPane(t("settings.tab_crawl"), id="settings-tab-crawl"), VerticalScroll():
            with Horizontal(classes="settings-row"):
                yield Label(t("settings.robots_label"))
                yield Checkbox(
                    t("settings.robots_checkbox"),
                    value=bool(self._settings.get("respect_robots", True)),
                    id="set-robots",
                )
            with Horizontal(classes="settings-row"):
                yield Label(t("settings.playwright_label"))
                yield Checkbox(
                    t("settings.playwright_checkbox"),
                    value=bool(self._settings.get("render", False)),
                    id="set-playwright",
                )
            with Horizontal(classes="settings-row"):
                yield Label(t("settings.preview_label"))
                yield Checkbox(
                    t("settings.preview_checkbox"),
                    value=bool(self._settings.get("show_preview", False)),
                    id="set-preview",
                )
            with Horizontal(classes="settings-row"):
                yield Label(t("settings.concurrency_label"))
                yield Input(
                    value=str(self._settings.get("concurrency", 8)),
                    type="integer",
                    id="set-concurrency",
                )
            rate_on = bool(self._settings.get("rate_limit_enabled", True))
            rate_value = self._clamp(self._settings.get("rate_per_minute", 60), 60, 10, 240)
            with Horizontal(classes="settings-row"):
                yield Label(t("settings.rate_label"))
                yield Checkbox(
                    t("settings.rate_checkbox"),
                    value=rate_on,
                    id="set-rate-on",
                )
            yield Static(
                self._rate_label(rate_value),
                id="rate-value",
                classes="rate-value" if rate_on else "rate-value off",
            )
            yield Slider(min=10, max=240, step=10, value=rate_value, id="set-rate", disabled=not rate_on)
            yield Static(t("settings.rate_hint"), classes="settings-hint")
            with Horizontal(classes="settings-row"):
                yield Label(t("settings.timeout_label"))
                yield Input(
                    value=str(self._settings.get("timeout", 30)),
                    type="integer",
                    id="set-timeout",
                )
            with Horizontal(classes="settings-row"):
                yield Label(t("settings.max_depth_label"))
                yield Input(
                    value=str(self._settings.get("max_depth", 10)),
                    type="integer",
                    id="set-max-depth",
                )
            with Horizontal(classes="settings-row"):
                yield Label(t("settings.max_retries_label"))
                yield Input(
                    value=str(self._settings.get("max_retries", 2)),
                    type="integer",
                    id="set-max-retries",
                )
            with Horizontal(classes="settings-row"):
                yield Label(t("settings.no_headless_label"))
                yield Checkbox(
                    t("settings.no_headless_checkbox"),
                    value=bool(self._settings.get("no_headless", False)),
                    id="set-no-headless",
                )
            with Horizontal(classes="settings-row"):
                yield Label(t("settings.user_agent_label"))
                yield Input(
                    value=str(self._settings.get("user_agent", "")),
                    placeholder=t("settings.user_agent_placeholder"),
                    id="set-user-agent",
                )
            with Horizontal(classes="settings-row"):
                yield Label(t("settings.cookies_label"))
                yield Input(
                    value=str(self._settings.get("cookies", "")),
                    placeholder=t("settings.cookies_placeholder"),
                    id="set-cookies",
                )
            yield Static(t("settings.crawl_hint"), classes="settings-hint")

        with TabPane(t("settings.tab_network"), id="settings-tab-network"), VerticalScroll():
            with Horizontal(classes="settings-row"):
                yield Label(t("settings.proxy_url_label"))
                yield Input(
                    value=str(self._settings.get("proxy_url", "")),
                    placeholder="http://proxy.example.com:8080",
                    id="set-proxy-url",
                )
            yield Static(t("settings.proxy_hint"), classes="settings-hint")
            with Horizontal(classes="settings-row"):
                yield Label(t("settings.verify_tls_label"))
                yield Checkbox(
                    t("settings.verify_tls_checkbox"),
                    value=bool(self._settings.get("verify_tls", True)),
                    id="set-verify-tls",
                )
            yield Static(t("settings.verify_tls_hint"), classes="settings-hint")

        with TabPane(t("settings.tab_export"), id="settings-tab-export"), VerticalScroll():
            with Horizontal(classes="settings-row"):
                yield Label(t("settings.jira_format_label"))
                yield Select(
                    [
                        (t("settings.jira_format_markdown"), "markdown"),
                        (t("settings.jira_format_wiki"), "wiki"),
                    ],
                    value="wiki" if self._settings.get("jira_format") == "wiki" else "markdown",
                    allow_blank=False,
                    id="set-jira-format",
                )
            yield Static(t("settings.jira_format_hint"), classes="settings-hint")

    def collect_app_settings(self, settings: dict[str, object]) -> None:
        """Schreibt die Crawl-Optionen aus den Widgets ins Ergebnis-Dict."""
        settings["respect_robots"] = self.query_one("#set-robots", Checkbox).value
        settings["render"] = self.query_one("#set-playwright", Checkbox).value
        settings["show_preview"] = self.query_one("#set-preview", Checkbox).value
        settings["concurrency"] = self._int("#set-concurrency", 8)
        settings["rate_limit_enabled"] = self.query_one("#set-rate-on", Checkbox).value
        settings["rate_per_minute"] = int(self.query_one("#set-rate", Slider).value)
        settings["timeout"] = self._int("#set-timeout", 30)
        settings["max_depth"] = self._int("#set-max-depth", 10)
        settings["max_retries"] = self._int("#set-max-retries", 2, minimum=0)
        settings["no_headless"] = self.query_one("#set-no-headless", Checkbox).value
        settings["user_agent"] = self.query_one("#set-user-agent", Input).value.strip()
        settings["cookies"] = self.query_one("#set-cookies", Input).value.strip()
        settings["proxy_url"] = self.query_one("#set-proxy-url", Input).value.strip()
        settings["verify_tls"] = self.query_one("#set-verify-tls", Checkbox).value
        jira_format = self.query_one("#set-jira-format", Select).value
        settings["jira_format"] = jira_format if jira_format == "wiki" else "markdown"

    def storage_paths(self) -> list[tuple[str, Path]]:
        """Liefert die Persistenz-Pfade fuer den Speicherort-Tab."""
        paths: list[tuple[str, Path]] = [
            (t("settings.storage.config"), SETTINGS_FILE),
            (t("settings.storage.history"), History.HISTORY_FILE),
            (t("settings.storage.preview_cache"), PREVIEW_CACHE_DIR),
        ]
        # Nur auffuehren, wenn es sie gibt - sonst schickt der Tab den Anwender
        # zu einer Datei, die nie angelegt wurde.
        for key, name in (
            ("settings.storage.crash", CRASH_LOG_NAME),
            ("settings.storage.fault", "fault.log"),
        ):
            datei = SETTINGS_FILE.parent / name
            if datei.is_file():
                paths.append((t(key), datei))
        return paths

    @staticmethod
    def _clamp(value: object, default: int, lo: int, hi: int) -> int:
        """Begrenzt einen gespeicherten Wert auf den Bereich des Reglers."""
        try:
            return max(lo, min(hi, int(str(value))))
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _rate_label(per_minute: int) -> str:
        """Uebersetzt die Reglerstellung in Klartext (Zahl + Einordnung)."""
        if per_minute <= 30:
            step = t("settings.rate_step_gentle")
        elif per_minute <= 90:
            step = t("settings.rate_step_careful")
        elif per_minute <= 150:
            step = t("settings.rate_step_brisk")
        else:
            step = t("settings.rate_step_reckless")
        return t("settings.rate_value", count=per_minute, step=step)

    @on(Slider.Changed, "#set-rate")
    def _on_rate_changed(self, event: Slider.Changed) -> None:
        """Haelt die Beschriftung ueber dem Regler am aktuellen Wert."""
        self.query_one("#rate-value", Static).update(self._rate_label(int(event.slider.value)))

    @on(Checkbox.Changed, "#set-rate-on")
    def _on_rate_toggled(self, event: Checkbox.Changed) -> None:
        """Sperrt den Regler, solange nicht gedrosselt wird."""
        enabled = bool(event.value)
        self.query_one("#set-rate", Slider).disabled = not enabled
        self.query_one("#rate-value", Static).set_class(not enabled, "off")

    def _int(self, selector: str, default: int, minimum: int = 1) -> int:
        """Liest einen Integer-Wert aus einem Input-Feld (mit Fallback).

        Args:
            selector: CSS-Selektor des Input-Felds.
            default: Rueckgabewert bei ungueltiger Eingabe.
            minimum: Untere Schranke (z.B. 0 fuer Retries, 1 fuer Anzahl-Felder).
        """
        try:
            return max(minimum, int(self.query_one(selector, Input).value))
        except (ValueError, TypeError):
            return default
