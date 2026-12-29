"""robots.txt Parser - Prueft ob URLs gecrawlt werden duerfen."""

from __future__ import annotations

from urllib.parse import urlparse, urlunparse

from .http_client import MAX_ROBOTS_BYTES, erstelle_client, hole
from .url_utils import ist_web_url


class RobotsMuster:
    """Ein robots-Pfadmuster nach RFC 9309.

    Der Standard kennt zwei Sonderzeichen: `*` fuer eine beliebige Zeichenfolge und
    `$` am Ende fuer "Pfad endet hier". Ohne diese Behandlung greifen reale Regeln
    nie - z.B. `Disallow: /*CR-Dokumentation.pdf$` von spiegel.de, weil kein Pfad
    buchstaeblich mit `/*CR-` beginnt.

    Bewusst ohne Regex: viele `*` in einem Muster wuerden dort exponentiell viele
    Wege durchprobieren und die Anwendung einfrieren.
    """

    def __init__(self, muster: str) -> None:
        self._am_ende = muster.endswith("$")
        self._anfang, *self._teile = (muster[:-1] if self._am_ende else muster).split("*")

    def passt(self, pfad: str) -> bool:
        """Prueft, ob das Muster ab dem Pfadanfang passt.

        Args:
            pfad:
                Pfad samt Query.

        Returns:
            True bei einem Treffer.
        """
        if not pfad.startswith(self._anfang):
            return False
        if not self._teile:
            return not self._am_ende or pfad == self._anfang
        position = len(self._anfang)
        for teil in self._teile[:-1]:
            fund = pfad.find(teil, position)
            if fund < 0:
                return False
            position = fund + len(teil)
        letzter = self._teile[-1]
        if self._am_ende:
            return len(pfad) - len(letzter) >= position and pfad.endswith(letzter)
        return pfad.find(letzter, position) >= 0


class RobotsChecker:
    """Laedt und parst robots.txt fuer eine Domain.

    Unterstuetzt Disallow/Allow-Regeln (inkl. `*`/`$`) und Sitemap-Eintraege.
    """

    def __init__(self) -> None:
        # (Musterlaenge, Muster, erlaubt) - die Laenge entscheidet,
        # welche Regel bei mehreren Treffern gewinnt (spezifischste zuerst).
        self._rules: list[tuple[int, RobotsMuster, bool]] = []
        self._sitemaps: list[str] = []
        self._loaded = False

    async def load(
        self,
        base_url: str,
        cookies: list[dict[str, str]] | None = None,
        proxy: str = "",
        verify_tls: bool = True,
    ) -> None:
        """Laedt robots.txt von der angegebenen Domain.

        Args:
            base_url: Basis-URL der Website.
            cookies: Optionale Cookies.
            proxy: Optionale Proxy-URL (Corporate-Proxy/Zscaler).
            verify_tls: Zertifikate pruefen.
        """
        parsed = urlparse(base_url)
        robots_url = urlunparse((parsed.scheme, parsed.netloc, "/robots.txt", "", "", ""))

        try:
            async with erstelle_client(
                base_url, cookies=cookies, timeout=10.0, proxy=proxy, verify_tls=verify_tls
            ) as client:
                antwort = await hole(client, robots_url, MAX_ROBOTS_BYTES)
                if antwort.response.status_code == 200:
                    self._parse(antwort.text)
                    self._loaded = True
        except Exception:
            # robots.txt nicht erreichbar - alles erlaubt
            self._loaded = True

    def _parse(self, text: str) -> None:
        """Parst den robots.txt Inhalt.

        Beruecksichtigt nur den User-agent: * Block.

        Args:
            text: Inhalt der robots.txt.
        """
        in_wildcard_block = False
        in_specific_block = False

        for line in text.splitlines():
            line = line.strip()

            # Kommentare entfernen
            if "#" in line:
                line = line[: line.index("#")].strip()
            if not line:
                continue

            lower = line.lower()

            # User-agent Zeilen
            if lower.startswith("user-agent:"):
                agent = line[len("user-agent:") :].strip()
                if agent == "*":
                    in_wildcard_block = True
                    in_specific_block = False
                else:
                    in_wildcard_block = False
                    in_specific_block = True
                continue

            # Nur Wildcard-Block verarbeiten
            if not in_wildcard_block or in_specific_block:
                # Sitemap-Eintraege sind global
                if lower.startswith("sitemap:"):
                    url = line[len("sitemap:") :].strip()
                    if ist_web_url(url):
                        self._sitemaps.append(url)
                continue

            # Disallow/Allow Regeln
            if lower.startswith("disallow:"):
                path = line[len("disallow:") :].strip()
                if path:  # "Disallow:" ohne Pfad heisst: alles erlaubt
                    self._rules.append((len(path), RobotsMuster(path), False))
            elif lower.startswith("allow:"):
                path = line[len("allow:") :].strip()
                if path:
                    self._rules.append((len(path), RobotsMuster(path), True))
            elif lower.startswith("sitemap:"):
                url = line[len("sitemap:") :].strip()
                if ist_web_url(url):
                    self._sitemaps.append(url)

    def is_allowed(self, url: str) -> bool:
        """Prueft ob eine URL gecrawlt werden darf.

        Bei mehreren passenden Regeln gewinnt die laengste (spezifischste); bei
        gleicher Laenge gewinnt Allow - so schreibt es RFC 9309 vor.

        Args:
            url: Die zu pruefende URL.

        Returns:
            True wenn die URL laut robots.txt erlaubt ist.
        """
        if not self._rules:
            return True

        parsed = urlparse(url)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        best_length = -1
        allowed = True
        for length, pattern, rule_allows in self._rules:
            if not pattern.passt(path):
                continue
            if length > best_length or (length == best_length and rule_allows):
                best_length = length
                allowed = rule_allows
        return allowed

    @property
    def sitemaps(self) -> list[str]:
        """Gibt die in robots.txt gefundenen Sitemap-URLs zurueck."""
        return self._sitemaps

    @property
    def is_loaded(self) -> bool:
        """Gibt zurueck ob robots.txt geladen wurde."""
        return self._loaded
