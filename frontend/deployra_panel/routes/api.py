"""API dla skryptów i GitHub Actions: `/api/v1`, token `Authorization: Bearer dpl_api_…` (Ustawienia → API).

Nie ma tu sesji ani ciasteczek, więc strona w przeglądarce administratora nic tędy nie zrobi. Token może tyle, ile zaznaczono przy jego
tworzeniu, i tylko tyle, ile jego właściciel może w tej chwili. Odpowiedzi i błędy to zawsze JSON.

Tu są zasady wspólne i proste trasy, a zmiany (aplikacje, projekty, stacki, kopie, proxy) w `api_manage.py`. Opis każdej trasy
składa `services/api_docs.py`; test pilnuje, żeby żadnej nie brakowało.
"""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from collections.abc import Callable
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse
from fastapi.routing import APIRoute

from pydantic import ValidationError

from deployra_common.client import RemoteError
from deployra_common.jobs import JobFailed

from ..context import Panel, get_panel
from ..i18n import t
from ..permissions import Permission, has
from ..services import app_versions, deploy, git_deploy, hours, metrics, projects, resources, tokens

NEEDS = {"deploy": Permission.ALLOW_DEPLOYMENT, "power": Permission.ALLOW_MODIFY_DOCKERS, "logs": Permission.ALLOW_SEEKING_CONTAINER,
         "manage": Permission.ALLOW_DEPLOYMENT_MODIFICATIONS, "env": Permission.ALLOW_DEPLOYMENT_MODIFICATIONS, "backup": Permission.ALLOW_DEPLOYMENT_MODIFICATIONS,
         "proxy": Permission.ALLOW_PROXY, "delete": Permission.ALLOW_DEPLOYMENT_DELETE}  # fmt: skip
MAX_WAIT = 50  # krócej niż limity bramki i Cloudflare; dłużej czeka się kolejnym pytaniem o zadanie
_JOBS: OrderedDict[str, tuple[int | None, int]] = OrderedDict()  # zadanie → (aplikacja, token), żeby token nie czytał cudzych zadań


class JsonRoute(APIRoute):
    """Wyjątki jako JSON: bez tego skrypt dostałby stronę HTML z błędem."""

    def get_route_handler(self) -> Callable:
        original = super().get_route_handler()

        async def handler(request: Request):
            try:
                return await original(request)
            except Busy as exc:
                return JSONResponse({"error": exc.detail, "job": exc.job_id}, status_code=409)
            except HTTPException as exc:
                status, message, headers = exc.status_code, str(exc.detail), exc.headers
            except RequestValidationError as exc:
                fields = sorted({".".join(str(p) for p in e["loc"][1:]) or str(e["loc"][0]) for e in exc.errors()})
                status, message, headers = 422, t("api.bad_fields", fields=", ".join(fields)[:300]), None
            except ValidationError as exc:
                status, message, headers = 400, _errors(exc), None
            except RemoteError as exc:
                status, message, headers = (exc.status if exc.status in (400, 404, 409) else 502), t("msg.remote_error", detail=exc.detail), None
            except httpx.HTTPError:
                status, message, headers = 504, t("msg.offline"), None
            except (LookupError, ValueError, JobFailed) as exc:
                status, message, headers = 409, str(exc), None
            return JSONResponse({"error": message}, status_code=status, headers=headers)

        return handler


router = APIRouter(prefix="/api/v1", route_class=JsonRoute)


def _errors(exc: ValidationError) -> str:
    return "\n".join(f"{'.'.join(str(p) for p in e['loc'] if p != 'source')}: {e['msg'].removeprefix('Value error, ')}" for e in exc.errors())


def require_scope(scope: str | None) -> Callable[..., dict[str, Any]]:
    def dependency(request: Request, panel: Panel = Depends(get_panel)) -> dict[str, Any]:
        scheme, _, raw = request.headers.get("Authorization", "").partition(" ")
        user = tokens.verify_token(panel, raw.strip(), tokens.API_PREFIX) if scheme.lower() == "bearer" else None
        if not user or user.get("scoped"):
            raise HTTPException(401, t("api.bad_token"), headers={"WWW-Authenticate": "Bearer"})
        request.state.user, request.state.is_token_auth = user, True  # do dziennika zdarzeń
        if scope and scope not in user["scopes"]:
            raise HTTPException(403, t("api.no_scope", scope=scope))
        if (scope in NEEDS and not has(user, NEEDS[scope])) or not has(user, Permission.ALLOW_MCP):
            raise HTTPException(403, t("api.owner_cannot"))
        return user

    dependency.scope = scope  # type: ignore[attr-defined]  # czyta to dokumentacja
    return dependency


READ, DEPLOY, LOGS, SWITCH, METRICS = (Depends(require_scope(name)) for name in ("read", "deploy", "logs", "power", "metrics"))
MANAGE, ENV, BACKUP, PROXY, DELETE = (Depends(require_scope(name)) for name in ("manage", "env", "backup", "proxy", "delete"))


def whole(user: dict) -> None:
    """Rzeczy wspólne dla całego panelu są tylko dla tokenu bez ograniczenia do aplikacji."""
    if user["app_ids"] is not None:
        raise HTTPException(403, t("api.only_apps"))


def owner_can(user: dict, permission: Permission) -> None:
    if not has(user, permission):
        raise HTTPException(403, t("api.owner_cannot"))


def ready_node(panel: Panel, node_id: int) -> dict[str, Any]:
    node = panel.node(node_id)
    if not node or node["status"] != "paired":
        raise HTTPException(409, t("msg.node_not_responding"))
    return node


def _allowed(user: dict, app_id: int) -> bool:
    return user["app_ids"] is None or app_id in user["app_ids"]


def _app(panel: Panel, user: dict, ref: str) -> dict[str, Any]:
    """Aplikacja po numerze albo nazwie z adresu; spoza listy tokenu wygląda jak nieistniejąca."""
    app = panel.db.get("apps", ref, key="slug") or (panel.db.get("apps", int(ref)) if ref.isdigit() and len(ref) < 10 else None)
    if not app or not _allowed(user, app["id"]):
        raise HTTPException(404, t("msg.no_app"))
    return app


def _view(panel: Panel, app: dict[str, Any]) -> dict[str, Any]:
    node = panel.node(app["node_id"])
    project = projects.of(panel, projects.APP, app["id"])
    return {"id": app["id"], "slug": app["slug"], "name": app["name"], "kind": app["kind"], "status": app["status"], "domains": app.get("domains") or [],
            "node": node["name"] if node else None, "project": project["name"] if project else None, "last_deploy_at": app.get("last_deploy_at"),
            "last_error": app.get("last_error"), "last_job": app.get("last_job")}  # fmt: skip


def _details(panel: Panel, app: dict[str, Any], user: dict) -> dict[str, Any]:
    """Ustawienia bez sekretów: ze zmiennych same nazwy, a plik compose (bywają w nim hasła) tylko z prawem do zmiennych."""
    spec, options = deploy.load(panel, app)
    source = spec.source
    git = {"url": _plain_url(source.git_url), "branch": source.git_branch, "commit": git_deploy.settings(app).get("sha")} if source.git_url else None
    config = {"image": source.image, "runtime": source.runtime, "git": git, "container_port": spec.container_port, "host_port": app.get("host_port") or spec.host_port,
              "volumes": [f"{v.source}:{v.target}{':ro' if v.read_only else ''}" for v in spec.volumes], "memory_mb": spec.memory_mb, "cpus": spec.cpus,
              "health_path": spec.health_path, "zero_downtime": spec.zero_downtime, "https": bool(options.get("https")), "force_ssl": bool(options.get("force_ssl")),
              "env_keys": sorted(spec.env), "pinned": app_versions.pinned(spec, options) is not None}  # fmt: skip
    if source.compose and "env" in user["scopes"] and has(user, NEEDS["env"]):
        config["compose"] = source.compose
    return {**_view(panel, app), "config": config, "hours": hours.of(app), "usage": resources.app_usage(app)}


def _plain_url(url: str) -> str:
    """Adres repozytorium bez wpisanego w nim hasła."""
    scheme, mark, rest = url.partition("://")
    host, slash, path = rest.partition("/")
    return f"{scheme}{mark}{host.rpartition('@')[2]}{slash}{path}" if mark and scheme.startswith("http") else url


def _job_view(job: Any, user: dict) -> dict[str, Any]:
    out = {"id": job.id, "kind": job.kind, "title": job.title, "status": job.status, "done": job.done, "error": job.error, "created": job.created, "finished": job.finished}
    return {**out, "log": list(job.lines[-200:])} if "logs" in user["scopes"] and has(user, NEEDS["logs"]) else out


async def _wait(job: Any, seconds: int) -> None:
    until = time.monotonic() + max(0, min(seconds, MAX_WAIT))
    while not job.done and time.monotonic() < until:
        await asyncio.sleep(0.5)


async def started(user: dict, job: Any, wait: int = 0, app_id: int | None = None, **extra: Any) -> JSONResponse:
    """Odpowiedź po starcie zadania: 202, a gdy skończyło się w czasie `wait`, 200."""
    _JOBS[job.id] = (app_id, user["token_id"])
    while len(_JOBS) > 500:
        _JOBS.popitem(last=False)
    await _wait(job, wait)
    return JSONResponse({**extra, "job": job.id, "status": job.status, "error": job.error, "url": f"/api/v1/jobs/{job.id}"}, status_code=200 if job.done else 202)


def idle(panel: Panel, app: dict[str, Any]) -> None:
    """Drugie wdrożenie w trakcie pierwszego zepsułoby oba."""
    running = panel.jobs.get(app.get("last_job") or "")
    if running and running.kind in ("deploy", "rollback", "move") and not running.done:
        raise Busy(running.id)


class Busy(HTTPException):
    def __init__(self, job_id: str) -> None:
        super().__init__(409, t("api.already_deploying"))
        self.job_id = job_id


@router.get("")
def about(panel: Panel = Depends(get_panel), user: dict = Depends(require_scope(None))):
    """Czy token działa i co może."""
    slugs = None if user["app_ids"] is None else [a["slug"] for a in (panel.db.get("apps", i) for i in user["app_ids"]) if a]
    project = panel.db.get("projects", user["project_id"]) if user["project_id"] else None
    return {"token": user["token_name"], "scopes": sorted(user["scopes"]), "apps": slugs, "project": project["name"] if project else None}


@router.get("/apps")
def list_apps(status: str = "", project: str = "", panel: Panel = Depends(get_panel), user: dict = READ):
    rows = [_view(panel, app) for app in panel.db.fetchall("SELECT * FROM apps ORDER BY name") if _allowed(user, app["id"]) and status in ("", app["status"])]
    return {"apps": [row for row in rows if project in ("", row["project"])]}


@router.get("/apps/{ref}")
def get_app(ref: str, panel: Panel = Depends(get_panel), user: dict = READ):
    return _details(panel, _app(panel, user, ref), user)


@router.post("/apps/{ref}/deploy")
async def deploy_app(ref: str, wait: int = 0, panel: Panel = Depends(get_panel), user: dict = DEPLOY):
    from .apps import start_deploy

    app = await run_in_threadpool(_app, panel, user, ref)
    idle(panel, app)
    ready_node(panel, app["node_id"])
    job = start_deploy(panel, app)
    panel.db.update("apps", app["id"], last_job=job.id)
    return await started(user, job, wait, app["id"])


async def _power(panel: Panel, user: dict, ref: str, action: str) -> dict[str, Any]:
    from ..services.mcp_server import _app_action

    app = await run_in_threadpool(_app, panel, user, ref)
    ready_node(panel, app["node_id"])
    return await _app_action(panel, user, {"app_id": app["id"], "action": action})


@router.post("/apps/{ref}/start")
async def start_app(ref: str, panel: Panel = Depends(get_panel), user: dict = SWITCH):
    return await _power(panel, user, ref, "start")


@router.post("/apps/{ref}/stop")
async def stop_app(ref: str, panel: Panel = Depends(get_panel), user: dict = SWITCH):
    return await _power(panel, user, ref, "stop")


@router.post("/apps/{ref}/restart")
async def restart_app(ref: str, panel: Panel = Depends(get_panel), user: dict = SWITCH):
    return await _power(panel, user, ref, "restart")


@router.get("/apps/{ref}/logs")
async def app_logs(ref: str, tail: int = 100, panel: Panel = Depends(get_panel), user: dict = LOGS):
    from ..services.mcp_server import _get_app_logs

    app = await run_in_threadpool(_app, panel, user, ref)
    ready_node(panel, app["node_id"])
    return await _get_app_logs(panel, user, {"app_id": app["id"], "tail": max(1, tail)})


def _visible_jobs(panel: Panel, user: dict) -> dict[str, bool]:
    """Zadania, które ten token może czytać: zlecone przez niego albo ostatnie zadanie aplikacji, którą widzi."""
    others = bool(user["scopes"] & {"read", "deploy"})
    out = {row["last_job"]: True for row in panel.db.fetchall("SELECT id, last_job FROM apps WHERE last_job IS NOT NULL") if others and _allowed(user, row["id"])}
    out.update({job_id: True for job_id, (app_id, token_id) in _JOBS.items() if token_id == user["token_id"] or (others and app_id and _allowed(user, app_id))})
    return out


@router.get("/jobs")
def list_jobs(limit: int = 20, panel: Panel = Depends(get_panel), user: dict = Depends(require_scope(None))):
    seen = _visible_jobs(panel, user)
    jobs = [_job_view(job, user) for job in panel.jobs.list() if job.id in seen][: max(1, min(limit, 100))]
    return {"jobs": [{k: v for k, v in job.items() if k != "log"} for job in jobs]}


@router.get("/jobs/{job_id}")
async def get_job(job_id: str, wait: int = 0, panel: Panel = Depends(get_panel), user: dict = Depends(require_scope(None))):
    """Stan zadania; `wait` czeka na koniec."""
    job = panel.jobs.get(job_id)
    if not job or job_id not in await run_in_threadpool(_visible_jobs, panel, user):
        raise HTTPException(404, t("api.no_job"))
    await _wait(job, wait)
    return _job_view(job, user)


@router.get("/nodes")
def list_nodes(panel: Panel = Depends(get_panel), user: dict = READ):
    whole(user)
    rows = panel.db.fetchall("SELECT id, name, status, info FROM nodes ORDER BY name")
    return {"nodes": [{"id": n["id"], "name": n["name"], "status": n["status"], "version": (n.get("info") or {}).get("version")} for n in rows]}


@router.get("/metrics")
def prometheus(panel: Panel = Depends(get_panel), user: dict = METRICS):
    """Pomiary dla Prometheusa. Token do wybranych aplikacji widzi tylko ich liczby."""
    return PlainTextResponse(metrics.text(panel, user["app_ids"]), media_type=metrics.CONTENT_TYPE)
