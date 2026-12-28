"""Modal-Dialog, der den HTML-Quellcode einer verweisenden Seite zeigt.

Rendert das HTML ueber Rich's ``Syntax`` (Pygments) mit Zeilennummern und
hervorgehobener Fundstelle. Read-only — bewusst nicht editierbar; die
TextArea-Loesung scheiterte am tree-sitter-html-Build, der nicht
standardmaessig in Textual mitkommt.
"""

from __future__ import annotations

import contextlib
import re
import webbrowser
from pathlib import Path
from urllib.parse import urlparse

from rich.console import Group, RenderableType
from rich.syntax import Syntax
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, ScrollableContainer, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Static

from ..i18n import t
from ..models.text_safety import ohne_steuerzeichen
from ..models.url_utils import ist_web_url

# Laengste angezeigte Zeile. Der Puffer der Anzeige ist Zeilenzahl mal Zeilenlaenge.
_MAX_ZEILE = 2_000


class SourceViewScreen(ModalScreen[None]):
    """Zeigt das HTML einer verweisenden Seite + scrollt zum Link-Treffer."""

    DEFAULT_CSS = """
    SourceViewScreen {
        align: center middle;
    }
    SourceViewScreen > Vertical {
        width: 95%;
        height: 90%;
        background: $surface;
        border: thick $accent;
        padding: 1 2;
    }
    SourceViewScreen #source-title {
        height: 3;
        content-align: center middle;
        text-style: bold;
        background: $accent;
        color: auto;
        margin-bottom: 1;
    }
    SourceViewScreen #source-info {
        height: auto;
        padding: 0 1;
        color: $text-muted;
        margin-bottom: 1;
    }
    SourceViewScreen #src-scroll {
        height: 1fr;
        border: solid $surface-lighten-2;
        overflow-x: auto;
        overflow-y: auto;
    }
    SourceViewScreen #src-content {
        height: auto;
        /* Breite wird in on_mount auf max(zeile-laenge) gesetzt,
         * damit der ScrollableContainer horizontal scrollen kann. */
        width: auto;
        padding: 0 1;
    }
    SourceViewScreen #button-row {
        height: 3;
        align: center middle;
        margin-top: 1;
    }
    SourceViewScreen #button-row Button {
        margin: 0 1;
    }
    """

    BINDINGS = [Binding("escape", "close", "Schliessen")]

    def __init__(
        self,
        *,
        html: str,
        line: int,
        source_url: str,
        target_url: str,
        column: int = 0,
        length: int = 0,
    ) -> None:
        super().__init__()
        self._html = html
        self._zeilen = self._anzeige_zeilen(html, line, column)
        self._line = line
        self._column = column
        self._length = length
        self._source_url = source_url
        self._target_url = target_url

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static(t("source_view.title"), id="source-title")
            info = f"{t('source_view.source')}: {self._source_url}\n{t('source_view.target')}: {self._target_url}"
            if self._line > 0:
                info += f"\n{t('source_view.found_line', line=self._line)}"
            else:
                info += f"\n{t('source_view.not_found')}"
            yield Static(ohne_steuerzeichen(info), id="source-info", markup=False)
            with ScrollableContainer(id="src-scroll"):
                yield Static(self._build_syntax(), id="src-content")
            with Horizontal(id="button-row"):
                yield Button(t("source_view.close"), variant="primary", id="close")
                yield Button(t("source_view.open_browser"), id="open-browser")
                yield Button(t("source_view.copy_match"), id="copy-match")
                yield Button(t("source_view.save_html"), id="save-html")

    # Theme + Highlight-Farbe — github-dark als Basis, ein warmer
    # Gold-Ton (#3a2f00) fuer die Treffer-Zeile, deutlich abgesetzt
    # vom Theme-Background.
    _THEME = "github-dark"
    _HIGHLIGHT_BG = "#3a2f00"

    @staticmethod
    def _anzeige_zeilen(html: str, line: int, column: int) -> list[str]:
        """Bereitet den Quelltext fuer die Anzeige auf.

        Steuerzeichen entfallen. Ueberlange Zeilen (minifiziertes HTML) werden auf
        einen Ausschnitt gekuerzt, in der Trefferzeile auf den um die Fundstelle.

        Args:
            html:
                Der Quelltext der Seite.
            line:
                Zeile des Treffers (1-basiert, 0 = keiner).
            column:
                Spalte des Treffers (1-basiert).

        Returns:
            Die anzuzeigenden Zeilen, Anzahl wie im Original.
        """
        zeilen: list[str] = []
        for nummer, zeile in enumerate(html.split("\n"), start=1):
            if len(zeile) > _MAX_ZEILE:
                von = max(0, column - _MAX_ZEILE // 4) if nummer == line else 0
                bis = von + _MAX_ZEILE
                zeile = f"{'... ' if von else ''}{zeile[von:bis]}{' ...' if bis < len(zeile) else ''}"
            zeilen.append(ohne_steuerzeichen(zeile))
        return zeilen

    def _build_syntax(self) -> RenderableType:
        """Baut die Code-Anzeige mit Pygments-Highlight + sichtbarer Fundstelle.

        Rich's ``highlight_lines`` zeichnet nur einen schmalen ``>``-Marker
        am linken Rand — kein vollflaechiges Background-Highlight. Daher
        rendern wir die Treffer-Zeile in einem eigenen ``Syntax``-Block mit
        explizitem ``background_color``, eingebettet zwischen den ``Syntax``-
        Bloecken fuer Code davor und danach. ``start_line=`` haelt die
        Zeilennummerierung durchgaengig.
        """
        lines = self._zeilen
        if self._line <= 0:
            return Syntax(
                "\n".join(lines),
                "html",
                line_numbers=True,
                theme=self._THEME,
                word_wrap=False,
                indent_guides=False,
            )
        idx = self._line - 1
        if idx >= len(lines):
            return Syntax(
                "\n".join(lines),
                "html",
                line_numbers=True,
                theme=self._THEME,
                word_wrap=False,
                indent_guides=False,
            )
        before = "\n".join(lines[:idx])
        target = lines[idx]
        after = "\n".join(lines[idx + 1 :])
        blocks: list[RenderableType] = []
        if before:
            blocks.append(
                Syntax(
                    before,
                    "html",
                    line_numbers=True,
                    theme=self._THEME,
                    word_wrap=False,
                    indent_guides=False,
                    start_line=1,
                )
            )
        blocks.append(
            Syntax(
                target,
                "html",
                line_numbers=True,
                theme=self._THEME,
                word_wrap=False,
                indent_guides=False,
                start_line=self._line,
                background_color=self._HIGHLIGHT_BG,
            )
        )
        if after:
            blocks.append(
                Syntax(
                    after,
                    "html",
                    line_numbers=True,
                    theme=self._THEME,
                    word_wrap=False,
                    indent_guides=False,
                    start_line=self._line + 1,
                )
            )
        return Group(*blocks)

    def on_mount(self) -> None:
        # Breite des Code-Static auf die laengste HTML-Zeile setzen — sonst
        # bleibt das Static auf der Container-Breite haengen und der
        # ScrollableContainer hat horizontal nichts zum Scrollen. ``Syntax``
        # wickelt ohne word_wrap nicht um, also brauchen wir die echte
        # Breite hier sichtbar.
        self.call_after_refresh(self._size_and_scroll)

    def _size_and_scroll(self) -> None:
        """Setzt die Static-Breite + scrollt zum Treffer (in dieser Reihenfolge)."""
        with contextlib.suppress(Exception):
            static = self.query_one("#src-content", Static)
            # +7 fuer Zeilennummer-Gutter (Pygments: 4 Stellen + Padding) +
            # 2 Padding der ScrollableContainer.
            max_chars = max((len(line) for line in self._zeilen), default=80)
            static.styles.width = max_chars + 8
        if self._line > 0:
            self.call_after_refresh(self._scroll_to_match)

    def _scroll_to_match(self) -> None:
        """Scrollt so, dass die Treffer-Zeile zentriert sichtbar wird."""
        with contextlib.suppress(Exception):
            scroll = self.query_one("#src-scroll", ScrollableContainer)
            target_y = max(0, self._line - 5)
            scroll.scroll_to(y=target_y, animate=False)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        bid = event.button.id
        if bid == "close":
            self.dismiss(None)
        elif bid == "open-browser":
            self._open_in_browser()
        elif bid == "copy-match":
            self._copy_match_to_clipboard()
        elif bid == "save-html":
            self._save_html_to_disk()

    def action_close(self) -> None:
        self.dismiss(None)

    # --- Aktionen ---------------------------------------------------------

    def _open_in_browser(self) -> None:
        """Oeffnet die Quell-URL im Standard-Browser."""
        if not ist_web_url(self._source_url):
            return
        with contextlib.suppress(Exception):
            webbrowser.open(self._source_url)
        self.app.notify(t("source_view.browser_opened"), severity="information", timeout=2)

    def _copy_match_to_clipboard(self) -> None:
        """Kopiert die Treffer-Zeile (plus ±3 Zeilen Kontext) in die Zwischenablage.

        Format: kurzer Header mit Quelle und defektem Link, dann der
        Code-Block mit der Treffer-Zeile mit ``>>`` markiert. Bereit zum
        Pasten in ein Issue oder eine Mail.
        """
        lines = self._html.split("\n")
        if self._line <= 0 or self._line > len(lines):
            text = (
                f"Quelle: {self._source_url}\nDefekter Link: {self._target_url}\n(Link nicht direkt im HTML gefunden)\n"
            )
        else:
            idx = self._line - 1
            start = max(0, idx - 3)
            end = min(len(lines), idx + 4)
            snippet_lines: list[str] = []
            for i in range(start, end):
                marker = ">> " if i == idx else "   "
                snippet_lines.append(f"{marker}{i + 1:>5} | {lines[i]}")
            text = (
                f"Quelle: {self._source_url}\n"
                f"Defekter Link: {self._target_url}\n"
                f"Zeile {self._line}:\n\n" + "\n".join(snippet_lines) + "\n"
            )
        self.app.copy_to_clipboard(text)
        self.app.notify(t("source_view.match_copied"), severity="information", timeout=2)

    def _save_html_to_disk(self) -> None:
        """Speichert das vollstaendige HTML als Datei im aktuellen Verzeichnis."""
        parsed = urlparse(self._source_url)
        host = parsed.hostname or "source"
        slug = re.sub(r"[^a-zA-Z0-9._-]+", "_", parsed.path).strip("_") or "index"
        filename = f"quelle_{host}_{slug}.html"
        path = Path.cwd() / filename
        try:
            path.write_text(self._html, encoding="utf-8")
        except OSError as exc:
            self.app.notify(t("source_view.save_failed", error=str(exc)), severity="error")
            return
        self.app.notify(t("source_view.html_saved", path=str(path)), severity="information", timeout=4)
