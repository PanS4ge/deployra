"""Pilnowanie samego panelu: znak życia co minutę dla bramek i opcjonalnie dla zewnętrznej usługi (np. healthchecks.io).

Bramka dostaje wcześniej gotowe żądania kanałów powiadomień i wysyła je sama, gdy panel zamilknie (`deployra_gateway/watchdog.py`).
Ustawienie `watchdog`: {enabled, minutes, channels: ["push", id…], gateways: [id…; pusto = wszystkie], heartbeat: zaszyfrowany adres}.

Pętla jest osobna od kontroli z `watch.py`, bo tamte potrafią trwać kilka minut, a cisza ma znaczyć tylko awarię.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import time
from typing import Any

import httpx
from loguru import logger

from deployra_common import i18n as i18n_core
from deployra_common.client import RemoteError

from .. import __version__, clock
from ..i18n import t
from . import notify, webpush
from .netguard import check_url
from .proxy_state import gateway_label

SETTING = "watchdog"
SINCE = (5, 2, 0)  # wersja bramki
BEAT = 60
MINUTES = (3, 5, 10, 15, 30, 60)
UPDATE_HOLD = 20  # min ciszy, które bramka wybacza w czasie aktualizacji panelu
UNSUPPORTED = {"email"}  # bramka umie tylko HTTP
FRESH = 6 * 3600  # s: tak często odnawiamy podpisy powiadomień na telefon
PUSH_HOURS = 23
ERRORS = (RemoteError, httpx.HTTPError, OSError, ValueError, asyncio.TimeoutError)

STATUS: dict[int, dict[str, Any]] = {}  # bramka → {state: ok/off/old/offline, at, errors}
HEARTBEAT: dict[str, Any] = {}  # {at, error} ostatniego znaku dla zewnętrznej usługi


# --- ustawienia ---------------------------------------------------------------------------------------


def settings(panel: Any) -> dict[str, Any]:
    saved = panel.db.setting(SETTING) or {}
    known = {row["id"] for row in panel.db.fetchall("SELECT id FROM notify_channels")} | {notify.PUSH}
    return {"enabled": bool(saved.get("enabled")), "minutes": saved.get("minutes") if saved.get("minutes") in MINUTES else 5,
            "channels": [c for c in saved.get("channels") or [] if c in known], "gateways": saved.get("gateways") or [],
            "heartbeat": panel.sealer.unseal(saved.get("heartbeat")) or ""}  # fmt: skip


async def save(panel: Any, form: Any) -> None:
    minutes = str(form.get("minutes") or "5")
    if not minutes.isdigit() or int(minutes) not in MINUTES:
        raise ValueError(t("msg.bad_data"))
    rows = {row["id"]: row for row in notify.channels(panel)}
    chosen = [str(c) for c in form.getlist("channels")]
    channels: list[Any] = [int(c) for c in chosen if c.isdigit() and int(c) in rows and rows[int(c)]["kind"] not in UNSUPPORTED]
    if notify.PUSH in chosen:
        channels.append(notify.PUSH)
    ids = {gw["id"] for gw in panel.gateways()}
    gateways = [int(g) for g in form.getlist("gateways") if str(g).isdigit() and int(g) in ids]
    enabled = bool(form.get("enabled"))
    if enabled and not channels:
        raise ValueError(t("watchdog.no_channels"))
    if enabled and not any(gw.get("secret") for gw in panel.gateways()):
        raise ValueError(t("watchdog.no_gateway"))
    url = str(form.get("heartbeat") or "").strip()
    if url:
        if not url.startswith(("http://", "https://")) or len(url) > 1000 or any(c.isspace() for c in url):
            raise ValueError(t("notify.bad_url"))
        await check_url(url)
    panel.db.set_setting(SETTING, {"enabled": enabled, "minutes": int(minutes), "channels": channels, "gateways": [] if set(gateways) == ids else gateways,
                                   "heartbeat": panel.sealer.seal(url) if url else ""})  # fmt: skip
    HEARTBEAT.clear()
    await beat(panel)


# --- gotowe żądania -------------------------------------------------------------------------------------


def _devices(panel: Any) -> list[dict[str, Any]]:
    return panel.db.fetchall("SELECT s.* FROM push_subscriptions s JOIN users u ON u.id = s.user_id WHERE u.scoped = 0 ORDER BY s.id")


def _rows(panel: Any, conf: dict[str, Any]) -> list[dict[str, Any]]:
    return [row for row in notify.channels(panel) if row["enabled"] and row["id"] in conf["channels"] and row["kind"] not in UNSUPPORTED]


async def requests(panel: Any, conf: dict[str, Any], message: notify.Message) -> list[dict[str, Any]]:
    """Wiadomość jako żądania wszystkich wybranych kanałów, w postaci dla bramki."""
    out = []

    def add(cid: str, name: str, request: dict[str, Any]) -> None:
        out.append({"id": cid, "name": name[:80], "url": request["url"], "headers": request["headers"], "body": base64.b64encode(request["content"]).decode()})

    for row in _rows(panel, conf):
        try:
            config = notify.channel_config(panel, row)
            if config.get("url"):
                await check_url(config["url"])
            add(str(row["id"]), row["name"], notify.prepare(row["kind"], config, message))
        except (ValueError, KeyError) as exc:
            logger.warning(f"pilnowanie panelu, kanał {row['name']}: {type(exc).__name__}")
    if notify.PUSH in conf["channels"]:
        payload = webpush.compose(message)
        for device in _devices(panel):
            try:
                add(f"push-{device['id']}", t("push.short"), webpush.prepare(panel, device, payload, message.level == "err", PUSH_HOURS))
            except ValueError:
                continue
    return out


def _message(kind: str, gateway: str, minutes: int) -> notify.Message:
    return notify.Message(t(f"watchdog.{kind}_title"), t(f"watchdog.{kind}_text", gateway=gateway, minutes=minutes), {"down": "err", "up": "ok"}.get(kind, "info"),
                          f"panel_{kind}", prepared=True)  # fmt: skip


def revision(panel: Any, conf: dict[str, Any], gateway: str) -> str:
    """Skrót wszystkiego, od czego zależą żądania; bramka go odsyła, więc panel wie, kiedy przysłać je od nowa."""
    parts: list[Any] = [__version__, i18n_core.current.get(), gateway, conf["minutes"], [[r["id"], r["name"], r["kind"], r["config"]] for r in _rows(panel, conf)]]
    if notify.PUSH in conf["channels"]:
        parts += [[[d["id"], d["endpoint_hash"], d["auth"]] for d in _devices(panel)], int(time.time() // FRESH)]
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


# --- znak życia -------------------------------------------------------------------------------------------


async def _gateway(panel: Any, gw: dict[str, Any], conf: dict[str, Any], hold: int) -> None:
    client, name = panel.client_for_gateway(gw), gateway_label(gw)
    wanted = conf["enabled"] and (not conf["gateways"] or gw["id"] in conf["gateways"])
    state = STATUS.setdefault(gw["id"], {"state": None, "at": None, "errors": {}})
    if not wanted and state["state"] in ("off", "old"):  # bramka już wie, że ma nie pilnować, albo i tak tego nie umie
        return
    code = revision(panel, conf, name) if wanted else ""
    try:
        answer = await client.post("/api/watchdog/beat", json={"hold_minutes": hold}, timeout=10)
        if answer.get("revision") != code:
            body = {"revision": code, "minutes": conf["minutes"]}
            if wanted:
                body |= {kind: await requests(panel, conf, _message(kind, name, conf["minutes"])) for kind in ("down", "up")}
            await client.put("/api/watchdog", json=body, timeout=20)
    except RemoteError as exc:
        state.update(state="old" if exc.status in (404, 405) else "offline")
        return
    except (httpx.HTTPError, OSError, asyncio.TimeoutError):
        state.update(state="offline")
        return
    state.update(state="ok" if wanted else "off", at=time.time(), errors=answer.get("errors") or {})
    gap = answer.get("returned")
    if gap:
        since, until = (f"{clock.local(gap[key]):%d.%m %H:%M}" for key in ("since", "until"))
        panel.notify(t("watchdog.was_down", gateway=name, since=since, until=until), "warn")


async def _heartbeat(url: str) -> None:
    error = None
    try:
        await check_url(url)
        async with httpx.AsyncClient(timeout=10, follow_redirects=False, headers={"User-Agent": "Deployra"}) as client:
            response = await client.get(url)
        if response.status_code >= 300:
            error = f"HTTP {response.status_code}"
    except Exception as exc:  # noqa: BLE001 — w treści błędu mógłby być adres z tokenem
        error = type(exc).__name__
    if error and HEARTBEAT.get("error") != error:
        logger.warning(f"znak życia dla zewnętrznej usługi: {error}")
    HEARTBEAT.update(at=time.time(), error=error)


async def beat(panel: Any) -> None:
    """Jeden znak życia dla wszystkich; ustawienia idą do bramki tylko wtedy, gdy ma inne."""
    from . import updates

    conf = settings(panel)
    hold = UPDATE_HOLD if updates.pending(panel) else 0
    token = i18n_core.current.set(panel.default_language or i18n_core.DEFAULT)  # wiadomości w języku panelu, nie osoby, która zapisała ustawienia
    try:
        jobs = [_gateway(panel, gw, conf, hold) for gw in panel.gateways() if gw.get("secret") and gw.get("api_url")]
        if conf["heartbeat"]:
            jobs.append(_heartbeat(conf["heartbeat"]))
        for result in await asyncio.gather(*jobs, return_exceptions=True):
            if isinstance(result, Exception):
                logger.warning(f"pilnowanie panelu: {type(result).__name__}")
    finally:
        i18n_core.current.reset(token)


async def before_restart(panel: Any) -> None:
    """Tuż przed aktualizacją panelu: bramki mają przeczekać restart."""
    if not settings(panel)["enabled"]:
        return
    try:
        await asyncio.wait_for(beat(panel), 15)
    except Exception as exc:  # noqa: BLE001 — aktualizacja jest ważniejsza
        logger.warning(f"pilnowanie panelu: {type(exc).__name__}")


async def release(panel: Any, gw: dict[str, Any] | None) -> None:
    """Bramka odłączana od panelu nie ma go dalej pilnować."""
    if not gw or not gw.get("secret"):
        return
    STATUS.pop(gw["id"], None)
    try:
        await panel.client_for_gateway(gw).put("/api/watchdog", json={"revision": ""}, timeout=5)
    except ERRORS:
        pass


async def test(panel: Any) -> list[str]:
    """Próbna wiadomość prosto z bramek i znak dla zewnętrznej usługi; zwraca błędy."""
    conf, errors = settings(panel), []
    for gw in panel.gateways():
        if not conf["enabled"] or not gw.get("secret") or (conf["gateways"] and gw["id"] not in conf["gateways"]):
            continue
        name = gateway_label(gw)
        try:
            body = {"requests": await requests(panel, conf, _message("test", name, conf["minutes"]))}
            results = (await panel.client_for_gateway(gw).post("/api/watchdog/test", json=body, timeout=40))["results"]
            errors += [f"{name}, {r['name']}: {r['error']}" for r in results if r["error"]]
        except RemoteError as exc:
            errors.append(t("watchdog.old", gateway=name, version=".".join(map(str, SINCE))) if exc.status in (404, 405) else f"{name}: {exc.detail}"[:200])
        except (httpx.HTTPError, OSError, asyncio.TimeoutError):
            errors.append(t("watchdog.offline", gateway=name))
    if conf["heartbeat"]:
        await _heartbeat(conf["heartbeat"])
        if HEARTBEAT.get("error"):
            errors.append(f"{t('watchdog.heartbeat')}: {HEARTBEAT['error']}")
    return errors


def view(panel: Any) -> dict[str, Any]:
    """Dane karty w Ustawienia → Alerty."""
    conf = settings(panel)
    rows = [{"id": gw["id"], "name": gateway_label(gw), **(STATUS.get(gw["id"]) or {})} for gw in panel.gateways() if gw.get("secret")]
    return {**conf, "options": MINUTES, "rows": rows, "ping": HEARTBEAT, "unsupported": UNSUPPORTED, "version": ".".join(map(str, SINCE))}


async def loop(panel: Any) -> None:
    """Działa także przy wyłączonym monitoringu: bramka, która dostała ustawienia, wzięłaby brak znaku życia za awarię."""
    await asyncio.sleep(10)
    while True:
        try:
            conf = settings(panel)
            if panel.config.monitoring or conf["enabled"] or conf["heartbeat"]:
                await beat(panel)
        except Exception as exc:  # noqa: BLE001 — pętla nie może paść; cisza i tak uruchomi alarm
            logger.error(f"pilnowanie panelu: {type(exc).__name__}: {exc}")
        await asyncio.sleep(BEAT)
