"""Start als Top-Level-Skript, so wie Nuitka ``__main__.py`` kompiliert."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import sitemap_tracker


def test_main_startet_ohne_elternpaket(tmp_path: Path) -> None:
    """Relative Imports in ``__main__.py`` braechen das fertige Paket beim Start ab."""
    skript = Path(sitemap_tracker.__file__).parent / "__main__.py"
    umgebung = {**os.environ, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path), "PYTHONIOENCODING": "utf-8"}

    ergebnis = subprocess.run(
        [sys.executable, str(skript), "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=umgebung,
        timeout=60,
        check=False,
    )

    assert ergebnis.returncode == 0, ergebnis.stderr
    assert sitemap_tracker.__version__ in ergebnis.stdout
