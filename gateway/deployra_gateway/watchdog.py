"""Pilnowanie panelu: gdy panel zamilknie, powiadomienie wysyła bramka (w panelu: `services/watchdog.py`).

Alerty wysyła panel, więc o własnej awarii nie powie. Co minutę daje bramce znak życia (`/api/watchdog/beat`), a wcześniej zostawia
jej gotowe żądania HTTP kanałów powiadomień: „panel nie odpowiada” i „panel wrócił”. Po umówionej liczbie minut ciszy bramka sama je
wysyła. Żądania zawierają adresy i tokeny kanałów, dlatego leżą w osobnym pliku 0600, a w logach zostaje tylko nazwa kanału.

Cisza liczy się od startu bramki, więc jej restart nie wywołuje alarmu. Trwający alarm i niewysłane wiadomości przeżywają restart.
"""

from __future__ import annotations

import asyncio
import base64
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from loguru import logger
from pydantic import BaseModel, Field

from deployra_common.i18n import tr
from deployra_common.state import JsonState

TICK = 15
MAX_TRIES = 30  # z rosnącą przerwą to kilka godzin: bramka mogła stracić internet razem z drogą do panelu
MAX_WAIT = 900
DEFAULTS: dict[str, Any] = {
    "revision": "",  # skrót ustawień z panelu; pusty = wyłączone
    "minutes": 5,
    "down": [],  # gotowe żądania (WatchRequest)
    "up": [],
    "alarm": None,  # {since, told: kanały, które wiedzą o awarii}
    "queue": [],  # {id, kind: down/up, tries}
}


class WatchRequest(BaseModel):
    """Gotowe żądanie jednego kanału powiadomień."""

    id: str = Field(min_length=1, max_length=40)
    name: str = Field(default="", max_length=80)
    url: str = Field(pattern=r"^https?://[^\s/]+", max_length=2000)
    headers: dict[str, str] = Field(default_factory=dict, max_length=20)
    body: str = Field(default="", max_length=64_000)  # base64


class WatchConfig(BaseModel):
    revision: str = Field(default="", max_length=128)
    minutes: int = Field(default=5, ge=2, le=1440)
    down: list[WatchRequest] = Field(default_factory=list, max_length=60)
    up: list[WatchRequest] = Field(default_factory=list, max_length=60)


class WatchBeat(BaseModel):
    hold_minutes: int = Field(default=0, ge=0, le=60)  # panel zaraz sam się zrestartuje (aktualizacja)


class WatchTest(BaseModel):
    requests: list[WatchRequest] = Field(default_factory=list, max_length=60)


async def post(request: dict[str, Any], client: Any) -> str | None:
    """Wysyła jedno żądanie; zwraca błąd bez adresu, bo w adresie bywa token."""
    try:
        body = base64.b64decode(request.get("body") or "", validate=True)
        response = await client.post(request["url"], content=body, headers=request.get("headers") or {})
        return f"HTTP {response.status_code}" if response.status_code >= 300 else None
    except Exception as exc:  # noqa: BLE001 — jeden kanał nie blokuje pozostałych
        return type(exc).__name__


def _client() -> Any:
    import httpx  # leniwie, jak w reszcie bramki

    return httpx.AsyncClient(timeout=15, follow_redirects=False, headers={"User-Agent": "Deployra"})


class Watchdog:
    def __init__(self, path: Path, paired: Callable[[], bool], clock: Callable[[], float] = time.monotonic, client: Callable[[], Any] = _client) -> None:
        try:
            self.state = JsonState(path, DEFAULTS)
        except ValueError:  # uszkodzony plik nie może zatrzymać bramki; panel przyśle ustawienia od nowa
            path.unlink(missing_ok=True)
            self.state = JsonState(path, DEFAULTS)
        self.paired, self.clock, self.client = paired, clock, client
        self.errors: dict[str, str] = {}  # nazwa kanału → błąd ostatniej wysyłki
        self._seen, self._hold = clock(), 0.0
        self._next: dict[tuple[str, str], float] = {}

    # --- panel ------------------------------------------------------------------------------------

    def configure(self, config: WatchConfig) -> dict[str, Any]:
        if not config.revision:
            self.clear()
        else:
            self.state.update(revision=config.revision, minutes=config.minutes, down=[r.model_dump() for r in config.down], up=[r.model_dump() for r in config.up])
        self._seen = self.clock()
        return {"revision": self.state["revision"]}

    def clear(self) -> None:
        """Wyłączone albo bramka przestała należeć do panelu: znikają też zapisane żądania."""
        self.state.update(**DEFAULTS)
        self.errors, self._next = {}, {}

    def beat(self, hold_minutes: int = 0) -> dict[str, Any]:
        now = self.clock()
        self._seen, self._hold = now, now + hold_minutes * 60
        alarm, returned = self.state["alarm"], None
        if alarm:
            returned = {"since": alarm["since"], "until": time.time()}
            # „wrócił” tylko tam, gdzie doszło „nie odpowiada”; reszta niczego nie zauważyła
            self.state.update(alarm=None, queue=[{"id": cid, "kind": "up", "tries": 0} for cid in alarm["told"]])
            self._next = {}
            logger.info(tr("gw.log.watchdog_up"))
        return {"revision": self.state["revision"], "returned": returned, "errors": dict(self.errors)}

    async def test(self, requests: list[WatchRequest]) -> list[dict[str, Any]]:
        async with self.client() as client:
            errors = await asyncio.gather(*(post(r.model_dump(), client) for r in requests))
        return [{"id": r.id, "name": r.name, "error": error} for r, error in zip(requests, errors)]

    # --- bramka --------------------------------------------------------------------------------------

    async def tick(self) -> None:
        if not self.state["revision"] or not self.paired():
            return
        now, minutes = self.clock(), self.state["minutes"]
        if not self.state["alarm"] and now - self._seen >= minutes * 60 and now >= self._hold:
            queue = [{"id": r["id"], "kind": "down", "tries": 0} for r in self.state["down"]]
            self.state.update(alarm={"since": time.time() - (now - self._seen), "told": []}, queue=queue)
            self._next = {}
            logger.warning(tr("gw.log.watchdog_down", minutes=minutes))
        await self._deliver()

    async def _deliver(self) -> None:
        now = self.clock()
        due = [item for item in self.state["queue"] if self._next.get((item["kind"], item["id"]), 0.0) <= now]
        if not due:
            return
        known = {(kind, r["id"]): r for kind in ("down", "up") for r in self.state[kind]}
        async with self.client() as client:
            await asyncio.gather(*(self._one(item, known.get((item["kind"], item["id"])), client) for item in due))

    async def _one(self, item: dict[str, Any], request: dict[str, Any] | None, client: Any) -> None:
        key = (item["kind"], item["id"])
        error = await post(request, client) if request else None  # kanał usunięty w panelu: nie ma czego wysyłać
        if error:
            self.errors[request["name"]] = error
            logger.warning(tr("gw.log.watchdog_send_failed", name=request["name"], error=error))
        elif request:
            self.errors.pop(request["name"], None)
        tries = item["tries"] + 1
        again = bool(error) and tries < MAX_TRIES
        self._next[key] = self.clock() + min(tries * 30, MAX_WAIT)

        def queue(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
            rest = [i for i in items if (i["kind"], i["id"]) != key]
            if again and len(rest) < len(items):  # w trakcie wysyłki panel mógł wrócić i podmienić kolejkę
                rest.append({**item, "tries": tries})
            return rest

        self.state.mutate("queue", queue)
        if request and not error and item["kind"] == "down":
            if self.state["alarm"]:
                self.state.mutate("alarm", lambda alarm: {**alarm, "told": [*alarm["told"], item["id"]]})
            else:  # panel wrócił, zanim ta wiadomość doszła
                self._next.pop(("up", item["id"]), None)
                self.state.mutate("queue", lambda items: [*items, {"id": item["id"], "kind": "up", "tries": 0}])

    async def run(self) -> None:
        while True:
            await asyncio.sleep(TICK)
            try:
                await self.tick()
            except Exception as exc:  # noqa: BLE001 — pętla nie może paść
                logger.error(f"watchdog: {type(exc).__name__}")
