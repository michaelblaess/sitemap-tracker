"""Enter im Filterfeld merkt sich den Begriff."""

from __future__ import annotations

import asyncio

from textual.app import App, ComposeResult
from textual.widgets import Input
from textual_widgets import SearchHistoryDropdown

from sitemap_tracker.widgets.url_table import UrlTable


class TabellenApp(App[None]):
    def compose(self) -> ComposeResult:
        yield UrlTable()


def test_enter_merkt_sich_den_filter() -> None:
    async def lauf() -> list[str]:
        app = TabellenApp()
        async with app.run_test() as pilot:
            feld = app.query_one("#filter-bar", Input)
            feld.focus()
            for begriff in ("alpha", "beta", "alpha"):
                feld.value = begriff
                await pilot.press("enter")
                await pilot.pause()
            feld.value = ""
            await pilot.pause()
            return app.query_one(SearchHistoryDropdown).visible_entries

    assert asyncio.run(lauf()) == ["alpha", "beta"]
