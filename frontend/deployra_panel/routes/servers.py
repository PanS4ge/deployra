"""„Moje serwery”: panel dla kont z przypisanymi aplikacjami/kontenerami (w stylu Pterodactyla).

Każda akcja sprawdza przypisanie zalogowanego użytkownika i jego uprawnienie (zasilanie, logi, konsola,
pliki, wdrożenie, zmienne). Administrator (konto bez ograniczeń) widzi tu swoje przypisania tak samo.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile, WebSocket
from fastapi.concurrency import run_in_threadpool
from fastapi.sse import EventSourceResponse, ServerSentEvent
from pydantic import ValidationError

from deployra_common import envfile
from deployra_common.client import RemoteError
from deployra_common.runtimes import RUNTIMES

from ..context import Panel, get_panel
from ..deps import current_user, ws_session
from ..i18n import t
from ..services import access, deploy, disk_care, dns, guest, own_domain, relay, resources, sleep
from ..web import redirect, render, templates, toast
from .jobs import job_sse, line_html

router = APIRouter()
POWER_ACTIONS = ("start", "stop", "restart", "kill")


def _p(path: str, ep: str) -> str:
    return path if ep == "local" else f"{path}{'&' if '?' in path else '?'}ep={ep}"


def _grant(grant_id: int, request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(current_user)) -> dict[str, Any]:
    try:
        return access.grant(panel, user, grant_id)
    except LookupError:
        raise HTTPException(404, t("servers.not_found")) from None


def _with_quota(user: dict = Depends(current_user)) -> dict[str, Any]:
    if not user.get("scoped") or not user.get("quota"):
        raise HTTPException(403, t("guest.no_quota"))
    return user


def _need(row: dict[str, Any], perm: str) -> None:
    if not access.can(row, perm):
        raise HTTPException(403, t("servers.no_perm", what=t(f"servers.perm.{access.NAMES[perm]}")))


def _room(panel: Panel, app: dict[str, Any] | None) -> None:
    """Pełny limit dysku właściciela zamyka dogrywanie plików (kasowanie dalej działa)."""
    owner = panel.db.get("users", app["owner_id"]) if app and app.get("owner_id") else None
    if owner:
        disk_care.check_room(panel, owner)


async def _state(panel: Panel, target: access.Target) -> dict[str, Any] | None:
    try:
        items = await panel.node_client(target.node).get(_p("/api/containers", target.ep))
    except (RemoteError, Exception):  # noqa: BLE001 — węzeł offline: pokażemy „nie odpowiada”
        return None
    if target.stack:
        mine = [c for c in items if c.get("stack") == target.stack]
        running = sum(1 for c in mine if c["state"] == "running")
        return {"state": "running" if mine and running == len(mine) else ("exited" if not running else "partial"), "containers": mine}
    return next((c for c in items if c["name"] == target.container), {"state": "missing"})


@router.get("/servers")
async def servers(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(current_user)):
    rows = access.grants_for(panel, user["id"])
    for row in rows:
        app = row.get("app")
        latest = resources.LATEST.get(row["node"]["id"]) if row.get("node") else None
        if app:
            row["usage"] = ((latest or {}).get("apps") or {}).get(app["slug"])
        elif latest:
            row["usage"] = next((c for c in latest.get("containers") or [] if c.get("name") == row["container"]), None)
    return render(request, "servers/list.html", title=t("servers.my_servers"), rows=rows, can_create=guest.can_create(panel, user),
                  address=guest.address, disk=disk_care.state(panel, user))  # fmt: skip


@router.post("/servers/disk")
async def measure_disk(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(_with_quota)):
    """„Przelicz” po skasowaniu plików: nie trzeba czekać na kontrolę co godzinę."""
    now = disk_care.state(panel, user)
    if now and time.time() - (now["at"] or 0) > 60:
        await disk_care.accounts(panel, [user], fresh=True)
    return redirect(request, "/servers")


@router.get("/servers/new")
async def new_server(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(_with_quota)):
    """Konto z przydziałem stawia własny serwer (administrator ma zwykły kreator aplikacji)."""
    if not guest.can_create(panel, user):
        return redirect(request, "/servers", t("guest.limit", count=user["quota"]["servers"]), "warn")
    try:
        web_ip = await dns.public_ip(panel)
    except (dns.DnsError, OSError, ValueError):
        web_ip = None
    offers, nodes = guest.offers(panel), guest.allowed_nodes(panel, user["quota"])
    return render(request, "servers/new.html", title=t("guest.new"), quota=user["quota"], allowance=guest.allowance(panel, user), offers=offers,
                  offer_names={o["key"]: o["name"] for o in offers}, nodes=nodes, picks=resources.suggest(nodes, user["quota"].get("memory_mb")),
                  may_own=guest.may_own_domain(user["quota"]), web_ip=web_ip)  # fmt: skip


@router.post("/servers/new")
async def create_server(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(_with_quota)):
    from .apps import _save_upload
    from .minecraft import panel_url

    form, upload = await request.form(), None
    try:
        upload = await _save_upload(panel, form.get("file"))
        grant_id, _ = await guest.create(panel, user, form, panel_url(request, panel), upload)
    except ValidationError as exc:
        return toast("\n".join(e["msg"].removeprefix("Value error, ") for e in exc.errors()), "err", status=400)
    except ValueError as exc:
        return toast(str(exc), "err", status=400)
    except (RemoteError, httpx.HTTPError) as exc:
        return toast(getattr(exc, "detail", None) or t("msg.node_not_responding"), "err", status=502)
    finally:
        if upload:
            os.unlink(upload)
    return redirect(request, f"/servers/{grant_id}")


@router.get("/servers/{grant_id}")
async def server(request: Request, row: dict = Depends(_grant), panel: Panel = Depends(get_panel), user: dict = Depends(current_user)):
    target = access.target(panel, row)
    state = await _state(panel, target)
    spec = deploy.load(panel, row["app"])[0] if row["app"] else None
    job = panel.jobs.get(row["app"].get("last_job") or "") if row["app"] else None
    envtext = envfile.dump(spec.env, spec.env_scopes) if spec else ""
    app, quota = row["app"], user.get("quota")
    mine = bool(app and quota and app.get("owner_id") == user["id"])
    return render(request, "servers/detail.html", title=row["label"], row=row, target=target, state=state, spec=spec, envtext=envtext,
                  editable=guest.editable(row["app"], user), address=guest.address(target.node, row["app"]) if row["app"] else None,
                  own=await own_domain.view(panel, app) if app and app.get("own_domain") else None, quota=quota,
                  may_own=bool(quota) and guest.may_own_domain(quota),
                  readdress=mine and bool(app["domains"] or app.get("play_address")) and (guest.may_own_domain(quota) or bool(quota["domains"])),
                  site_only=bool(spec and (spec.source.kind == "static" or spec.source.git_static_dir)),
                  job=job if job and not job.done else None, runtime=RUNTIMES.get((spec.source.runtime if spec else None) or ""))  # fmt: skip


@router.get("/servers/{grant_id}/resources")
def server_resources(request: Request, row: dict = Depends(_grant), panel: Panel = Depends(get_panel)):
    if row["app"]:
        from .apps import app_resources

        return app_resources(request, row["app"], panel)
    latest = resources.LATEST.get(row["node"]["id"]) or {}
    current = next((c for c in latest.get("containers") or [] if c.get("name") == row["container"]), None)
    return render(request, "partials/app_resources.html", app=None, current=current, mem_chart=None, cpu_chart=None)


@router.post("/servers/{grant_id}/delete")
async def delete_server(request: Request, row: dict = Depends(_grant), panel: Panel = Depends(get_panel), user: dict = Depends(current_user)):
    """Tylko serwer, który to konto samo postawiło — przypisanych przez administratora nie usunie."""
    app = row["app"]
    if not app or app.get("owner_id") != user["id"]:
        raise HTTPException(403, t("guest.not_yours"))
    running = panel.jobs.get(app.get("last_job") or "")
    if running and not running.done:
        return toast(t("msg.deploy_running"), "warn", status=409)
    job = panel.jobs.start("remove", t("guest.removing", name=app["name"]), lambda job: deploy.remove(panel, job, app["id"], True))
    panel.db.update("apps", app["id"], last_job=job.id)
    return redirect(request, "/servers", t("guest.removing", name=app["name"]))


@router.get("/servers/{grant_id}/own-domain")
async def own_domain_card(request: Request, now: str = "", row: dict = Depends(_grant), panel: Panel = Depends(get_panel)):
    return await render_own_domain(request, panel, row["app"], f"/servers/{row['id']}", bool(now))


async def render_own_domain(request: Request, panel: Panel, app: dict | None, base: str, now: bool):
    """Karta „co wpisać w DNS” (także na stronie aplikacji u administratora); sama sprawdza, dokąd prowadzi domena."""
    if not app or not app.get("own_domain"):
        raise HTTPException(404, t("servers.not_found"))
    await own_domain.check(panel, app, 3 if now else own_domain.FRESH)
    return render(request, "partials/own_domain.html", own=await own_domain.view(panel, panel.db.get("apps", app["id"])), base=base)


@router.post("/servers/{grant_id}/domain")
async def change_domain(request: Request, row: dict = Depends(_grant), panel: Panel = Depends(get_panel), user: dict = Depends(_with_quota)):
    app = row["app"]
    if not app or app.get("owner_id") != user["id"]:
        raise HTTPException(403, t("guest.not_yours"))
    running = panel.jobs.get(app.get("last_job") or "")
    if running and not running.done:
        return toast(t("msg.deploy_running"), "warn", status=409)
    try:
        async with guest.LOCK:
            await own_domain.change(panel, app, user["quota"], await request.form())
    except (ValidationError, ValueError) as exc:
        return toast(str(exc), "err", status=400)
    return redirect(request, f"/servers/{row['id']}")


@router.post("/servers/{grant_id}/source")
async def change_source(request: Request, row: dict = Depends(_grant), panel: Panel = Depends(get_panel), user: dict = Depends(current_user)):
    """Właściciel poprawia swoją aplikację z Gita albo z plików i od razu ją wdraża."""
    app = row["app"]
    if not guest.editable(app, user):
        raise HTTPException(403, t("guest.not_yours"))
    _need(row, access.DEPLOY)
    running = panel.jobs.get(app.get("last_job") or "")
    if running and not running.done:
        return toast(t("msg.deploy_running"), "warn", status=409)
    try:
        guest.change_source(panel, app, await request.form())
    except ValidationError as exc:
        return toast("\n".join(e["msg"].removeprefix("Value error, ") for e in exc.errors()), "err", status=400)
    except ValueError as exc:
        return toast(str(exc), "err", status=400)
    from .apps import start_deploy

    job = start_deploy(panel, panel.db.get("apps", app["id"]))
    panel.db.update("apps", app["id"], last_job=job.id)
    return redirect(request, f"/servers/{row['id']}")


@router.post("/servers/{grant_id}/power/{action}")
async def power(action: str, row: dict = Depends(_grant), panel: Panel = Depends(get_panel)):
    _need(row, access.POWER)
    if action not in POWER_ACTIONS:
        raise HTTPException(400, t("servers.bad_action"))
    target = access.target(panel, row)
    client = panel.node_client(target.node)
    app = panel.db.get("apps", row["app_id"]) if row.get("app_id") else None
    if app and app["status"] == sleep.ASLEEP and action in ("start", "restart"):
        sleep.start_wake(panel, app["id"])
        return toast(t("sleep.waking"), extra={"server-changed": True})
    if app:
        await sleep.container_action(panel, app, action)
    if target.stack:  # aplikacja compose — cały stack (zadanie na węźle)
        await client.post(_p(f"/api/stacks/{target.stack}/{'stop' if action == 'kill' else action}", target.ep))
    else:
        await client.post(_p(f"/api/containers/{target.container}/action/{action}", target.ep))
    return toast(t("msg.container_" + action), extra={"server-changed": True})


@router.get("/servers/{grant_id}/logs/stream", response_class=EventSourceResponse)
async def logs(row: dict = Depends(_grant), panel: Panel = Depends(get_panel)):
    _need(row, access.LOGS)
    target = access.target(panel, row)
    client = panel.node_client(target.node)
    try:
        async with client.stream("GET", _p(f"/api/containers/{target.container}/logs/stream", target.ep), params={"tail": 300}) as response:
            async for event, data in relay.iter_sse(response):
                if event == "line":
                    yield ServerSentEvent(raw_data=line_html(data), event="line")
    except RemoteError as exc:
        err_msg = line_html("⚠️ " + t("servers.log_error", error=exc.detail))
        yield ServerSentEvent(raw_data=err_msg, event="line")
    except (httpx.HTTPError, asyncio.TimeoutError):
        err_msg = line_html("⚠️ " + t("servers.log_node_down", node=target.node.get("name", "")))
        yield ServerSentEvent(raw_data=err_msg, event="line")
    except Exception as exc:
        err_msg = line_html("⚠️ " + t("servers.log_error", error=exc))
        yield ServerSentEvent(raw_data=err_msg, event="line")


@router.get("/servers/{grant_id}/stats/stream", response_class=EventSourceResponse)
async def stats(row: dict = Depends(_grant), panel: Panel = Depends(get_panel)):
    target = access.target(panel, row)
    client = panel.node_client(target.node)
    template = templates.get_template("partials/container_stats.html")
    try:
        async with client.stream("GET", _p(f"/api/containers/{target.container}/stats/stream", target.ep)) as response:
            async for event, data in relay.iter_sse(response):
                if event == "stats":
                    yield ServerSentEvent(raw_data=" ".join(template.render(s=json.loads(data)).split()), event="stats")
    except (RemoteError, httpx.HTTPError, asyncio.TimeoutError, Exception):
        pass


@router.get("/servers/{grant_id}/console")
def console_page(request: Request, row: dict = Depends(_grant), panel: Panel = Depends(get_panel)):
    _need(row, access.CONSOLE)
    target = access.target(panel, row)
    return render(request, "nodes/terminal.html", title=f"{t('servers.perm.console')} · {row['label']}", node=target.node,
                  cid=target.container, ws_path=f"/servers/{row['id']}/console/ws", back=f"/servers/{row['id']}")  # fmt: skip


@router.websocket("/servers/{grant_id}/console/ws")
async def console_ws(websocket: WebSocket, grant_id: int, shell: str = "auto", cols: int = 120, rows: int = 32) -> None:
    from .terminal import relay_terminal

    panel: Panel = websocket.app.state.panel

    def allowed(account: dict) -> bool:
        try:
            return access.can(access.grant(panel, account, grant_id), access.CONSOLE)
        except LookupError:
            return False

    session = await ws_session(websocket, panel)
    if not session or not allowed(session):
        await websocket.close(code=4401)
        return
    row = access.grant(panel, session, grant_id)
    target = access.target(panel, row)
    await relay_terminal(websocket, panel, session, target.node, target.container, target.ep, shell, cols, rows, allowed=allowed)


@router.post("/servers/{grant_id}/upload")
async def upload(request: Request, file: UploadFile, row: dict = Depends(_grant), panel: Panel = Depends(get_panel)):
    _need(row, access.FILES)
    app = row["app"]
    if not app or app["kind"] not in ("static", "runtime"):
        raise HTTPException(400, t("msg.upload_static_only"))
    if deploy.load(panel, app)[0].source.git_url:  # następne wdrożenie i tak wzięłoby pliki z Gita
        raise HTTPException(400, t("git.files_from_repo"))
    _room(panel, app)
    from .apps import _publish, _save_upload, start_deploy

    try:
        tmp = await _save_upload(panel, file)
    except ValueError as exc:
        return toast(str(exc), "err", status=400)
    if not tmp:
        return toast(t("msg.upload_zip"), "err", status=400)
    count = await _publish(panel, panel.node(app["node_id"]), app["slug"], tmp)
    spec, _ = deploy.load(panel, app)
    if app["kind"] == "runtime" and not RUNTIMES[spec.source.runtime or ""].live and access.can(row, access.DEPLOY):
        job = start_deploy(panel, app)
        panel.db.update("apps", app["id"], last_job=job.id)
        return redirect(request, f"/servers/{row['id']}", t("msg.published_redeploy", count=count))
    return toast(t("msg.published_files", count=count))


@router.post("/servers/{grant_id}/deploy")
async def redeploy(request: Request, row: dict = Depends(_grant), panel: Panel = Depends(get_panel)):
    _need(row, access.DEPLOY)
    app = row["app"]
    if not app:
        raise HTTPException(400, t("servers.app_only"))
    running = panel.jobs.get(app.get("last_job") or "")
    if running and not running.done:
        return toast(t("msg.deploy_running"), "warn", status=409)
    from .apps import start_deploy

    job = start_deploy(panel, app)
    panel.db.update("apps", app["id"], last_job=job.id)
    return redirect(request, f"/servers/{row['id']}")


@router.get("/servers/{grant_id}/job/stream", response_class=EventSourceResponse)
async def job_stream(row: dict = Depends(_grant), panel: Panel = Depends(get_panel)):
    """Log wdrożenia — tylko ostatniego zadania tej aplikacji, nie dowolnego zadania panelu."""
    job = panel.jobs.get((row["app"] or {}).get("last_job") or "")
    if not job:
        raise HTTPException(404, t("msg.job_expired"))
    async for event in job_sse(job):
        yield event


@router.post("/servers/{grant_id}/env")
async def save_env(request: Request, row: dict = Depends(_grant), panel: Panel = Depends(get_panel)):
    _need(row, access.ENV)
    app = row["app"]
    if not app:
        raise HTTPException(400, t("servers.app_only"))
    form = await request.form()
    spec, options = deploy.load(panel, app)
    from .apps import host_problems

    before = host_problems(spec)
    try:
        env, scopes = envfile.parse(str(form.get("env") or ""))
        guest.check_env(env, spec.env)
        spec = spec.model_copy(update={"env": env, "env_scopes": scopes})
        type(spec).model_validate(spec.model_dump())
        if opened := [p for p in host_problems(spec) if p not in before]:  # `${KATALOG}:/dane` ze zmienną na katalog systemowy
            raise ValueError(t("guest.not_allowed", what="; ".join(opened)))
    except ValueError as exc:
        return toast(str(exc), "err", status=400)
    panel.db.update("apps", app["id"], spec=deploy.store(panel, spec, options))
    if form.get("deploy") and access.can(row, access.DEPLOY):
        from .apps import start_deploy

        job = start_deploy(panel, panel.db.get("apps", app["id"]))
        panel.db.update("apps", app["id"], last_job=job.id)
    return redirect(request, f"/servers/{row['id']}", t("msg.saved_redeploy"))


# --- pliki: ten sam menedżer co w widoku węzła, ale tylko w kontenerze przypisanej aplikacji ------------------------


async def _files_target(panel: Panel, row: dict) -> tuple[dict, str, str]:
    """(węzeł, endpoint, ID kontenera) przypisanej aplikacji — wyłącznie kontener z jej etykietą/nazwą/stackiem, nigdy
    „podobny” (np. wspólny kontener stron statycznych), żeby konto widziało tylko swoje pliki."""
    from .docker import _p

    _need(row, access.FILES)
    app = row["app"]
    if not app:
        raise HTTPException(400, t("servers.files_app_only"))
    target = access.target(panel, row)
    try:
        items = await panel.node_client(target.node).get(_p("/api/containers", target.ep)) or []
    except (RemoteError, httpx.HTTPError):
        raise HTTPException(502, t("msg.node_not_responding")) from None
    mine = [c for c in items if c.get("app") == app["slug"] or c.get("name") == f"app-{app['slug']}" or c.get("stack") == app["slug"]]
    if not mine:
        raise HTTPException(404, t("servers.files_no_container"))
    mine.sort(key=lambda c: (c.get("state") != "running", c.get("name") != f"app-{app['slug']}"))
    return target.node, target.ep, mine[0]["id"]


def _files_view(row: dict):
    from .docker import FILES_VIEW

    return FILES_VIEW.set({"base": f"/servers/{row['id']}/files", "server": {"id": row["id"], "label": row["label"]}})


async def _with_files(request: Request, row: dict, panel: Panel, user: dict, handler: Any, **kwargs: Any):
    from .docker import FILES_VIEW

    node, ep, cid = await _files_target(panel, row)
    token = _files_view(row)
    try:
        return await handler(request=request, cid=cid, node=node, ep=ep, panel=panel, user=user, **kwargs)
    finally:
        FILES_VIEW.reset(token)


@router.get("/servers/{grant_id}/files")
async def server_files(request: Request, path: str | None = None, row: dict = Depends(_grant), panel: Panel = Depends(get_panel),
                       user: dict = Depends(current_user)):  # fmt: skip
    from .docker import container_files

    return await _with_files(request, row, panel, user, container_files, path=path)


@router.get("/servers/{grant_id}/files/read")
async def server_file_read(request: Request, path: str, row: dict = Depends(_grant), panel: Panel = Depends(get_panel),
                           user: dict = Depends(current_user)):  # fmt: skip
    from .docker import container_file_read

    return await _with_files(request, row, panel, user, container_file_read, node_id=row["node"]["id"], path=path)


@router.get("/servers/{grant_id}/files/download")
async def server_file_download(request: Request, path: str, row: dict = Depends(_grant), panel: Panel = Depends(get_panel),
                               user: dict = Depends(current_user)):  # fmt: skip
    from .docker import container_file_download

    return await _with_files(request, row, panel, user, container_file_download, node_id=row["node"]["id"], path=path)


@router.post("/servers/{grant_id}/files/{action}")
async def server_file_action(request: Request, action: str, row: dict = Depends(_grant), panel: Panel = Depends(get_panel),
                             user: dict = Depends(current_user)):  # fmt: skip
    from . import docker

    handler = {"write": docker.container_file_write, "upload": docker.container_file_upload, "delete": docker.container_file_delete,
               "mkdir": docker.container_file_mkdir, "rename": docker.container_file_rename}.get(action)  # fmt: skip
    if not handler:
        raise HTTPException(404)
    if action in ("write", "upload", "mkdir"):
        _room(panel, row.get("app"))
    return await _with_files(request, row, panel, user, handler, node_id=row["node"]["id"])
