"""Transfer i opłaty węzłów: ile serwer przesłał w okresie rozliczeniowym i kiedy trzeba za niego zapłacić.

Węzeł podaje liczniki swojego łącza (`wan_rx`, `wan_tx`), które rosną od startu serwera. Panel co minutę dopisuje różnicę do bieżącego
dnia w `node_traffic`; ostatni stan liczników trzyma `nodes.net_mark`. Po restarcie serwera liczniki idą od zera, więc doliczamy
całą nową wartość, a pierwszy pomiar i podmiana maszyny niczego nie doliczają.

`nodes.billing`: {limit_gb, mode, reset_day, renew_on, renew_day, every, cost, currency, url}. Kwoty w różnych walutach się nie sumują.
"""

from __future__ import annotations

import calendar
import re
import time
from datetime import date, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from ..i18n import t
from . import alerts
from .deploy import node_since

SINCE = (5, 2, 0)  # od tej wersji węzeł podaje ruch swojego łącza
MODES = ("sum", "out", "max")  # jak liczy dostawca: razem / tylko wychodzący / większy z dwóch
PERIODS = (1, 3, 6, 12, 24, 36)  # miesiące
CURRENCIES = ("PLN", "EUR", "USD", "GBP", "CHF", "CZK")
KEEP_DAYS = 400
GB = 1024**3
RULES = ("node_traffic", "node_renewal")


# --- liczenie transferu --------------------------------------------------------------------------------


def delta(mark: dict[str, Any] | None, host: dict[str, Any], ts: float) -> tuple[int, int, dict[str, Any]]:
    """(odebrane, wysłane, nowy znacznik) od poprzedniego odczytu."""
    rx, tx = int(host["wan_rx"]), int(host["wan_tx"])
    seen = float(host.get("ts") or ts)
    boot = seen - float(host.get("uptime") or 0)
    new = {"rx": rx, "tx": tx, "boot": round(boot), "at": round(seen), "if": host.get("wan_if") or ""}
    if not mark or mark.get("if") != new["if"]:
        return 0, 0, new
    if abs(boot - float(mark.get("boot") or 0)) > 60:
        # inny czas startu: restart po ostatnim odczycie (liczniki od zera) albo inna maszyna pod tym samym węzłem
        return (rx, tx, new) if boot > float(mark.get("at") or 0) - 120 else (0, 0, new)
    down, up = rx - int(mark["rx"]), tx - int(mark["tx"])
    return (rx, tx, new) if down < 0 or up < 0 else (down, up, new)  # wyzerowane bez restartu: karta albo kontener LXC założone od nowa


def day_of(ts: float) -> date:
    return datetime.fromtimestamp(ts).date()


def count(panel: Any, node: dict[str, Any], host: dict[str, Any], ts: float) -> None:
    """Dopisuje ruch od poprzedniego odczytu do dzisiejszego dnia (wołane co minutę z `resources.store`)."""
    if host.get("wan_rx") is None or host.get("wan_tx") is None:
        return
    rx, tx, mark = delta(node.get("net_mark"), host, ts)
    if rx or tx:
        sql = "INSERT INTO node_traffic (node_id, day, rx, tx) VALUES (?, ?, ?, ?) "
        sql += "ON CONFLICT(node_id, day) DO UPDATE SET rx = rx + excluded.rx, tx = tx + excluded.tx" if panel.db.dialect == "sqlite" else \
            "ON DUPLICATE KEY UPDATE rx = rx + VALUES(rx), tx = tx + VALUES(tx)"  # fmt: skip
        panel.db.execute(sql, [node["id"], day_of(ts).isoformat(), rx, tx])
    panel.db.update("nodes", node["id"], net_mark=mark)


# --- okres rozliczeniowy ---------------------------------------------------------------------------------


def _clamp(year: int, month: int, day: int) -> date:
    """Dzień miesiąca, a w krótszym miesiącu jego ostatni dzień."""
    return date(year, month, min(day, calendar.monthrange(year, month)[1]))


def add_months(value: date, months: int, day: int | None = None) -> date:
    index = value.year * 12 + value.month - 1 + months
    return _clamp(index // 12, index % 12 + 1, day or value.day)


def period(reset_day: int, today: date) -> tuple[date, date]:
    """(pierwszy dzień okresu, dzień następnego zerowania)."""
    start = _clamp(today.year, today.month, reset_day)
    if today < start:
        start = add_months(start, -1, reset_day)
    return start, add_months(start, 1, reset_day)


def _measure(mode: str, rx: float, tx: float) -> float:
    return tx if mode == "out" else max(rx, tx) if mode == "max" else rx + tx


def usage(panel: Any, node: dict[str, Any], today: date | None = None) -> dict[str, Any]:
    """Transfer w bieżącym okresie: {rx, tx, used, limit (bajty albo None), percent, start, reset, since, forecast}."""
    today = today or day_of(time.time())
    bill = node.get("billing") or {}
    start, reset = period(int(bill.get("reset_day") or 1), today)
    row = panel.db.fetchone("SELECT COALESCE(SUM(rx), 0) AS rx, COALESCE(SUM(tx), 0) AS tx, MIN(day) AS first FROM node_traffic WHERE node_id = ? AND day >= ?",
                            [node["id"], start.isoformat()])  # fmt: skip
    rx, tx = float(row["rx"] or 0), float(row["tx"] or 0)
    used = _measure(bill.get("mode") or "sum", rx, tx)
    limit = float(bill["limit_gb"]) * GB if bill.get("limit_gb") else None
    since = date.fromisoformat(row["first"]) if row["first"] else None
    measured = (today - since).days + 1 if since else 0
    return {"rx": rx, "tx": tx, "used": used, "limit": limit, "percent": round(used / limit * 100, 1) if limit else None, "start": start, "reset": reset,
            "since": since if since and since > start and not _older(panel, node["id"], start) else None,  # licznik ruszył w środku okresu
            "forecast": used / measured * (reset - start).days if measured >= 3 else None}  # fmt: skip


def _older(panel: Any, node_id: int, start: date) -> bool:
    return bool(panel.db.fetchone("SELECT day FROM node_traffic WHERE node_id = ? AND day < ? LIMIT 1", [node_id, start.isoformat()]))


# --- opłaty ------------------------------------------------------------------------------------------------


def renewal(node: dict[str, Any], today: date | None = None) -> dict[str, Any] | None:
    """{on: termin, days: ile dni zostało (ujemne: po terminie), cost, currency, every, monthly, url}."""
    bill = node.get("billing") or {}
    cost, every = bill.get("cost"), int(bill.get("every") or 1)
    if not bill.get("renew_on") and cost is None:
        return None
    on = date.fromisoformat(bill["renew_on"]) if bill.get("renew_on") else None
    return {"on": on, "days": (on - (today or day_of(time.time()))).days if on else None, "cost": cost, "currency": bill.get("currency") or CURRENCIES[0],
            "every": every, "monthly": cost / every if cost is not None else None}  # fmt: skip


def _number(form: Any, key: str, low: float, high: float) -> float | None:
    raw = re.sub(r"\s", "", str(form.get(key) or "")).replace(",", ".")
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        value = float("nan")
    if not low <= value <= high:  # odrzuca też NaN
        raise ValueError(t("costs.bad_number", field=t(f"costs.{key}")))
    return value


def parse(form: Any) -> dict[str, Any]:
    """Pola formularza → `nodes.billing`; ValueError z powodem."""
    limit = _number(form, "limit_gb", 1, 10_000_000)
    day = _number(form, "reset_day", 1, 31) or 1
    every = _number(form, "every", 1, 36) or 1
    cost = _number(form, "cost", 0, 1_000_000)
    mode, currency = str(form.get("mode") or "sum"), str(form.get("currency") or CURRENCIES[0]).strip().upper()
    if mode not in MODES or every not in PERIODS or day != int(day) or not re.fullmatch(r"[A-Z]{3}", currency):
        raise ValueError(t("msg.bad_data"))
    renew = str(form.get("renew_on") or "").strip()
    try:
        renew_on = date.fromisoformat(renew) if renew else None
    except ValueError:
        raise ValueError(t("costs.bad_date")) from None
    if renew_on and not 2000 <= renew_on.year <= 2100:
        raise ValueError(t("costs.bad_date"))
    url = str(form.get("url") or "").strip()
    if url:
        try:
            parts = urlsplit(url)
            good = parts.scheme in ("http", "https") and bool(parts.hostname) and len(url) <= 500 and not re.search(r"[\s\"'<>\\]", url)
        except ValueError:
            good = False
        if not good:
            raise ValueError(t("costs.bad_url"))
    return {"limit_gb": limit, "mode": mode, "reset_day": int(day), "renew_on": renew_on.isoformat() if renew_on else None,
            "renew_day": renew_on.day if renew_on else None, "every": int(every), "cost": round(cost, 2) if cost is not None else None,
            "currency": currency, "url": url}  # fmt: skip


async def save(panel: Any, node: dict[str, Any], form: Any) -> None:
    panel.db.update("nodes", node["id"], billing=parse(form))
    await check(panel, panel.node(node["id"]))


async def paid(panel: Any, node: dict[str, Any]) -> date:
    """„Opłacone”: następny termin, a przy zaległości pierwszy, który jest jeszcze przed nami."""
    bill, today = dict(node.get("billing") or {}), day_of(time.time())
    if not bill.get("renew_on"):
        raise ValueError(t("costs.no_date"))
    due, every, anchor = date.fromisoformat(bill["renew_on"]), int(bill.get("every") or 1), int(bill.get("renew_day") or 0) or None
    due = add_months(due, every, anchor)
    while due <= today:
        due = add_months(due, every, anchor)
    panel.db.update("nodes", node["id"], billing={**bill, "renew_on": due.isoformat()})
    await check(panel, panel.node(node["id"]))
    return due


# --- strona i alerty -----------------------------------------------------------------------------------------


def overview(panel: Any) -> dict[str, Any]:
    """Wszystkie węzły z transferem i terminem opłaty oraz koszt miesięczny osobno dla każdej waluty."""
    rows, monthly = [], {}
    for node in panel.db.fetchall("SELECT * FROM nodes ORDER BY name"):
        due = renewal(node)
        if due and due["monthly"]:
            monthly[due["currency"]] = monthly.get(due["currency"], 0.0) + due["monthly"]
        rows.append({"node": node, "bill": node.get("billing") or {}, "use": usage(panel, node), "due": due,
                     "counts": bool(node.get("net_mark")) or node_since(node, SINCE)})  # fmt: skip
    upcoming = sorted((r for r in rows if r["due"] and r["due"]["on"]), key=lambda r: r["due"]["on"])
    return {"rows": rows, "monthly": dict(sorted(monthly.items())), "next": upcoming[0] if upcoming else None,
            "rx": sum(r["use"]["rx"] for r in rows), "tx": sum(r["use"]["tx"] for r in rows)}  # fmt: skip


async def check(panel: Any, node: dict[str, Any]) -> None:
    """Alerty jednego węzła: transfer blisko limitu i zbliżający się termin opłaty."""
    from .watch import _set

    config = alerts.settings(panel)
    now, due = usage(panel, node), renewal(node)
    percent = now["percent"]
    text = t("alerts.text.node_traffic", percent=round(percent), used=f"{now['used'] / GB:.0f}", limit=f"{now['limit'] / GB:.0f}",
             date=f"{now['reset']:%d.%m}") if percent is not None else ""  # fmt: skip
    await _set(panel, "node_traffic", "node", node["id"], node["name"], percent is not None and percent >= float(config["node_traffic"]["threshold"]),
               text, t("alerts.ok.node_traffic"), percent)  # fmt: skip
    days = due["days"] if due else None
    text = ""
    if days is not None:
        cost = t("costs.amount", cost=f"{due['cost']:.2f}", currency=due["currency"]) if due["cost"] is not None else "—"
        text = t("alerts.text.node_renewal_late" if days < 0 else "alerts.text.node_renewal", date=f"{due['on']:%d.%m.%Y}", days=abs(days), cost=cost)
    await _set(panel, "node_renewal", "node", node["id"], node["name"], days is not None and days <= float(config["node_renewal"]["threshold"]),
               text, t("alerts.ok.node_renewal"), days)  # fmt: skip


async def tick(panel: Any) -> None:
    """Kontrola co godzinę: alerty węzłów i sprzątanie starych dni."""
    panel.db.execute("DELETE FROM node_traffic WHERE day < ?", [(day_of(time.time()) - timedelta(days=KEEP_DAYS)).isoformat()])
    nodes = panel.db.fetchall("SELECT * FROM nodes WHERE status = 'paired'")
    for node in nodes:
        if node.get("billing"):
            await check(panel, node)


def forget(panel: Any, node_id: int) -> None:
    """Usunięty węzeł: jego transfer i trwające alerty (nikt inny by ich już nie zamknął)."""
    panel.db.execute("DELETE FROM node_traffic WHERE node_id = ?", [node_id])
    marks = ", ".join("?" for _ in RULES)
    panel.db.execute(f"UPDATE alerts SET status = 'resolved', resolved_at = ? WHERE target_kind = 'node' AND target_id = ? AND rule IN ({marks}) AND status != 'resolved'",
                     [time.time(), node_id, *RULES])  # fmt: skip
