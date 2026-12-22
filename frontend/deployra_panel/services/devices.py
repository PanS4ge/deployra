"""Nagłówek User-Agent → krótka nazwa urządzenia do listy sesji („Chrome · Android”)."""

from __future__ import annotations

import re

# kolejność ma znaczenie: Edge i Opera podają się też za Chrome, a Chrome za Safari
BROWSERS = [("Edg", "Edge"), ("OPR/", "Opera"), ("SamsungBrowser", "Samsung Internet"), ("Vivaldi", "Vivaldi"), ("Firefox", "Firefox"), ("FxiOS", "Firefox"),
            ("CriOS", "Chrome"), ("Chrome", "Chrome"), ("Safari", "Safari"), ("curl", "curl"), ("python", "Python")]  # fmt: skip
SYSTEMS = [("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"), ("Windows", "Windows"), ("CrOS", "ChromeOS"), ("Mac OS X", "macOS"), ("Linux", "Linux")]


def describe(agent: str | None) -> tuple[str, str]:
    """(nazwa, ikona); nieznany nagłówek pokazujemy skrócony."""
    text = agent or ""
    browser = next((name for mark, name in BROWSERS if mark in text), "")
    system = next((name for mark, name in SYSTEMS if mark in text), "")
    icon = "phone" if system in ("iPhone", "Android") else "tablet" if system == "iPad" else "laptop" if system else "question-circle"
    name = " · ".join(part for part in (browser, system) if part)
    return name or re.sub(r"\s+", " ", text)[:60] or "—", icon
