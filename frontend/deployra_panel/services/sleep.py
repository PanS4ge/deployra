"""Usypianie aplikacji: strona bez odwiedzin zatrzymuje się i oddaje pamięć, a pierwsze wejście ją budzi.

O ostatnim ruchu mówi bramka (`/api/activity`), a roboty się nie liczą. Zasypianie: najpierw bramka zaczyna pokazywać stronę
budzenia, potem kontener się zatrzymuje, więc nikt nie zobaczy błędu. Budzenie: panel stale czeka na `/api/wake` bramki, uruchamia
kontener, sprawdza, że odpowiada, i przywraca zwykły ruch, a strona budzenia sama otwiera aplikację.

Uśpiona aplikacja ma `apps.status = 'sleeping'`. Zatrzymana ręcznie (`stopped`) nie budzi się od wejścia na stronę.
"""

from __future__ import annotations

import asyncio
import re
import time
from datetime import datetime
from typing import Any

import httpx
from loguru import logger

from deployra_common import i18n as i18n_core
from deployra_common.client import RemoteError

from ..i18n import t
from . import deploy, node_ingress, proxy_state, resources

ASLEEP = "sleeping"
SINCE = (5, 2, 0)  # wersja bramki, która umie usypianie
SCOPES = ("off", "chosen", "all")  # nic nie śpi / tylko wybrane aplikacje / wszystkie oprócz wyłączonych
MODES = ("", "on", "off")  # jak w ustawieniach / usypiaj / nigdy
MINUTES = (5, 10, 15, 30, 60, 120, 240, 720, 1440)
DEFAULT_MINUTES = 30
BUSY_CPU = 20.0  # % procesora: aplikacja coś liczy, choć nikt jej nie odwiedza
PER_TICK = 5  # tyle aplikacji zasypia najwyżej w jednej kontroli (każda to przeładowanie bramki)
START_TIMEOUT = 150.0
ERRORS = (RemoteError, httpx.HTTPError, LookupError, ValueError, OSError, asyncio.TimeoutError)

_LOCKS: dict[int, asyncio.Lock] = {}
_WAKING: set[int] = set()  # do odznaki „budzi się”
_TASKS: set[Any] = set()


# --- ustawienia ----------------------------------------------------------------------------------


def config(panel: Any) -> dict[str, Any]:
    saved = panel.db.setting("sleep_config") or {}
    scope = saved.get("scope")
    minutes = saved.get("minutes")
    return {"scope": scope if scope in SCOPES else "chosen", "minutes": minutes if minutes in MINUTES else DEFAULT_MINUTES}


async def save_config(panel: Any, scope: str, minutes: int) -> None:
    if scope not in SCOPES or minutes not in MINUTES:
        raise ValueError(t("msg.bad_data"))
    panel.db.set_setting("sleep_config", {"scope": scope, "minutes": minutes})
    await wake_unwanted(panel)


def choice(app: dict) -> dict[str, Any]:
    saved = app.get("sleep") or {}
    return {"mode": saved.get("mode") if saved.get("mode") in MODES else "", "minutes": saved.get("minutes") if saved.get("minutes") in MINUTES else None}


async def save_choice(panel: Any, app: dict, mode: str, minutes: int | None) -> None:
    if mode not in MODES or (minutes is not None and minutes not in MINUTES):
        raise ValueError(t("msg.bad_data"))
    panel.db.update("apps", app["id"], sleep={"mode": mode, "minutes": minutes})
    await wake_unwanted(panel)


def wanted(app: dict, conf: dict) -> bool:
    mode = choice(app)["mode"]
    return conf["scope"] != "off" and mode != "off" and (mode == "on" or conf["scope"] == "all")


def idle_minutes(app: dict, conf: dict) -> int:
    return choice(app)["minutes"] or conf["minutes"]


async def wake_unwanted(panel: Any) -> None:
    """Po wyłączeniu usypiania (wszędzie albo dla jednej aplikacji) uśpione aplikacje mają wrócić od razu."""
    conf = config(panel)
    for app in panel.db.fetchall("SELECT * FROM apps WHERE status = ?", [ASLEEP]):
        if not wanted(app, conf):
            start_wake(panel, app["id"])


# --- które aplikacje mogą spać ---------------------------------------------------------------------


def _points_at(app: dict, target: dict | None) -> bool:
    target = target or {}
    return bool(app.get("host_port")) and target.get("type") == "node" and target.get("node_id") == app["node_id"] and target.get("port") == app["host_port"]


def sites_of(app: dict, sites: list[dict]) -> list[dict]:
    """Hosty proxy, których ruch idzie do tej aplikacji (własny i dopisane ręcznie)."""
    return [s for s in sites if s["kind"] == "proxy" and (s["id"] == app.get("site_id") or s.get("app_id") == app["id"] or _points_at(app, s.get("target")))]


def blocked(panel: Any, app: dict, spec: Any = None, sites: list[dict] | None = None) -> str | None:
    """Dlaczego aplikacja nie może spać (None: może)."""
    if spec is None:
        try:
            spec, _ = deploy.load(panel, app)
        except (ValueError, KeyError):
            return t("sleep.no.unknown")
    sites = panel.db.all("sites") if sites is None else sites
    if spec.source.kind == "static" or spec.source.git_static_dir:
        return t("sleep.no.static")
    if not [s for s in sites_of(app, sites) if s["enabled"]]:
        return t("sleep.no.website")
    if spec.endpoint != "local":
        return t("sleep.no.lxc")
    if app.get("host_port") and panel.db.fetchone("SELECT id FROM streams WHERE node_id = ? AND upstream_port = ? AND enabled = 1", [app["node_id"], app["host_port"]]):
        return t("sleep.no.stream")
    if any(_points_at(app, loc.get("target")) for s in sites for loc in s.get("locations") or []):
        return t("sleep.no.shared")
    return None


def asleep_sites(panel: Any, sites: list[dict]) -> set[int]:
    """Hosty, które bramka ma teraz zastąpić stroną budzenia."""
    apps = panel.db.fetchall("SELECT * FROM apps WHERE status = ?", [ASLEEP])
    return {s["id"] for app in apps for s in sites_of(app, sites)}


# --- ruch na domenach --------------------------------------------------------------------------------


def _gateways(panel: Any) -> list[Any]:
    """Klienci bramek, przez które przechodzą strony (hub nie obsługuje ich, gdy jest bramka brzegowa)."""
    rows = [g for g in panel.gateways() if g.get("secret")]
    edge = panel.edge_row()
    if edge and edge.get("secret"):
        rows = [g for g in rows if g.get("role") != "hub"]
    clients = [panel.client_for_gateway(g) for g in rows] if rows else [panel.gateway_client()]
    return [c for c in clients if c]


async def visits(panel: Any) -> dict[str, Any] | None:
    """{"since": od kiedy bramki widzą ruch, "domains": {host: czas}}; None, gdy którejś nie da się zapytać (wtedy nic nie zasypia)."""
    clients = _gateways(panel)
    if not clients:
        return None
    since, domains = 0.0, {}
    for client in clients:
        try:
            data = await client.get("/api/activity", timeout=10)
        except (RemoteError, httpx.HTTPError):
            return None
        if not isinstance(data, dict) or not data.get("enabled"):
            return None
        since = max(since, float(data.get("since") or 0))
        for host, ts in (data.get("domains") or {}).items():
            domains[host] = max(ts, domains.get(host, 0.0))
    return {"since": since, "domains": domains}


def _covers(name: str, host: str) -> bool:
    return name == host or (name.startswith("*.") and host.partition(".")[2] == name[2:])


def last_visit(app: dict, sites: list[dict], seen: dict[str, Any]) -> float:
    names = [str(d).lower() for s in sites_of(app, sites) for d in s.get("domains") or []]
    found = [ts for host, ts in seen["domains"].items() if any(_covers(n, host) for n in names)]
    return max([app.get("last_visit_at") or 0.0, *found])


def _deployed_at(app: dict) -> float:
    try:
        return datetime.fromisoformat(str(app.get("last_deploy_at"))).timestamp()
    except ValueError:
        return 0.0


def _in_use(panel: Any, app: dict) -> bool:
    """Bez odwiedzin, ale zajęta: liczy coś, robi zadanie cykliczne, kopię albo się przenosi."""
    from . import standby

    usage = resources.app_usage(app)
    tasks = [r["id"] for r in panel.db.fetchall("SELECT id FROM scheduled_tasks WHERE app_id = ?", [app["id"]])]
    return bool((usage and (usage.get("cpu") or 0) >= BUSY_CPU) or any(i in panel.task_runs for i in tasks) or standby.busy(app["id"]))


async def tick(panel: Any) -> None:
    """Co minutę: usypia aplikacje bez odwiedzin i prostuje stan tych, które ktoś uruchomił poza panelem."""
    _notice_started(panel)
    conf = config(panel)
    apps = [a for a in panel.db.fetchall("SELECT * FROM apps WHERE status = 'running'") if wanted(a, conf)]
    if not apps:
        return
    seen = await visits(panel)
    if seen is None:
        return
    sites, moment, done = panel.db.all("sites"), time.time(), 0
    for app in apps:
        visit = last_visit(app, sites, seen)
        if visit - (app.get("last_visit_at") or 0) >= 60:
            panel.db.update("apps", app["id"], last_visit_at=visit)
        if moment - max(visit, seen["since"], _deployed_at(app)) < idle_minutes(app, conf) * 60 or blocked(panel, app, sites=sites) or _in_use(panel, app):
            continue
        try:
            await put_to_sleep(panel, app["id"])
        except Exception as exc:  # noqa: BLE001 — jedna aplikacja nie zatrzymuje pozostałych
            logger.warning(f"usypianie {app['slug']}: {type(exc).__name__}: {exc}")
        done += 1
        if done >= PER_TICK:
            return


def _notice_started(panel: Any) -> None:
    """Uśpiona według bazy, a jej kontener działa (restart serwera, ręczny start): to już zwykła działająca aplikacja."""
    from .uptime import app_containers

    changed = False
    for app in panel.db.fetchall("SELECT * FROM apps WHERE status = ?", [ASLEEP]):
        latest = resources.LATEST.get(app["node_id"]) or {}
        since = (app.get("slept") or {}).get("at") or 0
        if latest.get("ts", 0) < since + 90 or app["id"] in _WAKING:  # odczyt musi być wyraźnie późniejszy niż zaśnięcie
            continue
        mine = app_containers([c for c in latest.get("containers") or [] if c.get("name")], app)
        if mine and all(c.get("state") == "running" for c in mine):
            panel.db.update("apps", app["id"], status="running", slept=None, last_visit_at=time.time())
            changed = True
    if changed:
        _background(proxy_state.push(panel))


# --- zasypianie i budzenie ------------------------------------------------------------------------------


def _background(work: Any) -> Any:
    task = asyncio.ensure_future(work)
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)
    return task


def waking(app_id: int) -> bool:
    return app_id in _WAKING


async def _containers(panel: Any, node: dict, app: dict) -> list[dict]:
    from .uptime import app_containers

    return app_containers(await panel.node_client(node).get("/api/containers"), app)


async def _power(panel: Any, node: dict, app: dict, spec: Any, running: bool) -> None:
    """Uruchamia albo zatrzymuje kontenery aplikacji i sprawdza, że to się udało (stack: przez compose, dla kolejności usług)."""
    client = panel.node_client(node)
    if spec.source.kind == "compose":
        started = await client.post(f"/api/apps/{spec.slug}/power", json={"kind": "compose", "running": running})
        job_id, deadline = started["job"]["id"], time.monotonic() + START_TIMEOUT
        while time.monotonic() < deadline:
            job = await client.get(f"/api/jobs/{job_id}")
            if job.get("status") == "error":
                raise LookupError(job.get("error") or t("msg.remote_job_failed"))
            if job.get("status") == "ok":
                break
            await asyncio.sleep(0.5)
    else:
        for item in await _containers(panel, node, app):
            if (item.get("state") == "running") != running:
                await client.post(f"/api/containers/{item['id']}/action/{'start' if running else 'stop'}", timeout=60)
    mine = await _containers(panel, node, app)
    if not mine:
        raise LookupError(t("uptime.msg.container_missing"))
    if running and not any(c.get("state") == "running" for c in mine):
        raise LookupError(t("sleep.did_not_start"))
    if not running and any(c.get("state") == "running" for c in mine):
        raise LookupError(t("sleep.did_not_stop"))


async def _ready(panel: Any, node: dict, app: dict) -> None:
    """Czeka, aż aplikacja zacznie odpowiadać. Gdy się nie doczeka, trudno: bramka pokaże „zaraz wracamy”."""
    client, host = panel.gateway_client(), panel.node_upstream_host(node)
    deadline = time.monotonic() + START_TIMEOUT
    while time.monotonic() < deadline:
        try:
            if client and host and app.get("host_port") and not node_ingress.enabled(node):
                domain = next((d for d in app.get("domains") or [] if not d.startswith("*.")), None)
                result = await client.post("/api/check", json={"url": f"http://{host}:{app['host_port']}/", "host": domain}, timeout=15)
                if result.get("status") and result["status"] not in (502, 503, 504):
                    return
            else:  # za wspólnym wejściem węzła port aplikacji jest zamknięty, więc zostaje stan kontenera
                mine = await _containers(panel, node, app)
                if mine and all("starting" not in (c.get("status") or "") for c in mine if c.get("state") == "running"):
                    await asyncio.sleep(1)
                    return
        except (RemoteError, httpx.HTTPError):
            return
        await asyncio.sleep(0.5)


async def _push(panel: Any) -> None:
    result = await proxy_state.push(panel)
    if result.get("status") not in ("applied", "written"):
        raise LookupError(proxy_state.push_message(result)[0])


async def put_to_sleep(panel: Any, app_id: int) -> None:
    async with _LOCKS.setdefault(app_id, asyncio.Lock()):
        app = panel.db.get("apps", app_id)
        if not app or app["status"] != "running":
            return
        reason, node = blocked(panel, app), panel.node(app["node_id"])
        if reason or not node:
            raise ValueError(reason or t("msg.app_node_missing"))
        spec, _ = deploy.load(panel, app)
        usage = resources.app_usage(app) or {}
        panel.db.update("apps", app_id, status=ASLEEP, slept={"at": time.time(), "mem": usage.get("mem")})
        try:
            await _push(panel)
            await _power(panel, node, app, spec, False)
        except ERRORS:
            if panel.db.get("apps", app_id)["status"] == ASLEEP:
                panel.db.update("apps", app_id, status="running", slept=None)
                await proxy_state.push(panel)
            raise
        logger.info(t("sleep.log.asleep", app=app["name"]))


async def wake(panel: Any, app_id: int) -> bool:
    """Budzi aplikację; True, gdy działa. Kto przyjdzie w trakcie, czeka na to samo budzenie."""
    async with _LOCKS.setdefault(app_id, asyncio.Lock()):
        app = panel.db.get("apps", app_id)
        if not app or app["status"] != ASLEEP:
            return bool(app) and app["status"] == "running"
        _WAKING.add(app_id)
        started = time.monotonic()
        try:
            node = panel.node(app["node_id"])
            if not node:
                raise LookupError(t("msg.app_node_missing"))
            spec, _ = deploy.load(panel, app)
            await _power(panel, node, app, spec, True)
            await _ready(panel, node, app)
            problem = None
        except ERRORS as exc:
            problem = t("sleep.wake_failed", error=getattr(exc, "detail", None) or str(exc) or type(exc).__name__)
        finally:
            _WAKING.discard(app_id)
        if panel.db.get("apps", app_id)["status"] == ASLEEP:  # w tym czasie ktoś mógł ją wdrożyć albo zatrzymać
            panel.db.update("apps", app_id, status="error" if problem else "running", last_error=problem, slept=None, last_visit_at=time.time())
        await proxy_state.push(panel)
        if problem:
            await _tell_failed(panel, app, problem)
        else:
            logger.info(t("sleep.log.awake", app=app["name"], seconds=round(time.monotonic() - started, 1)))
        return not problem


async def _tell_failed(panel: Any, app: dict, problem: str) -> None:
    from . import alerts
    from .notify import Message

    logger.warning(f"{app['slug']}: {problem}")
    await alerts.event(panel, "app_wake_failed", Message(t("alerts.title.app_wake_failed", name=app["name"]), problem, "err"))


def start_wake(panel: Any, app_id: int) -> Any:
    return _background(wake(panel, app_id))


async def ensure_awake(panel: Any, app_id: int) -> None:
    """Przed zadaniem cyklicznym albo kopią bazy z kontenera. Potem aplikacja zaśnie znowu, gdy minie jej czas."""
    app = panel.db.get("apps", app_id)
    if app and app["status"] == ASLEEP and not await wake(panel, app_id):
        raise LookupError(t("sleep.wake_failed", error=app["name"]))


async def wake_for_container(panel: Any, node: dict, name: str) -> None:
    """Kopia bazy, której kontener należy do uśpionej aplikacji (np. baza w stacku razem ze stroną)."""
    asleep = {a["slug"]: a for a in panel.db.fetchall("SELECT * FROM apps WHERE status = ? AND node_id = ?", [ASLEEP, node["id"]])}
    if not asleep:
        return
    for item in await panel.node_client(node).get("/api/containers"):
        app = asleep.get(item.get("app") or "") or asleep.get(item.get("stack") or "")
        if item.get("name") == name and app:
            await ensure_awake(panel, app["id"])
            return


async def container_action(panel: Any, app: dict, action: str) -> None:
    """Ktoś ręcznie uruchomił albo zatrzymał uśpioną aplikację: strona budzenia ma zniknąć z jej domeny."""
    if app["status"] != ASLEEP:
        return
    status = "running" if action in ("start", "restart", "unpause") else "paused" if action == "pause" else "stopped"
    panel.db.update("apps", app["id"], status=status, slept=None, last_visit_at=time.time())
    await proxy_state.push(panel)


# --- czekanie na wejścia ------------------------------------------------------------------------------------


async def _listen(panel: Any, client: Any) -> None:
    """Długie zapytania do jednej bramki: odpowiada w chwili, gdy ktoś wejdzie na uśpioną stronę."""
    while True:
        asleep = panel.db.fetchall("SELECT * FROM apps WHERE status = ?", [ASLEEP])
        if not asleep:
            await asyncio.sleep(2)
            continue
        try:
            domains = (await client.get("/api/wake?wait=25", timeout=40))["domains"]
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — bramka się restartuje albo jest za stara; próbujemy dalej
            logger.debug(f"budzenie: {type(exc).__name__}: {exc}")
            await asyncio.sleep(5)
            continue
        if domains:
            wake_domains(panel, domains)


def wake_domains(panel: Any, domains: list[str]) -> list[int]:
    sites = panel.db.all("sites")
    hit = []
    for app in panel.db.fetchall("SELECT * FROM apps WHERE status = ?", [ASLEEP]):
        names = {str(d).lower() for s in sites_of(app, sites) for d in s.get("domains") or []}
        if names & set(domains) and app["id"] not in _WAKING:
            start_wake(panel, app["id"])
            hit.append(app["id"])
    return hit


async def loop(panel: Any) -> None:
    """Pilnuje, żeby każda bramka miała swoje oczekujące zapytanie (bramki mogą dojść i zniknąć)."""
    i18n_core.current.set(panel.default_language or i18n_core.DEFAULT)
    listeners: dict[int, tuple[Any, Any]] = {}
    try:
        while True:
            clients = {id(c): c for c in _gateways(panel)}
            for key in [k for k, (_, task) in listeners.items() if k not in clients or task.done()]:
                listeners.pop(key)[1].cancel()
            for key, client in clients.items():
                if key not in listeners:
                    listeners[key] = (client, asyncio.create_task(_listen(panel, client)))
            await asyncio.sleep(10)
    finally:
        for _, task in listeners.values():
            task.cancel()


def label(minutes: int) -> str:
    """„30 min”, „2 godz.” — do list wyboru."""
    return t("sleep.minutes", n=minutes) if minutes < 60 else t("sleep.hours", n=minutes // 60)


def parse_minutes(value: Any) -> int | None:
    text = str(value or "")
    return int(text) if re.fullmatch(r"\d{1,5}", text) and text != "0" else None
