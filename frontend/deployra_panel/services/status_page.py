"""Publiczna strona statusu: wybrane monitory pod trudnym do zgadnięcia adresem, bez logowania.

Widać tylko nazwę nadaną przez administratora, stan i historię. Komunikaty błędów, adresy, porty i nazwy węzłów zostają w panelu.
"""

from __future__ import annotations

import hmac
import secrets
import time
from typing import Any

from . import uptime

KEY = "status_page"
DAYS = 30
CACHE_S = 20
_cache: dict[str, tuple[float, dict[str, Any]]] = {}


def config(panel: Any) -> dict[str, Any]:
    """{token, title, monitors: {id monitora: nazwa na stronie}}; bez tokenu strona jest wyłączona."""
    stored = panel.db.setting(KEY) or {}
    return {"token": stored.get("token") or "", "title": stored.get("title") or "", "monitors": {int(k): v for k, v in (stored.get("monitors") or {}).items()}}


def save(panel: Any, title: str, monitors: dict[int, str], *, new_link: bool = False) -> dict[str, Any]:
    known = {row["id"]: row["name"] for row in panel.db.fetchall("SELECT id, name FROM monitors")}
    chosen = {mid: (" ".join(name.split())[:80] or known[mid]) for mid, name in monitors.items() if mid in known}
    token = config(panel)["token"]
    if not token or new_link:
        token = secrets.token_urlsafe(12)
    panel.db.set_setting(KEY, {"token": token, "title": " ".join(title.split())[:80], "monitors": {str(k): v for k, v in chosen.items()}})
    _cache.clear()
    return config(panel)


def disable(panel: Any) -> None:
    """Stary link przestaje działać na zawsze: ponowne włączenie tworzy nowy."""
    panel.db.set_setting(KEY, {**(panel.db.setting(KEY) or {}), "token": ""})
    _cache.clear()


def _days(panel: Any, monitor_id: int) -> list[dict[str, Any]]:
    """Ostatnie 30 dni: {ts, uptime}, gdzie None = brak pomiarów."""
    today = int(time.time() // 86400)
    sums: dict[int, list[int]] = {}
    for row in panel.db.fetchall("SELECT hour, checks, ups FROM monitor_hourly WHERE monitor_id = ? AND hour >= ?", [monitor_id, (today - DAYS + 1) * 24]):
        day = sums.setdefault(int(row["hour"]) // 24, [0, 0])
        day[0] += row["checks"] or 0
        day[1] += row["ups"] or 0
    return [{"ts": day * 86400 + 43200, "uptime": round(100 * sums[day][1] / sums[day][0], 2) if sums.get(day, [0])[0] else None}
            for day in range(today - DAYS + 1, today + 1)]  # fmt: skip


def view(panel: Any, token: str) -> dict[str, Any] | None:
    """Dane strony albo None, gdy link jest zły lub strona wyłączona. Wynik z pamięci przez 20 s, bo adres jest publiczny."""
    conf = config(panel)
    if not conf["token"] or not hmac.compare_digest(conf["token"].encode(), token.encode()):
        return None
    cached = _cache.get(conf["token"])
    if cached and time.time() - cached[0] < CACHE_S:
        return cached[1]
    items = []
    for row in panel.db.fetchall("SELECT * FROM monitors WHERE enabled = 1 ORDER BY name"):
        if row["id"] in conf["monitors"]:
            items.append({"name": conf["monitors"][row["id"]], "status": row["status"], "since": row.get("last_change"),
                          "uptime": uptime._uptime(panel, row["id"], DAYS * 86400), "days": _days(panel, row["id"])})  # fmt: skip
    down = sum(1 for i in items if i["status"] == "down")
    state = "none" if not items else "down" if down == len(items) else "partial" if down else "up" if all(i["status"] == "up" for i in items) else "unknown"
    data = {"title": conf["title"], "items": items, "state": state, "at": time.time()}
    _cache[conf["token"]] = (time.time(), data)
    return data
