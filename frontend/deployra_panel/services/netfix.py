"""Naprawa kontenerów odciętych od sieci: z przycisku i sama z siebie.

Automat (przełącznik przy regule `container_cut_off`) czeka chwilę, bo `docker compose up` często sam podnosi
zależne kontenery, i próbuje najwyżej kilka razy na dobę: gdy właściciel sieci (np. VPN) pada w kółko, kolejne
restarty nic nie dadzą. Alert przychodzi dopiero wtedy, gdy automat nie pomógł.
"""

from __future__ import annotations

import time
from typing import Any

from deployra_common.client import RemoteError
from deployra_common.jobs import Job, JobFailed

from ..i18n import t
from . import alerts, relay, resources
from .notify import Message

RULE = "container_cut_off"
GRACE = 60  # s od pierwszego odczytu z odciętym kontenerem
ATTEMPTS, WINDOW = 3, 24 * 3600
SETTLE = 90  # s po udanej naprawie: odczyt mógł powstać jeszcze przed nią
PAUSE = 600  # s między próbami; tyle najwyżej czekamy też na wynik trwającej

_SEEN: dict[tuple[int, str], float] = {}
_TRIED: dict[tuple[int, str], list[float]] = {}
_RUNNING: dict[tuple[int, str], Job] = {}


async def _work(panel: Any, node: dict[str, Any], name: str, job: Job) -> Any:
    client = panel.node_client(node)
    try:
        started = await client.post(f"/api/containers/{name}/reattach", json={})
    except RemoteError as exc:
        old = exc.status == 404 and exc.detail == "Not Found"  # brak ścieżki; nieznany kontener ma własny opis
        raise JobFailed(t("health.node_too_old") if old else str(exc.detail)) from exc
    result = await relay.follow_remote_job(client, started["job"]["id"], job)
    resources.forget_cut_off(node["id"], name)
    return result


def start(panel: Any, node: dict[str, Any], name: str) -> Job:
    """Przycisk „Napraw”: węzeł restartuje kontener albo odtwarza go w sieci nowego właściciela."""
    return panel.jobs.start("container", t("health.job", name=name, node=node["name"]), lambda job: _work(panel, node, name, job))


def _start_auto(panel: Any, node: dict[str, Any], item: dict[str, Any]) -> Job:
    name = str(item["name"])

    async def work(job: Job) -> Any:
        result = await _work(panel, node, name, job)
        title = t("health.auto_done_title", name=f"{node['name']} · {name}")
        await alerts.event(panel, RULE, Message(title, t("health.auto_done", owner=item.get("owner") or "?"), "ok"))
        return result

    return panel.jobs.start("container", t("health.job_auto", name=name, node=node["name"]), work)


def fixable(item: dict[str, Any]) -> bool:
    """Zatrzymanego właściciela trzeba najpierw uruchomić, a nieznanego nie ma czym zastąpić."""
    return item.get("reason") != "stopped" and bool(item.get("owner"))


def _tries(key: tuple[int, str], now: float) -> list[float]:
    return [ts for ts in _TRIED.get(key, []) if now - ts < WINDOW]


def exhausted(node_id: int, item: dict[str, Any], now: float) -> bool:
    return len(_tries((node_id, str(item["name"])), now)) >= ATTEMPTS


def pending(panel: Any, node_id: int, item: dict[str, Any], now: float) -> bool:
    """Automat dopiero spróbuje albo właśnie naprawia — z alertem jeszcze czekamy."""
    if not alerts.settings_cache(panel)[RULE]["auto_fix"] or not fixable(item):
        return False
    key = (node_id, str(item["name"]))
    tries, job = _tries(key, now), _RUNNING.get(key)
    if job is not None and not job.done and tries and now - tries[-1] < PAUSE:
        return True
    if job is not None and job.status == "ok" and now - (job.finished or 0) < SETTLE:
        return True
    return len(tries) < ATTEMPTS and (not tries or (now - tries[-1] >= PAUSE and job is not None and job.status == "ok"))


def tick(panel: Any, node: dict[str, Any], usage: dict[str, Any], now: float) -> list[Job]:
    """Po każdym odczycie węzła: uruchamia naprawy, na które przyszła pora. Nie czeka na wynik."""
    items = {(node["id"], str(i["name"])): i for i in usage.get("cut_off") or []}
    for key in [k for k in _SEEN if k[0] == node["id"] and k not in items]:
        _SEEN.pop(key)
    for key in [k for k in _TRIED if not _tries(k, now)]:
        _TRIED.pop(key)
        _RUNNING.pop(key, None)
    started = []
    for key, item in items.items():
        since = _SEEN.setdefault(key, now)
        if now - since < GRACE or not alerts.settings_cache(panel)[RULE]["auto_fix"] or not fixable(item):
            continue
        tries, job = _tries(key, now), _RUNNING.get(key)
        if len(tries) >= ATTEMPTS or (tries and now - tries[-1] < PAUSE) or (job is not None and not job.done):
            continue
        _TRIED[key] = [*tries, now]
        _RUNNING[key] = _start_auto(panel, node, item)
        started.append(_RUNNING[key])
    return started
