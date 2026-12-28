"""Gemeinsame URL-Helfer (Normalisierung, Domain-Vergleich).

Liegt in ``models/``, damit sowohl der Writer (models) als auch der Crawler
(services) ohne Schichtverletzung darauf zugreifen koennen.
"""

from __future__ import annotations

from urllib.parse import quote, unquote, urlparse, urlunparse


def ist_web_url(url: str) -> bool:
    """Prueft, ob eine Adresse aus fremdem Inhalt abgerufen werden darf.

    Args:
        url:
            Die Adresse, z.B. aus einer Sitemap oder einem Link.

    Returns:
        True bei http(s) mit Hostname. False bei anderen Schemata, ungueltigen
        Adressen und eingebetteten Zugangsdaten (``https://name@host/``).
    """
    try:
        parsed = urlparse(url)
        _ = parsed.port  # wirft bei ungueltigem Port
    except ValueError:
        return False
    return parsed.scheme in ("http", "https") and bool(parsed.hostname) and "@" not in parsed.netloc


def _nur_host(netloc: str) -> str:
    """Entfernt Zugangsdaten und Port. Der Host steht hinter dem letzten ``@``."""
    rest = netloc.lower().rpartition("@")[2]
    return rest.partition("]")[0] + "]" if rest.startswith("[") else rest.split(":")[0]


def normalize_url(url: str) -> str:
    """Normalisiert eine URL fuer Deduplizierung.

    Normalisierungsschritte:
    - Scheme und Domain lowercase
    - Percent-Encoding vereinheitlichen (dekodieren und einheitlich
      re-enkodieren, damit z.B. ``gesch%C3%A4ftskunden`` und
      ``bereich-b`` als gleich erkannt werden)
    - Leerer Pfad wird zu ``/``
    - Fragment entfernen

    Der Pfad wird NICHT lowercased - Server-Pfade sind case-sensitiv
    (``/Produkte`` und ``/produkte`` koennen verschiedene Seiten sein).

    Args:
        url:
            Die zu normalisierende URL.

    Returns:
        Normalisierte URL.
    """
    parsed = urlparse(url)

    scheme = parsed.scheme.lower()
    netloc = parsed.netloc.lower()

    path = unquote(parsed.path)
    path = quote(path, safe="/:@!$&'*+,;=-._~")
    if not path:
        path = "/"

    query = unquote(parsed.query)
    query = quote(query, safe="/:@!$&'*+,;=-._~?=")
    params = quote(unquote(parsed.params), safe="/:@!$&'*+,;=-._~")

    return urlunparse((scheme, netloc, path, params, query, ""))


def same_host(host_a: str, host_b: str) -> bool:
    """Prueft ob zwei Hosts identisch sind (case-insensitiv, ohne Port).

    Bewusst KEIN registrierbarer-Domain-Vergleich (eTLD+1): eine ``sitemap.xml``
    darf laut Standard nur URLs DESSELBEN Hosts enthalten. Schwester-Subdomains
    wie ``www.kunde.example`` oder ``www.shop.kunde.example`` gehoeren NICHT in die
    Sitemap von ``www.blog.kunde.example`` - Suchmaschinen verwerfen cross-host
    Eintraege.

    Args:
        host_a:
            Erster Hostname (ggf. mit Port).
        host_b:
            Zweiter Hostname (ggf. mit Port).

    Returns:
        True wenn beide denselben Host bezeichnen, sonst False.
    """
    norm_a = _nur_host(host_a)
    return bool(norm_a) and norm_a == _nur_host(host_b)


# Praefixe, die KEINE eigene Umgebung bezeichnen: "www.kunde.example" und
# "kunde.example" sind dasselbe Produktivsystem, nur anders geschrieben. Ein
# solcher Link ist voellig normal und darf nicht als Fund gemeldet werden.
NEUTRALE_PRAEFIXE = ("www.",)

# Praefixe, die eine ANDERE Umgebung bezeichnen. Zeigt ein Produktivlink
# hierhin, hat jemand einen Link aus der Testumgebung uebernommen und
# vergessen ihn anzupassen - das ist der eigentliche Fund.
UMGEBUNGS_PRAEFIXE = (
    "test.",
    "dev.",
    "stage.",
    "staging.",
    "qa.",
    "int.",
    "preview.",
    "prod.",
    "produktion.",
    "live.",
)

# Alle Praefixe, die bei der ZUORDNUNG zur Site ignoriert werden.
_ALLE_PRAEFIXE = NEUTRALE_PRAEFIXE + UMGEBUNGS_PRAEFIXE


def umgebung_von(host: str) -> str:
    """Liefert die Umgebungs-Kennung eines Hosts.

    ``www.kunde.example`` und ``kunde.example`` ergeben beide ``""`` - dieselbe
    Umgebung. ``test.kunde.example`` ergibt ``test``.

    Args:
        host:
            Der Hostname, ggf. mit Port.

    Returns:
        Das Umgebungs-Praefix ohne Punkt, oder ``""`` fuer das Standardsystem.
    """
    rein = _nur_host(host)
    for praefix in UMGEBUNGS_PRAEFIXE:
        if rein.startswith(praefix):
            return praefix.rstrip(".")
    return ""


def ohne_umgebungspraefix(host: str) -> str:
    """Entfernt ein fuehrendes Umgebungs-Praefix von einem Hostnamen.

    Dient NICHT dem Sitemap-Scope - dort gilt weiterhin der exakte
    Host-Vergleich in ``same_host``. Gedacht ist das fuer die Zuordnung von
    Datei-Links, die mal mit und mal ohne ``www.`` bzw. mit einem vergessenen
    ``test.`` verlinkt sind.

    Args:
        host:
            Der Hostname, ggf. mit Port.

    Returns:
        Der Host in Kleinschreibung, ohne Port und ohne bekanntes Praefix.
    """
    rein = _nur_host(host)
    for praefix in _ALLE_PRAEFIXE:
        if rein.startswith(praefix):
            return rein[len(praefix) :]
    return rein
