"""Macht Text fremder Websites fuer die Anzeige im Terminal ungefaehrlich.

URLs, Header, Linktexte und Fehlermeldungen stammen vom Server. Steuerzeichen darin
wuerden das Terminal steuern, eckige Klammern als Markup ausgewertet.
"""

from __future__ import annotations

import re

from ..i18n import t

# C0 ohne Tab und Zeilenumbruch, DEL und C1.
_STEUERZEICHEN = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")

# Jede Klammer, die ein Tag eroeffnen koennte. ``rich.markup.escape`` maskiert nur
# vollstaendige Tags, zwei Werte koennten sich sonst zu einem Tag ergaenzen.
_TAG_ANFANG = re.compile(r"(\\*)\[(?=[a-z#/@])")
_BACKSLASH_AM_ENDE = re.compile(r"(\\+)$")


class Markup(str):
    """Text, der bereits gepruefte Markup-Anweisungen enthaelt."""

    __slots__ = ()


def ohne_steuerzeichen(text: str) -> str:
    """Entfernt Steuerzeichen, Tab und Zeilenumbruch bleiben erhalten."""
    return _STEUERZEICHEN.sub("", text)


def als_markup(wert: object) -> Markup:
    """Maskiert einen Wert, damit er in Markup woertlich erscheint."""
    if isinstance(wert, Markup):
        return wert
    text = _TAG_ANFANG.sub(r"\1\1\\[", ohne_steuerzeichen(str(wert)))
    # Ein Backslash am Ende wuerde das folgende Tag der Vorlage maskieren.
    return Markup(_BACKSLASH_AM_ENDE.sub(r"\1\1", text))


def tm(key: str, **kwargs: object) -> str:
    """Wie ``t``, fuer Texte mit Markup: alle eingesetzten Werte werden maskiert.

    Args:
        key:
            Schluessel des Textes.
        **kwargs:
            Werte fuer die Platzhalter. ``Markup`` bleibt unveraendert.

    Returns:
        Der uebersetzte Text als Markup.
    """
    # Zahlen bleiben Zahlen, Vorlagen formatieren sie teils selbst ({speed:.1f}).
    return t(key, **{name: w if isinstance(w, int | float) else als_markup(w) for name, w in kwargs.items()})
