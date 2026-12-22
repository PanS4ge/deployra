"""API dla skryptów i GitHub Actions: `/api/v1`, token `Authorization: Bearer dpl_api_…` (Ustawienia → API).

Nie ma tu sesji ani ciasteczek, więc strona w przeglądarce administratora nic tędy nie zrobi. Token może tyle, ile zaznaczono przy jego
tworzeniu, i tylko tyle, ile jego właściciel może w tej chwili. Odpowiedzi i błędy to zawsze JSON.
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
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute

from deployra_common.client import RemoteError

from ..context import Panel, get_panel
from ..i18n import t
from ..permissions import Permission, has
from ..services import tokens

NEEDS = {"deploy": Permission.ALLOW_DEPLOYMENT, "power": Permission.ALLOW_MODIFY_DOCKERS, "logs": Permission.ALLOW_SEEKING_CONTAINER}
POWER = ("start", "stop", "restart")
MAX_WAIT = 50  # krócej niż limity bramki i Cloudflare; dłużej czeka się kolejnym pytaniem o zadanie
_JOB_APPS: OrderedDict[str, int] = OrderedDict()  # zadanie → aplikacja, żeby token do jednej aplikacji nie czytał cudzych zadań


class JsonRoute(APIRoute):
    """Wyjątki jako JSON: bez tego skrypt dostałby stronę HTML z błędem."""

    def get_route_handler(self) -> Callable:
        original = super().get_route_handler()

        async def handler(request: Request):
            try:
                return await original(request)
            except HTTPException as exc:
                status, message, headers = exc.status_code, str(exc.detail), exc.headers
            except RequestValidationError:
                status, message, headers = 422, t("api.bad_params"), None
            except RemoteError as exc:
                status, message, headers = (exc.status if exc.status in (400, 404, 409) else 502), t("msg.remote_error", detail=exc.detail), None
            except httpx.HTTPError:
                status, message, headers = 504, t("msg.offline"), None
            except (LookupError, ValueError) as exc:
                status, message, headers = 409, str(exc), None
            return JSONResponse({"error": message}, status_code=status, headers=headers)

        return handler


router = APIRouter(prefix="/api/v1", route_class=JsonRoute)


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

    return dependency


READ, DEPLOY, LOGS, SWITCH = (Depends(require_scope(name)) for name in ("read", "deploy", "logs", "power"))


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
    return {"id": app["id"], "slug": app["slug"], "name": app["name"], "kind": app["kind"], "status": app["status"], "domains": app.get("domains") or [],
            "node": node["name"] if node else None, "last_deploy_at": app.get("last_deploy_at"), "last_error": app.get("last_error"), "last_job": app.get("last_job")}  # fmt: skip


def _job_view(job: Any, user: dict) -> dict[str, Any]:
    out = {"id": job.id, "kind": job.kind, "title": job.title, "status": job.status, "done": job.done, "error": job.error, "created": job.created, "finished": job.finished}
    return {**out, "log": list(job.lines[-200:])} if "logs" in user["scopes"] and has(user, NEEDS["logs"]) else out


async def _wait(job: Any, seconds: int) -> None:
    until = time.monotonic() + max(0, min(seconds, MAX_WAIT))
    while not job.done and time.monotonic() < until:
        await asyncio.sleep(0.5)


@router.get("")
def about(panel: Panel = Depends(get_panel), user: dict = Depends(require_scope(None))):
    """Czy token działa i co może."""
    slugs = None if user["app_ids"] is None else [a["slug"] for a in (panel.db.get("apps", i) for i in user["app_ids"]) if a]
    return {"token": user["token_name"], "scopes": sorted(user["scopes"]), "apps": slugs}


@router.get("/apps")
def list_apps(panel: Panel = Depends(get_panel), user: dict = READ):
    return {"apps": [_view(panel, app) for app in panel.db.fetchall("SELECT * FROM apps ORDER BY name") if _allowed(user, app["id"])]}


@router.get("/apps/{ref}")
def get_app(ref: str, panel: Panel = Depends(get_panel), user: dict = READ):
    return _view(panel, _app(panel, user, ref))


@router.post("/apps/{ref}/deploy")
async def deploy_app(ref: str, wait: int = 0, panel: Panel = Depends(get_panel), user: dict = DEPLOY):
    from .apps import start_deploy

    app = await run_in_threadpool(_app, panel, user, ref)
    running = panel.jobs.get(app.get("last_job") or "")
    if running and running.kind == "deploy" and not running.done:
        return JSONResponse({"error": t("api.already_deploying"), "job": running.id}, status_code=409)
    job = start_deploy(panel, app)
    panel.db.update("apps", app["id"], last_job=job.id)
    _JOB_APPS[job.id] = app["id"]
    while len(_JOB_APPS) > 500:
        _JOB_APPS.popitem(last=False)
    await _wait(job, wait)
    return JSONResponse({"job": job.id, "status": job.status, "error": job.error, "url": f"/api/v1/jobs/{job.id}"}, status_code=200 if job.done else 202)


@router.post("/apps/{ref}/{action}")
async def power(ref: str, action: str, panel: Panel = Depends(get_panel), user: dict = SWITCH):
    from ..services.mcp_server import _app_action

    if action not in POWER:
        raise HTTPException(404, t("api.no_such_action", actions=", ".join(("deploy", *POWER))))
    app = await run_in_threadpool(_app, panel, user, ref)
    return await _app_action(panel, user, {"app_id": app["id"], "action": action})


@router.get("/apps/{ref}/logs")
async def logs(ref: str, tail: int = 100, panel: Panel = Depends(get_panel), user: dict = LOGS):
    from ..services.mcp_server import _get_app_logs

    app = await run_in_threadpool(_app, panel, user, ref)
    return await _get_app_logs(panel, user, {"app_id": app["id"], "tail": max(1, tail)})


@router.get("/jobs/{job_id}")
async def get_job(job_id: str, wait: int = 0, panel: Panel = Depends(get_panel), user: dict = Depends(require_scope(None))):
    """Stan zadania; `wait` czeka na koniec. Wystarczy prawo do wdrożeń albo do odczytu."""
    if not user["scopes"] & {"read", "deploy"}:
        raise HTTPException(403, t("api.no_scope", scope="read"))
    job = panel.jobs.get(job_id)
    app_id = _JOB_APPS.get(job_id) or await run_in_threadpool(panel.db.scalar, "SELECT id FROM apps WHERE last_job = ?", [job_id])
    if not job or not app_id or not _allowed(user, app_id):
        raise HTTPException(404, t("api.no_job"))
    await _wait(job, wait)
    return _job_view(job, user)


@router.get("/nodes")
def nodes(panel: Panel = Depends(get_panel), user: dict = READ):
    if user["app_ids"] is not None:
        raise HTTPException(403, t("api.only_apps"))
    rows = panel.db.fetchall("SELECT id, name, status, info FROM nodes ORDER BY name")
    return {"nodes": [{"id": n["id"], "name": n["name"], "status": n["status"], "version": (n.get("info") or {}).get("version")} for n in rows]}
