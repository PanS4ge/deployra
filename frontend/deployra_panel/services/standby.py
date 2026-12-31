"""Zapasowy węzeł: gotowa, zatrzymana kopia aplikacji na drugim serwerze. Gdy główny zniknie, bramka przełącza na nią domenę.

- Kopia powstaje tak jak przy przenoszeniu (paczka z plikami i zwykłe wdrożenie), tylko oryginał cały czas działa, a kontener
  kopii zostaje zatrzymany (`AppSpec.cold`). Odświeża się po każdym wdrożeniu i co `sync_hours` godzin.
- Przełączenie zamienia role węzłów: `apps.node_id` ↔ `app_standby.node_id`. Węzeł, który padł, staje się zapasowym.
- Gdy wraca, jego stara wersja jest zatrzymywana, a pliki odświeżane z tej, która działała w międzyczasie. To, co na nim
  leżało, zostaje obok jako `.bak-…`: mogły tam być zapisy, których kopia nie zdążyła dostać.
- Z `auto_back` aplikacja wraca na swój węzeł (`home_node_id`), kiedy ten działa już spokojnie kilka minut.

Tylko aplikacje bez wolumenów i bez compose, bo kopia bazy sprzed kilku godzin po cichu cofnęłaby dane. O tym, że węzeł padł,
nie rozstrzyga sam panel: jeśli bramka dalej widzi aplikację, to zerwane jest tylko połączenie z panelem.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx
from loguru import logger

from deployra_common.client import RemoteError
from deployra_common.jobs import Job, JobFailed
from deployra_common.schemas import AppSpec

from ..db import now
from ..i18n import t
from . import alerts, deploy, env_groups, migrate, node_ingress, proxy_state, relay, remote_build, resources
from .notify import Message

SINCE = (5, 1, 0)  # węzeł umie trzymać zatrzymaną kopię (zaktualizować przy wydaniu)
MINUTES = (2, 3, 5, 10, 15, 30)
HOURS = (1, 6, 12, 24, 168)
BACK_AFTER = 600  # s spokojnej pracy węzła, zanim aplikacja na niego wróci
RETRY = 900  # s przerwy po nieudanym odświeżeniu
SYNC_LIMIT = 3 * 3600  # s; węzeł, który padł w trakcie, nie może trzymać zadania bez końca
ASLEEP = ("new", "stopped", "paused", "sleeping")  # aplikacji zatrzymanej przez człowieka nie uruchamiamy gdzie indziej

ERRORS = (JobFailed, RemoteError, httpx.HTTPError, OSError, LookupError, ValueError, asyncio.TimeoutError)

_DOWN: dict[int, float] = {}  # węzeł → od kiedy nie odpowiada
_UP: dict[int, float] = {}  # węzeł → od kiedy odpowiada bez przerwy
_RUNNING: dict[int, tuple[str, Job]] = {}  # aplikacja → (sync | switch, zadanie)
_SYNC: dict[int, asyncio.Task] = {}
_WAIT: dict[int, float] = {}  # aplikacja → kiedy najwcześniej spróbować znowu


def _reason(exc: BaseException) -> str:
    if isinstance(exc, (asyncio.TimeoutError, httpx.HTTPError)) and not str(exc):
        return t("msg.node_not_responding")
    return str(getattr(exc, "detail", None) or exc or type(exc).__name__)


def row_for(panel: Any, app_id: int) -> dict[str, Any] | None:
    return panel.db.get("app_standby", app_id, key="app_id")


def protected(panel: Any) -> set[tuple[int, int]]:
    """(węzeł, aplikacja) kopii, których nie wolno sprzątnąć jako pozostałości po przenoszeniu."""
    return {(r["node_id"], r["app_id"]) for r in panel.db.fetchall("SELECT node_id, app_id FROM app_standby")}


def blocked(spec: AppSpec, options: dict) -> str | None:
    """Dlaczego aplikacja nie może mieć kopii (None: może)."""
    if not migrate.auto_capable(spec):
        return t("standby.only_stateless")
    if (options.get("vpn") or {}).get("on"):  # dwa tunele z tym samym kluczem przerywałyby sobie połączenie
        return t("standby.no_vpn")
    return None


def busy(app_id: int) -> tuple[str, Job] | None:
    running = _RUNNING.get(app_id)
    if running and running[1].done:
        _RUNNING.pop(app_id, None)
        return None
    return running


def _start(panel: Any, app: dict, what: str, title: str, work: Any) -> Job:
    if busy(app["id"]):
        raise ValueError(t("standby.busy"))
    job = panel.jobs.start("standby", title, work)
    _RUNNING[app["id"]] = (what, job)
    return job


# --- włączanie i wyłączanie ----------------------------------------------------------------------


def candidates(panel: Any, app: dict) -> list[dict[str, Any]]:
    """Inne sparowane węzły; `old` — za stara wersja."""
    nodes = panel.db.fetchall("SELECT * FROM nodes WHERE status = 'paired' AND id != ? ORDER BY name", [app["node_id"]])
    out = []
    for node in nodes:
        latest = resources.LATEST.get(node["id"]) or {}
        fresh = time.time() - latest.get("ts", 0) < 180
        out.append({"node": node, "old": not deploy.node_since(node, SINCE), "free": resources.free_mb(latest.get("host") or {}) if fresh else None})
    return out


async def enable(panel: Any, app: dict, node_id: int, minutes: int, sync_hours: int, auto_back: bool) -> Job | None:
    """Włącza kopię albo zmienia jej ustawienia. Zwraca zadanie, jeśli trzeba ją postawić od nowa."""
    spec, options = deploy.load(panel, app)
    problem = blocked(spec, options)
    if problem:
        raise ValueError(problem)
    if minutes not in MINUTES or sync_hours not in HOURS:
        raise ValueError(t("msg.bad_data"))
    if app["status"] == "new":
        raise ValueError(t("standby.deploy_first"))
    row = row_for(panel, app["id"])
    values = {"minutes": minutes, "sync_hours": sync_hours, "auto_back": int(auto_back)}
    if row and row["node_id"] == node_id:
        panel.db.update("app_standby", row["id"], **values)
        return None
    node = panel.node(node_id)
    if not node or node["status"] != "paired":
        raise ValueError(t("msg.pick_paired_node"))
    if node_id == app["node_id"]:
        raise ValueError(t("standby.same_node"))
    for each in (node, panel.node(app["node_id"]) or {}):  # po awarii role się zamieniają, więc kopię musi umieć trzymać każdy z nich
        if not deploy.node_since(each, SINCE):
            raise ValueError(t("standby.old_node", node=each.get("name", "?"), version=".".join(map(str, SINCE))))
    problem = await resources.capacity_problem(panel, node, spec.memory_mb)
    if problem:
        raise ValueError(problem)
    if busy(app["id"]):
        raise ValueError(t("standby.busy"))
    former = dict(row) if row else None
    fresh = {**values, "node_id": node_id, "home_node_id": app["node_id"], "port": None, "state": "new", "error": None, "synced_at": None,
             "switched_at": None}  # fmt: skip
    if row:
        panel.db.update("app_standby", row["id"], **fresh)
    else:
        panel.db.insert("app_standby", app_id=app["id"], created_at=now(), **fresh)

    async def work(job: Job) -> None:
        if former:
            await _drop_copy(panel, job, app, former)
        await sync(panel, job, app["id"])

    _WAIT.pop(app["id"], None)
    return _start(panel, app, "sync", t("standby.job_sync", app=app["slug"], node=node["name"]), work)


async def _drop_copy(panel: Any, job: Job, app: dict, row: dict) -> None:
    node = panel.node(row["node_id"])
    if not node or node["status"] != "paired" or node["id"] == app["node_id"]:
        return
    # na węźle, który padł i jeszcze nie został odświeżony, mogą leżeć nowsze pliki niż w kopii
    body = {"delete_data": row["state"] != "switched"}
    try:
        await asyncio.wait_for(relay.start_and_follow(panel.node_client(node), f"/api/apps/{app['slug']}/remove", body, job, "  "), 300)
    except ERRORS as exc:
        job.log(t("move.old_cleanup_failed", node=node["name"], error=_reason(exc)))


def disable(panel: Any, app: dict) -> Job | None:
    row = row_for(panel, app["id"])
    if not row:
        return None
    if busy(app["id"]):
        raise ValueError(t("standby.busy"))
    panel.db.delete("app_standby", row["id"])
    node = panel.node(row["node_id"]) or {"name": "?"}
    return _start(panel, app, "sync", t("standby.job_off", app=app["slug"], node=node["name"]), lambda job: _drop_copy(panel, job, app, row))


async def forget(panel: Any, job: Job, app: dict) -> None:
    """Usuwana aplikacja: jej kopia też znika."""
    row = row_for(panel, app["id"])
    if row:
        panel.db.delete("app_standby", row["id"])
        await _drop_copy(panel, job, app, row)


def after_deploy(panel: Any, app_id: int) -> None:
    """Nowa wersja aplikacji: kopia jest już starsza. Odświeży ją najbliższe `tick`, więc seria wdrożeń daje jedno odświeżenie."""
    panel.db.execute("UPDATE app_standby SET state = 'stale' WHERE app_id = ? AND state = 'ready'", [app_id])
    _WAIT.pop(app_id, None)


# --- odświeżanie kopii ---------------------------------------------------------------------------


def start_sync(panel: Any, app: dict) -> Job:
    row = row_for(panel, app["id"])
    if not row:
        raise ValueError(t("standby.off_now"))
    node = panel.node(row["node_id"]) or {"name": "?"}
    return _start(panel, app, "sync", t("standby.job_sync", app=app["slug"], node=node["name"]), lambda job: sync(panel, job, app["id"]))


async def sync(panel: Any, job: Job, app_id: int, report: bool = True) -> None:
    """Odświeża kopię; błąd nie wyłącza poprzedniej, tylko zostaje zapisany i pokazany na stronie aplikacji."""
    task = asyncio.ensure_future(_sync(panel, job, app_id))
    _SYNC[app_id] = task
    try:
        await asyncio.wait_for(asyncio.shield(task), SYNC_LIMIT)
        _WAIT.pop(app_id, None)
    except asyncio.CancelledError:
        if not task.cancelled():  # zamykany jest cały panel
            task.cancel()
            raise
        raise JobFailed(t("standby.interrupted")) from None
    except ERRORS as exc:
        task.cancel()
        _WAIT[app_id] = time.time() + RETRY
        if report:
            await _sync_failed(panel, app_id, _reason(exc))
        raise JobFailed(t("standby.sync_failed", error=_reason(exc))) from exc
    finally:
        _SYNC.pop(app_id, None)


async def _sync_failed(panel: Any, app_id: int, reason: str) -> None:
    row, app = row_for(panel, app_id), panel.db.get("apps", app_id)
    if not row or not app:
        return
    panel.db.update("app_standby", row["id"], error=reason[:500], **({} if row["synced_at"] else {"state": "error"}))
    if not row["error"]:  # raz na serię niepowodzeń
        node = (panel.node(row["node_id"]) or {}).get("name", "?")
        await alerts.event(panel, "app_failover", Message(t("standby.title_sync_failed", app=app["name"]),
                                                          t("standby.event_sync_failed", app=app["name"], node=node, error=reason), "warn"))  # fmt: skip


def _copy_spec(panel: Any, app: dict, spec: AppSpec, cold: bool) -> AppSpec:
    """Ta sama aplikacja, ale port wybiera zapasowy węzeł: na nim ten sam może być zajęty (bez domeny musi się zgadzać)."""
    from . import git_deploy

    spec = git_deploy.with_token(panel, app, env_groups.effective(panel, app["id"], spec))  # prywatne repozytorium też musi się pobrać
    return spec.model_copy(update={"cold": cold, "zero_downtime": False, "host_port": None if spec.domains else spec.host_port})


async def _sync(panel: Any, job: Job, app_id: int) -> None:
    row, app = row_for(panel, app_id), panel.db.get("apps", app_id)
    if not row or not app:
        raise JobFailed(t("standby.off_now"))
    spec, options = deploy.load(panel, app)
    problem = blocked(spec, options)
    if problem:
        raise JobFailed(problem)
    source, target = panel.node(app["node_id"]), panel.node(row["node_id"])
    if not source or source["status"] != "paired":
        raise JobFailed(t("move.source_down"))
    if not target or target["status"] != "paired":
        raise JobFailed(t("msg.pick_paired_node"))
    slug, kind = spec.slug, spec.source.kind
    src, dst = panel.node_client(source), panel.node_client(target)
    returned = row["state"] == "switched"
    job.log(t("standby.syncing", app=app["name"], source=source["name"], target=target["name"]))
    if returned and kind != "static":  # wrócił węzeł, który padł: jego stara wersja nie może działać obok obecnej
        await relay.start_and_follow(dst, f"/api/apps/{slug}/power", {"kind": kind, "running": False}, job, "  ")
    if kind in ("static", "runtime"):  # obraz i Git nie mają plików na dysku węzła, kopię stawia samo wdrożenie
        body = {"spec": spec.model_dump(mode="json"), "stop": False}
        exported = await relay.start_and_follow(src, f"/api/apps/{slug}/export", body, job, "  ")
        remote_id = await migrate._carry(src, dst, exported["result"]["transfer"], panel.config.data_dir / "uploads", job)
        await relay.start_and_follow(dst, f"/api/apps/{slug}/import", {"transfer": remote_id, "replace": not returned}, job, "  ")
    copy = await remote_build.prepare(panel, job, app, _copy_spec(panel, app, spec, cold=True), target, copy=True)
    remote = await relay.start_and_follow(dst, "/api/apps/deploy", copy.model_dump(mode="json"), job, "  ")
    latest = panel.db.get("apps", app_id)
    if not latest or not row_for(panel, app_id):
        return
    state = "ready" if latest["last_deploy_at"] == app["last_deploy_at"] else "stale"  # w trakcie wdrożono nową wersję
    panel.db.update("app_standby", row["id"], port=(remote.get("result") or {}).get("host_port"), state=state, error=None, synced_at=time.time())
    job.log(t("standby.synced", node=target["name"]))


# --- przełączanie --------------------------------------------------------------------------------


def start_switch(panel: Any, app: dict, reason: str = "manual") -> Job:
    row = row_for(panel, app["id"])
    if not row or not row["synced_at"]:
        raise ValueError(t("standby.no_copy"))
    node = panel.node(row["node_id"]) or {"name": "?"}
    title = t("standby.job_switch", app=app["slug"], node=node["name"])
    return _start(panel, app, "switch", title, lambda job: switch(panel, job, app["id"], reason))


async def switch(panel: Any, job: Job, app_id: int, reason: str = "manual") -> dict[str, Any]:
    """Przełącza aplikację na kopię. `reason`: manual (ktoś kliknął), back (powrót na swój węzeł), down (węzeł nie odpowiada)."""
    row, app = row_for(panel, app_id), panel.db.get("apps", app_id)
    if not row or not app or not row["synced_at"]:
        raise JobFailed(t("standby.no_copy"))
    old, new = panel.node(app["node_id"]), panel.node(row["node_id"])
    if not new or new["status"] != "paired":
        raise JobFailed(t("msg.pick_paired_node"))
    spec, options = deploy.load(panel, app)
    slug, kind = spec.slug, spec.source.kind
    dst = panel.node_client(new)
    planned = reason != "down"
    try:
        if planned:  # główny działa, więc najpierw świeża kopia
            await sync(panel, job, app_id, report=False)
            row = row_for(panel, app_id) or row
        job.log(t("standby.switching", app=app["name"], source=old["name"] if old else "?", target=new["name"]))
        port = await asyncio.wait_for(_wake(panel, job, new, app, spec, row["port"]), 1200)
        if planned:
            await _ready(panel, new, spec, port)
        await _swap(panel, job, app, row, new, port, options)
    except ERRORS as exc:
        reason_text = _reason(exc)
        if kind != "static":
            try:  # dwie działające kopie naraz (np. bota) są gorsze niż żadna zmiana
                await asyncio.wait_for(relay.start_and_follow(dst, f"/api/apps/{slug}/power", {"kind": kind, "running": False}, job, "  "), 120)
            except ERRORS as stop_exc:
                job.log("  " + _reason(stop_exc))
        await _switch_failed(panel, app, row, new, reason_text)
        raise JobFailed(t("standby.switch_failed", error=reason_text)) from exc
    _WAIT.pop(app_id, None)
    if reason == "manual":  # świadoma zmiana: nowy węzeł staje się „swoim”, więc aplikacja nie wróci sama
        panel.db.update("app_standby", row["id"], home_node_id=new["id"])
    if planned and old and kind != "static":
        try:
            await relay.start_and_follow(panel.node_client(old), f"/api/apps/{slug}/power", {"kind": kind, "running": False}, job, "  ")
        except ERRORS as exc:  # zatrzyma ją odświeżenie kopii
            job.log("  " + _reason(exc))
    from . import guest

    await guest.after_move(panel, job, app_id)
    job.log(t("move.done", app=app["name"], target=new["name"]))
    names = {"app": app["name"], "source": old["name"] if old else "?", "target": new["name"]}
    await alerts.event(panel, "app_failover", Message(t("alerts.title.app_failover", name=app["name"]), t(f"standby.event_{reason}", **names),
                                                      "err" if reason == "down" else "info"))  # fmt: skip
    return {"node_id": new["id"]}


async def _switch_failed(panel: Any, app: dict, row: dict, node: dict, reason: str) -> None:
    text = t("standby.switch_failed", error=reason)
    first = row["error"] != text[:500]
    _WAIT[app["id"]] = time.time() + RETRY  # dotyczy planowanych; gdy główny nie działa, próbujemy co minutę
    panel.db.update("app_standby", row["id"], error=text[:500])
    if first:  # powiadomienie wystarczy jedno
        await alerts.event(panel, "app_failover", Message(t("standby.title_switch_failed", app=app["name"]),
                                                          t("standby.event_switch_failed", app=app["name"], node=node["name"], error=reason), "err"))  # fmt: skip


async def _wake(panel: Any, job: Job, node: dict, app: dict, spec: AppSpec, port: int | None) -> int | None:
    """Uruchamia kopię. Gdy ktoś usunął jej kontener, stawia ją od nowa z tego, co leży na węźle. Zwraca port."""
    if spec.source.kind == "static" or spec.source.git_static_dir:  # pliki cały czas podaje serwer stron węzła
        return port
    name, dst = f"app-{spec.slug}", panel.node_client(node)
    try:
        await relay.start_and_follow(dst, f"/api/apps/{spec.slug}/power", {"kind": spec.source.kind, "running": True}, job, "  ")
        await asyncio.sleep(2)
        listed = await dst.get("/api/containers")
        if not isinstance(listed, list) or any(c.get("name") == name and c.get("state") == "running" for c in listed):
            return port
    except (JobFailed, RemoteError) as exc:
        job.log("  " + _reason(exc))
    job.log(t("standby.rebuilding"))
    copy = await remote_build.prepare(panel, job, app, _copy_spec(panel, app, spec, cold=False), node, copy=True, fallback=True)
    remote = await relay.start_and_follow(dst, "/api/apps/deploy", copy.model_dump(mode="json"), job, "  ")
    return (remote.get("result") or {}).get("host_port") or port


async def _ready(panel: Any, node: dict, spec: AppSpec, port: int | None, seconds: float = 30) -> None:
    """Przed planowanym przełączeniem czeka, aż kopia zacznie odpowiadać — oryginał nadal obsługuje ruch."""
    client, host = panel.gateway_client(), panel.node_upstream_host(node)
    if not spec.domains or not port or not client or not host or node_ingress.enabled(node):
        return
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            result = await client.post("/api/check", json={"url": f"http://{host}:{port}/", "host": spec.domains[0]})
        except (RemoteError, httpx.HTTPError):
            return
        if not isinstance(result, dict) or result.get("status") or "status" not in result:
            return
        await asyncio.sleep(1)


async def _swap(panel: Any, job: Job, app: dict, row: dict, new: dict, port: int | None, options: dict) -> None:
    """Zamiana ról węzłów w bazie i na bramce. Gdy bramka odmówi, wszystko zostaje po staremu."""
    site = panel.db.get("sites", app["site_id"]) if app.get("site_id") else None
    panel.db.update("apps", app["id"], node_id=new["id"], host_port=port, status="running", last_error=None)
    try:
        if app["domains"] and port:
            deploy._upsert_site(panel, app, new, port, options)
            await deploy._push(panel, job)
    except ERRORS:
        panel.db.update("apps", app["id"], node_id=app["node_id"], host_port=app["host_port"], status=app["status"], last_error=app["last_error"])
        if site:
            panel.db.update("sites", site["id"], target=site["target"])
            try:
                await proxy_state.push(panel)
            except ERRORS as exc:
                job.log("  " + _reason(exc))
        raise
    panel.db.update("app_standby", row["id"], node_id=app["node_id"], port=app["host_port"], state="switched", switched_at=time.time(), error=None)
    panel.db.execute("UPDATE monitors SET node_id = ? WHERE kind = 'app' AND ref_id = ?", [new["id"], app["id"]])


# --- kontrola co minutę --------------------------------------------------------------------------


async def _alive(panel: Any, node: dict) -> bool:
    if time.time() - (resources.LATEST.get(node["id"]) or {}).get("ts", 0) < 45:
        return True
    try:
        await asyncio.wait_for(panel.node_client(node).get("/api/info"), 10)
    except RemoteError:  # odpowiedział, choćby błędem
        return True
    except Exception:  # noqa: BLE001 — brak odpowiedzi w dowolnej postaci
        return False
    return True


async def primary_alive(panel: Any, app: dict) -> bool:
    node = panel.node(app["node_id"])
    return bool(node and node["status"] == "paired" and await _alive(panel, node))


async def _gateway_sees(panel: Any, node: dict, app: dict) -> bool | None:
    """Czy bramka dalej dosięga aplikacji na tym węźle. None — nie wiadomo (bramka nie odpowiada, więc i tak nie da się przełączyć)."""
    client, host = panel.gateway_client(), panel.node_upstream_host(node)
    port = node["ingress_port"] if node_ingress.enabled(node) else app.get("host_port")
    if not client or not host or not port:
        return None
    try:
        result = await asyncio.wait_for(client.post("/api/check", json={"url": f"http://{host}:{port}/", "host": app["domains"][0]}), 20)
    except Exception:  # noqa: BLE001
        return None
    return bool((result or {}).get("status"))


async def tick(panel: Any) -> None:
    rows = panel.db.all("app_standby")
    if not rows:
        return
    apps = {a["id"]: a for a in panel.db.all("apps")}
    wanted = {r["node_id"] for r in rows} | {apps[r["app_id"]]["node_id"] for r in rows if r["app_id"] in apps}
    nodes = {n["id"]: n for n in panel.db.all("nodes") if n["id"] in wanted and n["status"] == "paired"}
    answers = await asyncio.gather(*(_alive(panel, node) for node in nodes.values()))
    moment = time.time()
    for node_id, alive in zip(nodes, answers):
        (_UP if alive else _DOWN).setdefault(node_id, moment)
        (_DOWN if alive else _UP).pop(node_id, None)
    for row in rows:
        app = apps.get(row["app_id"])
        try:
            if not app:
                panel.db.delete("app_standby", row["id"])
            elif app["node_id"] in nodes and row["node_id"] in nodes:
                await _step(panel, app, row, nodes[app["node_id"]], nodes[row["node_id"]])
        except Exception as exc:  # noqa: BLE001 — jedna aplikacja nie zatrzymuje pozostałych
            logger.warning(f"zapasowy węzeł {(app or {}).get('slug')}: {type(exc).__name__}: {exc}")


async def _step(panel: Any, app: dict, row: dict, primary: dict, spare: dict) -> None:
    running = busy(app["id"])
    moment = time.time()
    if primary["id"] in _DOWN:
        if moment - _DOWN[primary["id"]] < row["minutes"] * 60 or spare["id"] in _DOWN or not row["synced_at"] or app["status"] in ASLEEP:
            return
        if app["domains"] and await _gateway_sees(panel, primary, app) is not False:
            return
        if running:  # odświeżanie z węzła, który właśnie zniknął, samo się nie skończy; przełączenie rusza przy następnej kontroli
            task = _SYNC.get(app["id"])
            if task:
                task.cancel()
            return
        start_switch(panel, app, "down")
        return
    if running or spare["id"] in _DOWN or _WAIT.get(app["id"], 0) > moment or app["status"] in ("new", "deploying"):
        return
    spec, options = deploy.load(panel, app)
    problem = blocked(spec, options)
    if problem:  # po zmianie ustawień aplikacja nie nadaje się już do kopiowania; stara kopia nadal może uratować domenę
        if row["error"] != problem:
            panel.db.update("app_standby", row["id"], error=problem, state=row["state"] if row["synced_at"] else "error")
        return
    due = moment - (row["synced_at"] or 0) >= row["sync_hours"] * 3600
    if row["state"] != "ready" or due:
        start_sync(panel, app)
    elif row["auto_back"] and spare["id"] == row["home_node_id"] and moment - _UP.get(spare["id"], moment) >= BACK_AFTER and app["status"] not in ASLEEP:
        start_switch(panel, app, "back")
