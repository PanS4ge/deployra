"""Godzina użytkownika: strona pokazuje czas w strefie przeglądarki, nie kontenera panelu (tam zwykle UTC).

Przeglądarka wpisuje nazwę strefy do ciasteczka `dpl_tz`, middleware ustawia ją na czas żądania. Praca w tle
(harmonogramy, kopie) nie ma przeglądarki i liczy w czasie serwera.
"""

from __future__ import annotations

import re
from contextvars import ContextVar
from datetime import datetime, timezone, tzinfo
from functools import lru_cache
from typing import Any
from urllib.parse import unquote
from zoneinfo import ZoneInfo

COOKIE = "dpl_tz"
FOREVER = 4102444800.0  # rok 2100: dalsze terminy (np. 9999-12-31 z wg-easy) znaczą „nigdy”
current: ContextVar[tzinfo | None] = ContextVar("deployra_tz", default=None)


@lru_cache(maxsize=128)
def _zone(name: str) -> tzinfo | None:
    try:
        return ZoneInfo(name)
    except Exception:  # noqa: BLE001 — nieznana strefa albo brak bazy stref: zostaje czas serwera
        return None


def zone(cookie: str | None) -> tzinfo | None:
    name = unquote(cookie or "")
    return _zone(name) if re.fullmatch(r"[A-Za-z][A-Za-z0-9_+-]*(/[A-Za-z0-9_+-]+){0,2}", name) and len(name) < 64 else None


def local(ts: Any) -> datetime:
    """Znacznik czasu w strefie oglądającego (poza żądaniem — w strefie serwera)."""
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).astimezone(current.get())


def server_now() -> str:
    """Zegar harmonogramów (cron liczy w czasie serwera): „05:52 (UTC)”."""
    now = datetime.now().astimezone()
    return f"{now:%H:%M} ({now.tzname()})"
