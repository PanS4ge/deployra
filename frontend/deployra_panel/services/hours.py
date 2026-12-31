"""Godziny pracy: aplikacja sama włącza się i wyłącza o wybranych porach (np. serwer gry tylko 14–23).

Plan działa na zmianach, a nie w kółko: gdy wybije godzina, aplikacja dostaje start albo stop, a potem panel zostawia ją
w spokoju. Ręczne włączenie w nocy zostaje więc do najbliższej zmiany z planu. Jeśli panel albo węzeł wtedy nie działał,
zmiana wykona się, gdy tylko wróci. Godziny liczą się w strefie osoby, która zapisała plan, razem ze zmianą czasu.
"""

from __future__ import annotations

import asyncio
import re
import time
from datetime import date, datetime, timedelta, tzinfo
from typing import Any

from loguru import logger

from .. import clock
from ..i18n import t
from . import power

ON, OFF = "on", "off"
MAX_WINDOWS = 14
AT_ONCE = 4  # tyle aplikacji zmienia stan naraz; pozostałe czekają kilka sekund
PATIENCE = 3  # po tylu nieudanych próbach (co minutę) przychodzi powiadomienie
_TIME = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_FAILS: dict[int, int] = {}


# --- plan -------------------------------------------------------------------------------------------


def parse(windows: Any) -> list[dict[str, Any]]:
    """Sprawdza przedziały z formularza albo API. „Do” wcześniejsze niż „od” znaczy następny dzień, a równe: całą dobę."""
    if not isinstance(windows, list) or not 1 <= len(windows) <= MAX_WINDOWS:
        raise ValueError(t("hours.need_window"))
    out = []
    for window in windows:
        window = window if isinstance(window, dict) else {}
        days = window.get("days")
        days = sorted({d for d in days if isinstance(d, int) and not isinstance(d, bool) and 0 <= d <= 6}) if isinstance(days, list) else []
        start, end = str(window.get("from") or ""), str(window.get("to") or "")
        if not days:
            raise ValueError(t("hours.need_day"))
        if not _TIME.match(start) or not _TIME.match(end):
            raise ValueError(t("hours.need_time"))
        out.append({"days": days, "from": start, "to": end})
    return out


def zone_of(plan: dict[str, Any]) -> tzinfo | None:
    return clock.zone(plan.get("zone"))


def _spans(plan: dict[str, Any], first: date, days: int) -> list[tuple[datetime, datetime]]:
    """Przedziały zaczynające się w kolejnych dniach od `first`, jako godziny lokalne bez strefy."""
    out = []
    for offset in range(days):
        day = first + timedelta(days=offset)
        for window in plan["windows"]:
            if day.weekday() in window["days"]:
                start, end = (datetime.combine(day, datetime.strptime(window[k], "%H:%M").time()) for k in ("from", "to"))
                out.append((start, end if end > start else end + timedelta(days=1)))
    return out


def _local(plan: dict[str, Any], ts: float) -> datetime:
    return datetime.fromtimestamp(ts, zone_of(plan)).replace(tzinfo=None)


def open_at(plan: dict[str, Any], ts: float) -> bool:
    now = _local(plan, ts)
    return any(start <= now < end for start, end in _spans(plan, now.date() - timedelta(days=1), 2))


def next_change(plan: dict[str, Any], ts: float) -> tuple[datetime, bool] | None:
    """Najbliższa godzina, o której plan coś zmieni: (kiedy, czy włącza). None: plan działa bez przerwy."""
    now = _local(plan, ts)
    spans = _spans(plan, now.date() - timedelta(days=1), 10)
    is_open = lambda when: any(start <= when < end for start, end in spans)  # noqa: E731
    state = is_open(now)
    for edge in sorted({edge for span in spans for edge in span if edge > now and edge <= now + timedelta(days=8)}):
        if is_open(edge) != state:
            return edge, not state
    return None


# --- zapis --------------------------------------------------------------------------------------------


def of(app: dict[str, Any]) -> dict[str, Any] | None:
    plan = app.get("work_hours")
    return plan if isinstance(plan, dict) and plan.get("on") and plan.get("windows") else None


def save(panel: Any, app_id: int, enabled: bool, windows: Any, zone: str | None) -> dict[str, Any] | None:
    """Zapis od razu wpływa na aplikację: najbliższa kontrola ustawi ją tak, jak mówi plan. Po wyłączeniu planu nic się nie zmienia."""
    if not enabled:
        kept = (panel.db.get("apps", app_id) or {}).get("work_hours")
        plan = {**kept, "on": False} if isinstance(kept, dict) else None  # godziny zostają na później
    else:
        plan = {"on": True, "zone": zone if clock.zone(zone) else "", "windows": parse(windows)}
    panel.db.update("apps", app_id, work_hours=plan, hours_state=None)
    _FAILS.pop(app_id, None)
    return plan


def recheck(panel: Any, app_id: int) -> None:
    """Po automatycznym wdrożeniu: aplikacja, która o tej porze ma być wyłączona, nie zostaje włączona do rana."""
    panel.db.update("apps", app_id, hours_state=None)


# --- włączanie i wyłączanie ------------------------------------------------------------------------------


async def apply(panel: Any, app: dict[str, Any]) -> None:
    plan = of(app)
    if not plan or app["status"] in ("new", "deploying"):
        return
    wanted = ON if open_at(plan, time.time()) else OFF
    if app.get("hours_state") == wanted:
        return
    running = app["status"] in ("running", "sleeping")
    try:
        if running != (wanted == ON):
            node = panel.node(app["node_id"])
            if not node or node["status"] != "paired":
                raise LookupError(t("msg.node_not_responding"))
            await power.run(panel, app, "start" if wanted == ON else "stop")
            logger.info(f"godziny pracy: {app['slug']} → {wanted}")
    except Exception as exc:  # noqa: BLE001 — węzeł mógł akurat nie odpowiadać; następna próba za minutę
        await _failed(panel, app, wanted, getattr(exc, "detail", None) or str(exc) or type(exc).__name__)
        return
    _FAILS.pop(app["id"], None)
    latest = panel.db.get("apps", app["id"]) or {}
    if latest.get("work_hours") == app["work_hours"]:  # w trakcie nikt nie zapisał innego planu
        panel.db.update("apps", app["id"], hours_state=wanted)


async def _failed(panel: Any, app: dict[str, Any], wanted: str, reason: str) -> None:
    from . import alerts
    from .notify import Message

    count = _FAILS[app["id"]] = _FAILS.get(app["id"], 0) + 1
    logger.warning(f"godziny pracy: {app['slug']} → {wanted}: {reason}")
    if count == PATIENCE:
        await alerts.event(panel, "app_hours", Message(t("alerts.title.app_hours", name=app["name"]), t(f"hours.failed_{wanted}", error=reason), "err",
                                                       data={"app": app["slug"]}))  # fmt: skip


async def tick(panel: Any) -> None:
    gate = asyncio.Semaphore(AT_ONCE)

    async def one(app: dict[str, Any]) -> None:
        async with gate:
            await apply(panel, app)

    apps = panel.db.fetchall("SELECT * FROM apps WHERE work_hours IS NOT NULL")
    await asyncio.gather(*(one(app) for app in apps if of(app)))


# --- widok -----------------------------------------------------------------------------------------------


def describe(app: dict[str, Any]) -> str:
    """„Wyłączy się dziś o 23:00” do karty i listy aplikacji."""
    plan = of(app)
    if not plan:
        return ""
    now = time.time()
    change = next_change(plan, now)
    if not change:
        return t("hours.always")
    when, turns_on = change
    days = (when.date() - _local(plan, now).date()).days
    day = t("hours.today") if days == 0 else t("hours.tomorrow") if days == 1 else t(f"hours.on_day.{when.weekday()}")
    return t("hours.will_start" if turns_on else "hours.will_stop", day=day, time=f"{when:%H:%M}")
