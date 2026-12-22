"""Motywy panelu: wybór przy koncie, w zapasie ciasteczko (ekran logowania) i domyślny z ustawień. Kolory są w `static/css/cosmos.css`."""

from __future__ import annotations

from typing import Any

COOKIE = "dpl_theme"
DEFAULT = "cosmos"
# motyw → (kolor paska przeglądarki, dwa kolory próbki); „auto” wybiera jasny albo kosmos według systemu (skrypt w base.html)
THEMES: dict[str, tuple[str, str, str]] = {
    "auto": ("#080b1a", "#f7f8fd", "#7c3aed"),
    "cosmos": ("#080b1a", "#7c3aed", "#c026d3"),
    "ocean": ("#061525", "#0369a1", "#2dd4bf"),
    "forest": ("#07160f", "#047857", "#a3e635"),
    "sunset": ("#1a0a10", "#ea580c", "#be123c"),
    "graphite": ("#111317", "#475569", "#cbd5e1"),
    "light": ("#f7f8fd", "#ffffff", "#c4b5fd"),
}


def resolve(user: dict[str, Any] | None, cookie: str | None, default: str | None) -> str:
    return next((name for name in ((user or {}).get("theme"), cookie, default) if name in THEMES), DEFAULT)
