"""Fehlerbericht-Generator - Erzeugt JSON-Reports und JIRA-Tabellen fuer Dead Links."""

from __future__ import annotations

import json
import re
from datetime import datetime
from urllib.parse import quote

from ..i18n import t
from ..models.crawl_result import CrawlResult, CrawlStats, PageStatus
from ..models.text_safety import ohne_steuerzeichen

# Zeichen, die in URLs stehen bleiben. Klammern und Pipes beenden Links und Zellen.
_URL_ZEICHEN = "/:?#@&=%+,;~$'*-._"


class Reporter:
    """Erzeugt Fehlerberichte aus Crawl-Ergebnissen.

    Der Report enthaelt alle URLs mit HTTP-Fehler (4xx/5xx),
    Timeouts und sonstigen Fehlern, inklusive der Seiten
    die auf die fehlerhafte URL verlinken.
    """

    @staticmethod
    def save_error_report(
        results: list[CrawlResult],
        stats: CrawlStats,
        start_url: str,
        output_path: str,
    ) -> str:
        """Erzeugt und speichert einen JSON-Fehlerbericht.

        Args:
            results: Alle Crawl-Ergebnisse.
            stats: Crawl-Statistiken.
            start_url: Start-URL des Crawls.
            output_path: Pfad fuer die JSON-Datei.

        Returns:
            Pfad der geschriebenen Datei.
        """
        errors = [r for r in results if r.http_status_code >= 400 or r.status in (PageStatus.ERROR, PageStatus.TIMEOUT)]

        report = {
            "generated_at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
            "start_url": start_url,
            "summary": {
                "total_crawled": stats.total_crawled,
                "total_discovered": stats.total_discovered,
                "total_errors": stats.total_errors,
                "total_2xx": stats.total_2xx,
                "total_3xx": stats.total_3xx,
                "total_4xx": stats.total_4xx,
                "total_5xx": stats.total_5xx,
                "duration": stats.duration_display,
            },
            "dead_links": [
                {
                    "url": r.url,
                    "http_status": r.http_status_code,
                    "status": r.status.value,
                    "error_message": r.error_message,
                    "referring_pages": r.referring_pages,
                }
                for r in errors
            ],
        }

        with open(output_path, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2, ensure_ascii=False)

        return output_path

    @staticmethod
    def save_forms_report(
        results: list[CrawlResult],
        start_url: str,
        output_path: str,
    ) -> str:
        """Erzeugt und speichert einen JSON-Report aller Seiten mit Formularen.

        Filtert nur Seiten mit has_form == True und HTTP 200.

        Args:
            results: Alle Crawl-Ergebnisse.
            start_url: Start-URL des Crawls.
            output_path: Pfad fuer die JSON-Datei.

        Returns:
            Pfad der geschriebenen Datei.
        """
        form_urls = [r.url for r in results if r.has_form and r.http_status_code == 200]

        report = {
            "urls": sorted(form_urls),
        }

        with open(output_path, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2, ensure_ascii=False)

        return output_path

    @staticmethod
    def generate_jira_table(results: list[CrawlResult], start_url: str, fmt: str = "markdown") -> str:
        """Erzeugt eine JIRA-Tabelle mit allen Fehler-URLs.

        Filtert nur URLs mit HTTP 4xx/5xx, ERROR oder TIMEOUT Status und
        formatiert sie mit verweisenden Seiten. fmt="markdown" erzeugt eine
        GitHub-Flavored-Markdown-Tabelle fuer Jira Cloud (wird beim Einfuegen
        automatisch in eine ADF-Tabelle konvertiert - das alte Wiki Markup
        versteht der Cloud-Editor nicht mehr). fmt="wiki" erzeugt das
        klassische Wiki Markup fuer Jira Server/Data Center.

        Args:
            results: Alle Crawl-Ergebnisse.
            start_url: Start-URL des Crawls.
            fmt: "markdown" (Default, Jira Cloud) oder "wiki" (Server/DC).

        Returns:
            JIRA-Tabellen-String fuer die Zwischenablage (leer, wenn keine Fehler).
        """
        errors = [r for r in results if r.http_status_code >= 400 or r.status in (PageStatus.ERROR, PageStatus.TIMEOUT)]

        if not errors:
            return ""

        if fmt.lower() == "wiki":
            return Reporter._jira_table_wiki(errors)
        return Reporter._jira_table_markdown(errors)

    @staticmethod
    def _jira_table_wiki(errors: list[CrawlResult]) -> str:
        """Baut die klassische Wiki-Markup-Tabelle (Jira Server/DC)."""
        lines = [t("jira.header")]
        for r in errors:
            http_code = str(r.http_status_code) if r.http_status_code else "-"
            status = r.status.value

            if r.referring_pages:
                refs = []
                for ref in r.referring_pages:
                    link_text = Reporter._wiki_text(ref.get("link_text", "").strip())
                    ref_url = Reporter._wiki_url(ref.get("url", ""))
                    if link_text:
                        # Linktext + URL getrennt (kein [text|url] Format,
                        # da Pipe in JIRA-Tabellenzellen als Zellseparator
                        # interpretiert wird und Links bricht)
                        refs.append(f'"{link_text}" [{ref_url}]')
                    else:
                        # Kein Linktext: nur URL als klickbaren Link
                        refs.append(f"[{ref_url}]")
                referring = " \\\\ ".join(refs)
            else:
                referring = "-"

            # URL in erster Spalte als klickbaren JIRA-Link formatieren
            lines.append(f"|[{Reporter._wiki_url(r.url)}]|{http_code}|{status}|{referring}|")

        return "\n".join(lines)

    @staticmethod
    def _jira_table_markdown(errors: list[CrawlResult]) -> str:
        """Baut die GFM-Markdown-Tabelle (Jira Cloud, Paste-Konvertierung)."""
        # Spaltentitel aus dem uebersetzten Wiki-Header ableiten (mehrsprachig,
        # ohne zweiten i18n-Key): "||A||B||" -> ["A", "B"].
        titles = [c for c in t("jira.header").split("||") if c]
        lines = [
            f"| {' | '.join(titles)} |",
            f"| {' | '.join('---' for _ in titles)} |",
        ]
        for r in errors:
            http_code = str(r.http_status_code) if r.http_status_code else "-"
            status = r.status.value

            if r.referring_pages:
                refs = []
                for ref in r.referring_pages:
                    link_text = ref.get("link_text", "").strip()
                    ref_url = ref.get("url", "")
                    if link_text:
                        refs.append(f"[{Reporter._md_linktext(link_text)}]({Reporter._md_url(ref_url)})")
                    else:
                        refs.append(Reporter._md_cell(ref_url))
                referring = "<br>".join(refs)
            else:
                referring = "-"

            cells = [Reporter._md_cell(r.url), http_code, status, referring]
            lines.append(f"| {' | '.join(cells)} |")

        return "\n".join(lines)

    @staticmethod
    def _wiki_text(text: str) -> str:
        """Maskiert Fremdtext fuer Jira-Wiki-Markup (Links, Bilder, Makros, Zellen)."""
        einzeilig = " ".join(ohne_steuerzeichen(text).split())
        return re.sub(r"([\\\[\]{}|!])", r"\\\1", einzeilig)

    @staticmethod
    def _wiki_url(url: str) -> str:
        """Kodiert Zeichen, die einen Jira-Link oder die Tabellenzelle beenden."""
        return quote(ohne_steuerzeichen(url), safe=_URL_ZEICHEN + "()")

    @staticmethod
    def _md_url(url: str) -> str:
        """Kodiert Zeichen, die einen Markdown-Link beenden."""
        return quote(ohne_steuerzeichen(url), safe=_URL_ZEICHEN)

    @staticmethod
    def _md_linktext(text: str) -> str:
        """Maskiert Fremdtext, damit er im Markdown-Linktext nichts ausloest."""
        einzeilig = " ".join(ohne_steuerzeichen(text).split())
        return re.sub(r"([\\\[\]<>`|!*_])", r"\\\1", einzeilig)

    @staticmethod
    def _md_cell(text: str) -> str:
        """Escapt Pipe und Zeilenumbrueche fuer eine Markdown-Tabellenzelle."""
        return text.replace("|", "\\|").replace("\r", "").replace("\n", "<br>")
