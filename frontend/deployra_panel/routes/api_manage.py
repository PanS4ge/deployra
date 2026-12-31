"""`/api/v1`: zmiany, czyli aplikacje, zmienne, wersje, godziny pracy, kopie, projekty, stacki, węzły i hosty proxy.

Każda trasa woła te same funkcje co panel, więc skrypt nie ominie niczego, czego nie ominąłby człowiek w formularzu.
Nazwy funkcji są kluczami opisów w `services/api_docs.py`.
"""

from __future__ import annotations

import asyncio
from typing import Any, Literal

import yaml
from fastapi import Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from deployra_common import envfile, hostaccess
from deployra_common.client import RemoteError
from deployra_common.runtimes import RUNTIMES
from deployra_common.schemas import AppSpec, StackSpec

from .. import clock
from ..context import Panel, get_panel
from ..i18n import t
from ..permissions import Permission, encode, has
from ..services import app_versions, deploy, hours, mcp_hosting, projects, resources, scheduled_tasks, stack_check, stack_git, stack_rows, stack_updates, uptime, volume_backups
from .api import BACKUP, DELETE, DEPLOY, ENV, LOGS, MANAGE, PROXY, READ, SWITCH, _allowed, _app, _details, _view, idle, owner_can, ready_node, router, started, whole
from .apps import host_problems, slugify
from .stacks import MAX_LOG_LINES, NAME, _app_id, _need_new_node, collect_logs, port_clash, relay_job, remove_stack, strict_for


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")  # literówka w nazwie pola ma być błędem, a nie cichym pominięciem


def _bad(exc: Exception) -> HTTPException:
    return HTTPException(400, str(exc))


def _node(panel: Panel, ref: Any) -> dict[str, Any]:
    ref = str(ref)
    node = panel.db.get("nodes", ref, key="name") or (panel.node(int(ref)) if ref.isdigit() and len(ref) < 10 else None)
    if not node:
        raise HTTPException(404, t("api.no_node"))
    return node


def _project(panel: Panel, user: dict, ref: Any) -> dict[str, Any]:
    ref = str(ref)
    row = panel.db.get("projects", ref, key="name") or (panel.db.get("projects", int(ref)) if ref.isdigit() and len(ref) < 10 else None)
    if not row or (user["app_ids"] is not None and row["id"] != user["project_id"]):
        raise HTTPException(404, t("projects.missing"))
    return row


def _fresh(panel: Panel, app: dict) -> dict[str, Any]:
    return panel.db.get("apps", app["id"]) or app


# --- granice tokenu ---------------------------------------------------------------------------------------------


def _actor(user: dict) -> dict[str, Any]:
    """Token do wybranych aplikacji nie dostaje hosta, choćby jego właściciel go miał: dysk węzła to wszystkie aplikacje naraz."""
    return user if user["app_ids"] is None else {**user, "permissions": encode(set(Permission) - {Permission.FULL_ACCESS, Permission.ALLOW_DOCKER_HOST})}


def _confine(panel: Panel, user: dict, slug: str, old: AppSpec | None, changes: dict[str, Any]) -> None:
    """Token do wybranych aplikacji nie sięgnie do cudzych danych przez wolumen albo sieć o podanej nazwie."""
    if user["app_ids"] is not None:
        known = {v.source for v in old.volumes} if old else set()
        for source in (entry.partition(":")[0].strip() for entry in changes.get("volumes") or []):
            if source not in known and not source.startswith((f"{slug}-", f"{slug}_")):
                raise HTTPException(403, t("api.limited_volume", volume=source, slug=slug))
        if changes.get("compose") and (name := _outside(changes["compose"])):
            raise HTTPException(403, t("api.limited_compose", name=name))
    owner = panel.db.get("apps", slug, key="slug")
    for site in panel.db.all("sites") if changes.get("domains") else []:
        taken = set(site.get("domains") or []) & {d.strip().lower() for d in changes["domains"]}
        if taken and not (owner and site.get("app_id") == owner["id"]):
            raise HTTPException(409, t("api.domain_taken", domain=sorted(taken)[0], id=site["id"]))


def _outside(compose: str) -> str | None:
    """Wolumen albo sieć z pliku, która wskazuje na coś spoza tego stacka."""
    try:
        data = yaml.safe_load(compose)
    except yaml.YAMLError:
        return None  # błąd składni zgłosi zapis
    for section in ("volumes", "networks"):
        found = data.get(section) if isinstance(data, dict) else None
        for name, options in found.items() if isinstance(found, dict) else ():
            if isinstance(options, dict) and options.keys() & {"external", "name", "driver_opts"}:
                return str(name)
    return None


# --- aplikacje ----------------------------------------------------------------------------------------------


class NewApp(Body):
    name: str = Field(min_length=1, max_length=60)
    kind: Literal["image", "runtime", "compose", "git", "static"]
    node: int | str
    slug: str = ""
    image: str = ""
    command: str = ""
    runtime: str = ""
    start_command: str = ""
    install_command: str = ""
    compose: str = ""
    expose_service: str = ""
    git_url: str = ""
    git_branch: str = ""
    dockerfile: str = ""
    build_context: str = ""
    git_static_dir: str = ""
    container_port: int | None = Field(None, ge=1, le=65535)
    host_port: int | None = Field(None, ge=1, le=65535)
    background: bool = False
    domains: list[str] = []
    env: dict[str, str] = {}
    volumes: list[str] = []
    memory_mb: int | None = Field(None, ge=1)
    cpus: float | None = Field(None, gt=0)
    health_path: str = ""
    zero_downtime: bool = False
    https: bool = True
    force_ssl: bool = True
    dns: bool = False
    project: int | str | None = None
    deploy: bool = True


class AppChanges(Body):
    name: str | None = Field(None, min_length=1, max_length=60)
    image: str | None = None
    command: str | None = None
    start_command: str | None = None
    install_command: str | None = None
    compose: str | None = None
    git_branch: str | None = None
    container_port: int | None = Field(None, ge=0, le=65535)
    host_port: int | None = Field(None, ge=0, le=65535)
    domains: list[str] | None = None
    volumes: list[str] | None = None
    memory_mb: int | None = Field(None, ge=1)
    cpus: float | None = Field(None, gt=0)
    health_path: str | None = None
    zero_downtime: bool | None = None
    https: bool | None = None
    force_ssl: bool | None = None
    project: int | str | None = None
    deploy: bool = True


@router.post("/apps")
async def create_app(body: NewApp, dry_run: bool = False, wait: int = 0, panel: Panel = Depends(get_panel), user: dict = MANAGE):
    owner_can(user, Permission.ALLOW_DEPLOYMENT)
    if user["app_ids"] is not None and not user["project_id"]:
        raise HTTPException(403, t("api.only_apps"))
    project = _project(panel, user, body.project if body.project is not None else user["project_id"]) if body.project is not None or user["project_id"] else None
    node = ready_node(panel, _node(panel, body.node)["id"])
    if body.kind == "runtime" and body.runtime not in RUNTIMES:
        raise HTTPException(400, t("api.bad_runtime", names=", ".join(RUNTIMES)))
    _env_names(body.env)
    args = {**body.model_dump(exclude={"node", "project"}), "node_id": node["id"]}
    _confine(panel, user, slugify(body.slug or body.name), None, args)
    try:
        plan = await mcp_hosting._plan_app(panel, user, args)
        if dry_run:
            return {"valid": plan["valid"], "slug": plan["slug"], "flow": plan["flow"], "warnings": plan["warnings"]}
        out = mcp_hosting.create_app(panel, _actor(user), args)
    except ValidationError:
        raise
    except ValueError as exc:
        raise _bad(exc) from exc
    if project:
        projects.assign(panel, projects.APP, out["app_id"], project["id"])
    app = panel.db.get("apps", out["app_id"])
    if not out.get("job_id"):
        return {"app": _view(panel, app), "warnings": plan["warnings"], "job": None}
    panel.db.update("apps", app["id"], last_job=out["job_id"])
    return await started(user, panel.jobs.get(out["job_id"]), wait, app["id"], app=_view(panel, _fresh(panel, app)), warnings=plan["warnings"])


@router.patch("/apps/{ref}")
async def update_app(ref: str, body: AppChanges, wait: int = 0, panel: Panel = Depends(get_panel), user: dict = MANAGE):
    app = _app(panel, user, ref)
    project = None
    if "project" in body.model_fields_set:
        whole(user)
        project = _project(panel, user, body.project) if body.project is not None else None
    changes = body.model_dump(exclude={"deploy", "project"}, exclude_none=True)
    job_id = await _change(panel, user, app, changes, body.deploy) if changes else None
    if "project" in body.model_fields_set:
        projects.assign(panel, projects.APP, app["id"], project["id"] if project else None)
    elif not changes:
        raise HTTPException(400, t("api.nothing"))
    return await _changed(panel, user, app, job_id, wait)


async def _change(panel: Panel, user: dict, app: dict, changes: dict[str, Any], redeploy: bool) -> str | None:
    """Zapis ustawień; sama nazwa nie potrzebuje nowego kontenera."""
    redeploy = redeploy and bool(changes.keys() - {"name"})
    if redeploy:
        owner_can(user, Permission.ALLOW_DEPLOYMENT)
        idle(panel, app)
        ready_node(panel, app["node_id"])
    _confine(panel, user, app["slug"], deploy.load(panel, app)[0], changes)
    try:
        return mcp_hosting.update_app(panel, _actor(user), {**changes, "app_id": app["id"], "redeploy": redeploy}).get("job_id")
    except ValidationError:
        raise
    except ValueError as exc:
        raise _bad(exc) from exc


async def _changed(panel: Panel, user: dict, app: dict, job_id: str | None, wait: int) -> Any:
    if not job_id:
        return {"app": _view(panel, _fresh(panel, app)), "job": None}
    panel.db.update("apps", app["id"], last_job=job_id)
    return await started(user, panel.jobs.get(job_id), wait, app["id"], app=_view(panel, _fresh(panel, app)))


@router.delete("/apps/{ref}")
async def delete_app(ref: str, delete_data: bool = False, wait: int = 0, panel: Panel = Depends(get_panel), user: dict = DELETE):
    app = _app(panel, user, ref)
    idle(panel, app)
    job = panel.jobs.start("remove", t("jobs.title_remove", name=app["slug"]), lambda job: deploy.remove(panel, job, app["id"], delete_data))
    uptime.remove_for(panel, "app", app["id"])
    scheduled_tasks.remove_for_app(panel, app["id"])
    return await started(user, job, wait, app["id"])


@router.get("/apps/{ref}/usage")
def app_usage(ref: str, panel: Panel = Depends(get_panel), user: dict = READ):
    app = _app(panel, user, ref)
    return {"app": app["slug"], "usage": resources.app_usage(app)}


# --- zmienne --------------------------------------------------------------------------------------------------


class EnvReplace(Body):
    env: dict[str, str]
    deploy: bool = True


class EnvChanges(Body):
    set: dict[str, str] = {}
    unset: list[str] = []
    deploy: bool = True


def _env_names(env: dict[str, str]) -> None:
    if bad := [key for key in env if not envfile.KEY.match(key)]:
        raise HTTPException(400, t("msg.bad_env", line=bad[0]))


def _env_of(panel: Panel, app: dict) -> dict[str, str]:
    return deploy.load(panel, app)[0].env


@router.get("/apps/{ref}/env")
def get_env(ref: str, panel: Panel = Depends(get_panel), user: dict = ENV):
    app = _app(panel, user, ref)
    return {"app": app["slug"], "env": _env_of(panel, app)}


@router.put("/apps/{ref}/env")
async def replace_env(ref: str, body: EnvReplace, wait: int = 0, panel: Panel = Depends(get_panel), user: dict = ENV):
    app = _app(panel, user, ref)
    return await _save_env(panel, user, app, body.env, [key for key in _env_of(panel, app) if key not in body.env], body.deploy, wait)


@router.patch("/apps/{ref}/env")
async def update_env(ref: str, body: EnvChanges, wait: int = 0, panel: Panel = Depends(get_panel), user: dict = ENV):
    return await _save_env(panel, user, _app(panel, user, ref), body.set, body.unset, body.deploy, wait)


async def _save_env(panel: Panel, user: dict, app: dict, put: dict[str, str], unset: list[str], redeploy: bool, wait: int) -> Any:
    _env_names(put)
    current = _env_of(panel, app)
    if not (any(current.get(k) != v for k, v in put.items()) or any(k in current for k in unset)):  # nic nowego: bez restartu
        return {"app": _view(panel, app), "job": None}
    return await _changed(panel, user, app, await _change(panel, user, app, {"env_set": put, "env_unset": unset}, redeploy), wait)


# --- wersje -----------------------------------------------------------------------------------------------------


class RestoreVersion(Body):
    with_settings: bool = False


@router.get("/apps/{ref}/versions")
def list_versions(ref: str, panel: Panel = Depends(get_panel), user: dict = READ):
    app = _app(panel, user, ref)
    keep = ("id", "at", "current", "title", "ref", "exact", "changes")
    return {"app": app["slug"], "pinned": app_versions.is_pinned(panel, app), "versions": [{k: v[k] for k in keep} for v in app_versions.versions(panel, app)]}


@router.post("/apps/{ref}/versions/{version_id}/restore")
async def restore_version(ref: str, version_id: int, body: RestoreVersion | None = None, wait: int = 0, panel: Panel = Depends(get_panel), user: dict = DEPLOY):
    app = _app(panel, user, ref)
    owner_can(user, Permission.ALLOW_DEPLOYMENT_MODIFICATIONS)
    with_settings = bool(body and body.with_settings)
    if with_settings and "manage" not in user["scopes"]:
        raise HTTPException(403, t("api.no_scope", scope="manage"))
    idle(panel, app)
    ready_node(panel, app["node_id"])
    try:
        wanted = host_problems(app_versions.target(panel, app, version_id, with_settings)[0])
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    if wanted != host_problems(deploy.load(panel, app)[0]):
        _host_access(user, wanted)
    return await started(user, app_versions.restore(panel, app, version_id, with_settings), wait, app["id"])


@router.post("/apps/{ref}/versions/latest")
async def unpin_version(ref: str, wait: int = 0, panel: Panel = Depends(get_panel), user: dict = DEPLOY):
    app = _app(panel, user, ref)
    owner_can(user, Permission.ALLOW_DEPLOYMENT_MODIFICATIONS)
    idle(panel, app)
    ready_node(panel, app["node_id"])
    return await started(user, app_versions.unpin(panel, app), wait, app["id"])


def _host_access(user: dict, problems: list[str]) -> None:
    if problems and not has(_actor(user), Permission.ALLOW_DOCKER_HOST):
        raise HTTPException(403, t("api.host_access", problems="; ".join(problems[:5])))


# --- godziny pracy --------------------------------------------------------------------------------------------------


class Window(Body):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    days: list[int]
    start: str = Field(alias="from")
    end: str = Field(alias="to")


class Hours(Body):
    windows: list[Window]
    zone: str = ""


@router.get("/apps/{ref}/hours")
def get_hours(ref: str, panel: Panel = Depends(get_panel), user: dict = READ):
    app = _app(panel, user, ref)
    return {"app": app["slug"], "hours": hours.of(app), "next": hours.describe(app) or None}


@router.put("/apps/{ref}/hours")
def set_hours(ref: str, body: Hours, panel: Panel = Depends(get_panel), user: dict = MANAGE):
    app = _app(panel, user, ref)
    owner_can(user, Permission.ALLOW_MODIFY_DOCKERS)
    spec, _ = deploy.load(panel, app)
    if deploy.static_kind(spec):
        raise HTTPException(400, t("hours.static"))
    if body.zone and not clock.zone(body.zone):
        raise HTTPException(400, t("api.bad_zone"))
    try:
        hours.save(panel, app["id"], True, [w.model_dump(by_alias=True) for w in body.windows], body.zone)
    except ValueError as exc:
        raise _bad(exc) from exc
    return get_hours(ref, panel, user)


@router.delete("/apps/{ref}/hours")
def remove_hours(ref: str, panel: Panel = Depends(get_panel), user: dict = MANAGE):
    app = _app(panel, user, ref)
    owner_can(user, Permission.ALLOW_MODIFY_DOCKERS)
    hours.save(panel, app["id"], False, None, None)
    return get_hours(ref, panel, user)


# --- kopie zapasowe -----------------------------------------------------------------------------------------------------


class BackupName(Body):
    name: str


def _schedule(panel: Panel, app: dict) -> dict[str, Any]:
    if not (sched := volume_backups.schedule_for(panel, app["id"])):
        raise HTTPException(409, t("vbackup.no_schedule"))
    return sched


@router.get("/apps/{ref}/backups")
async def list_backups(ref: str, panel: Panel = Depends(get_panel), user: dict = BACKUP):
    app = _app(panel, user, ref)
    data = await volume_backups.card(panel, app["id"])
    sched = {k: data["sched"].get(k) for k in ("cron", "retention", "enabled", "last_status", "last_run_at")} if data["sched"] else None
    return {"app": app["slug"], "schedule": sched, "backups": data["items"], "error": data["error"]}


@router.post("/apps/{ref}/backups")
async def run_backup(ref: str, wait: int = 0, panel: Panel = Depends(get_panel), user: dict = BACKUP):
    app = _app(panel, user, ref)
    sched = _schedule(panel, app)
    ready_node(panel, app["node_id"])
    return await started(user, volume_backups.start(panel, sched["id"]), wait, app["id"])


@router.post("/apps/{ref}/backups/restore")
async def restore_backup(ref: str, body: BackupName, wait: int = 0, panel: Panel = Depends(get_panel), user: dict = BACKUP):
    app = _app(panel, user, ref)
    sched = _schedule(panel, app)
    idle(panel, app)
    ready_node(panel, app["node_id"])
    try:
        job = volume_backups.restore_job(panel, sched, body.name)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
    return await started(user, job, wait, app["id"])


# --- projekty ------------------------------------------------------------------------------------------------------------


class NewProject(Body):
    name: str
    color: str = ""
    note: str = ""


class ProjectChanges(Body):
    name: str | None = None
    color: str | None = None
    note: str | None = None


def _project_view(panel: Panel, row: dict[str, Any]) -> dict[str, Any]:
    names = {n["id"]: n["name"] for n in panel.db.fetchall("SELECT id, name FROM nodes")}
    return {"id": row["id"], "name": row["name"], "color": row["color"], "note": row["note"] or "",
            "apps": [a["slug"] for a in projects.rows(panel, row["id"], projects.APP)],
            "stacks": [{"node": names.get(s["node_id"]), "ep": s["ep"], "name": s["name"]} for s in projects.rows(panel, row["id"], projects.STACK)],
            "databases": [d["name"] for d in projects.rows(panel, row["id"], projects.DB)]}  # fmt: skip


@router.get("/projects")
def list_projects(panel: Panel = Depends(get_panel), user: dict = READ):
    rows = panel.db.fetchall("SELECT * FROM projects ORDER BY name")
    return {"projects": [_project_view(panel, row) for row in rows if user["app_ids"] is None or row["id"] == user["project_id"]]}


@router.get("/projects/{project}")
def get_project(project: str, panel: Panel = Depends(get_panel), user: dict = READ):
    return _project_view(panel, _project(panel, user, project))


@router.post("/projects", status_code=201)
def create_project(body: NewProject, panel: Panel = Depends(get_panel), user: dict = MANAGE):
    whole(user)
    try:
        return _project_view(panel, projects.get(panel, projects.save(panel, None, body.name, body.color, body.note)))
    except ValueError as exc:
        raise _bad(exc) from exc


@router.patch("/projects/{project}")
def update_project(project: str, body: ProjectChanges, panel: Panel = Depends(get_panel), user: dict = MANAGE):
    row = _project(panel, user, project)
    values = {k: row[k] or "" for k in ("name", "color", "note")} | body.model_dump(exclude_none=True)
    try:
        projects.save(panel, row["id"], **values)
    except ValueError as exc:
        raise _bad(exc) from exc
    return _project_view(panel, projects.get(panel, row["id"]))


@router.delete("/projects/{project}")
def delete_project(project: str, panel: Panel = Depends(get_panel), user: dict = DELETE):
    whole(user)
    owner_can(user, Permission.ALLOW_DEPLOYMENT_MODIFICATIONS)
    row = _project(panel, user, project)
    projects.delete(panel, row["id"])
    return {"deleted": row["name"]}


async def _run_project(panel: Panel, user: dict, ref: str, action: str, wait: int) -> Any:
    row = _project(panel, user, ref)
    job = panel.jobs.start("node", t("projects.job", action=t(f"projects.do_{action}"), name=row["name"]), lambda job: projects.run_all(panel, job, row["id"], action))
    return await started(user, job, wait)


@router.post("/projects/{project}/start")
async def start_project(project: str, wait: int = 0, panel: Panel = Depends(get_panel), user: dict = SWITCH):
    return await _run_project(panel, user, project, "start", wait)


@router.post("/projects/{project}/stop")
async def stop_project(project: str, wait: int = 0, panel: Panel = Depends(get_panel), user: dict = SWITCH):
    return await _run_project(panel, user, project, "stop", wait)


@router.post("/projects/{project}/restart")
async def restart_project(project: str, wait: int = 0, panel: Panel = Depends(get_panel), user: dict = SWITCH):
    return await _run_project(panel, user, project, "restart", wait)


# --- stacki ----------------------------------------------------------------------------------------------------------------


class StackBody(Body):
    compose: str
    env: dict[str, str] | None = None
    note: str = ""
    pull: bool = False


def _project_stacks(panel: Panel, user: dict) -> list[dict[str, Any]] | None:
    """Stacki, które widzi token: None oznacza wszystkie."""
    if user["app_ids"] is None:
        return None
    return projects.rows(panel, user["project_id"], projects.STACK) if user["project_id"] else []


def _stack(panel: Panel, user: dict, node_ref: str, name: str, ep: str) -> dict[str, Any]:
    """Węzeł stacka po sprawdzeniu, że token go widzi i że to nie jest aplikacja compose."""
    node, mine = _node(panel, node_ref), _project_stacks(panel, user)
    if not NAME.match(name) or (mine is not None and not any((s["node_id"], s["ep"], s["name"]) == (node["id"], ep, name) for s in mine)):
        raise HTTPException(404, t("convert.no_stack"))
    if _app_id(panel, node, name, ep):
        raise HTTPException(409, t("stacks.is_app", name=name))
    return ready_node(panel, node["id"])


def _sees_stacks(user: dict) -> None:
    if not has(user, Permission.ALLOW_DEPLOYMENT) and not has(user, Permission.ALLOW_MODIFY_DOCKERS):
        raise HTTPException(403, t("api.owner_cannot"))


@router.get("/stacks")
async def list_stacks(node: str = "", panel: Panel = Depends(get_panel), user: dict = READ):
    from .projects import _stacks_of

    _sees_stacks(user)
    chosen, mine = _node(panel, node)["id"] if node else None, _project_stacks(panel, user)
    if mine is None:
        nodes = [n for n in panel.db.fetchall("SELECT * FROM nodes WHERE status = 'paired' ORDER BY name") if chosen in (None, n["id"])]
        found = [s for part in await asyncio.gather(*(_stacks_of(panel, n) for n in nodes)) for s in part]
    else:
        names = {n["id"]: n["name"] for n in panel.db.fetchall("SELECT id, name FROM nodes")}
        found = [{"node_id": s["node_id"], "node": names.get(s["node_id"]), "ep": s["ep"], "name": s["name"]} for s in mine if chosen in (None, s["node_id"])]
    belongs = {(r["node_id"], r["ep"], r["name"]): r["project"] for r in panel.db.fetchall(
        "SELECT s.node_id, s.ep, s.name, p.name AS project FROM stacks s JOIN project_items i ON i.kind = 'stack' AND i.item_id = s.id JOIN projects p ON p.id = i.project_id")}  # fmt: skip
    return {"stacks": [{"node": s["node"], "ep": s["ep"], "name": s["name"], "project": belongs.get((s["node_id"], s["ep"], s["name"]))} for s in found]}


@router.get("/stacks/{node}/{name}")
async def get_stack(node: str, name: str, ep: str = "local", panel: Panel = Depends(get_panel), user: dict = READ):
    _sees_stacks(user)
    where = _stack(panel, user, node, name, ep)
    client, at = panel.node_client(where), {"name": name, "ep": ep}
    stack, containers = await asyncio.gather(client.get(stack_rows.api(at)), client.get(f"/api/containers?ep={ep}"))
    report = stack_check.look(stack["compose"], stack["env"])
    states: dict[str, list[str]] = {}
    for c in containers or []:
        if c.get("stack") == name:
            states.setdefault(c.get("service") or c["name"], []).append(c.get("state") or "")
    row = stack_rows.find(panel, where["id"], ep, name)
    project = projects.of(panel, projects.STACK, row["id"]) if row else None
    out = {"node": where["name"], "ep": ep, "name": name, "project": project["name"] if project else None, "git": stack_git.has_repo(row),
           "services": [{"name": s["name"], "image": s["image"], "running": states.get(s["name"], []).count("running")} for s in report["services"]]}  # fmt: skip
    return {**out, "compose": stack["compose"], "env": stack["env"]} if "env" in user["scopes"] and has(user, Permission.ALLOW_DEPLOYMENT) else out


@router.put("/stacks/{node}/{name}")
async def save_stack(node: str, name: str, body: StackBody, ep: str = "local", wait: int = 0, panel: Panel = Depends(get_panel), user: dict = MANAGE):
    owner_can(user, Permission.ALLOW_DEPLOYMENT)
    where = _stack(panel, user, node, name, ep)
    if stack_git.has_repo(stack_rows.find(panel, where["id"], ep, name)):
        raise HTTPException(409, t("api.stack_from_git"))
    env = body.env
    if env is None:  # bez pola `env` zostają zmienne, które stack już ma
        try:
            env = (await panel.node_client(where).get(stack_rows.api({"name": name, "ep": ep})))["env"]
        except RemoteError as exc:
            if exc.status != 404:
                raise
            env = {}
    _env_names(env)
    spec = StackSpec(compose=body.compose.replace("\r\n", "\n"), env=env, note=body.note.strip()[:200])
    _host_access(user, hostaccess.compose_problems(spec.compose, spec.env))
    if user["app_ids"] is not None and (outside := _outside(spec.compose)):
        raise HTTPException(403, t("api.limited_compose", name=outside))
    report = stack_check.look(spec.compose, spec.env)
    if report["error"]:
        raise HTTPException(400, report["error"])
    if taken := await port_clash(panel, where, name, stack_check.host_ports(report)):
        raise HTTPException(409, taken)
    job = relay_job(panel, where, t("jobs.title_stack", name=name, node=where["name"]), "PUT",
                    f"/api/stacks/{name}?pull={'true' if body.pull else 'false'}&ep={ep}", spec.model_dump())  # fmt: skip
    return await started(user, job, wait)


@router.post("/stacks/{node}/{name}/update")
async def update_stack(node: str, name: str, ep: str = "local", wait: int = 0, panel: Panel = Depends(get_panel), user: dict = DEPLOY):
    where = _stack(panel, user, node, name, ep)
    row = stack_rows.find(panel, where["id"], ep, name)
    if row and stack_rows.busy(panel, row):
        raise HTTPException(409, t("stackgit.busy"))
    if stack_git.has_repo(row):
        job = stack_git.start(panel, row, strict=strict_for(_actor(user), row))  # type: ignore[arg-type]
    elif row and row.get("items"):
        job = stack_updates.start(panel, row, {})
    else:
        job = _stack_job(panel, where, name, ep, "update")
    return await started(user, job, wait)


def _stack_job(panel: Panel, node: dict, name: str, ep: str, verb: str) -> Any:
    if verb == "update":
        _need_new_node(node)
    return relay_job(panel, node, t("jobs.title_stack_action", name=name, action=t(f"stacks.do_{verb}")), "POST", stack_rows.api({"name": name, "ep": ep}, f"/{verb}"))


@router.post("/stacks/{node}/{name}/start")
async def start_stack(node: str, name: str, ep: str = "local", wait: int = 0, panel: Panel = Depends(get_panel), user: dict = SWITCH):
    owner_can(user, Permission.ALLOW_DEPLOYMENT)
    return await started(user, _stack_job(panel, _stack(panel, user, node, name, ep), name, ep, "start"), wait)


@router.post("/stacks/{node}/{name}/stop")
async def stop_stack(node: str, name: str, ep: str = "local", wait: int = 0, panel: Panel = Depends(get_panel), user: dict = SWITCH):
    owner_can(user, Permission.ALLOW_DEPLOYMENT)
    return await started(user, _stack_job(panel, _stack(panel, user, node, name, ep), name, ep, "stop"), wait)


@router.post("/stacks/{node}/{name}/restart")
async def restart_stack(node: str, name: str, ep: str = "local", wait: int = 0, panel: Panel = Depends(get_panel), user: dict = SWITCH):
    owner_can(user, Permission.ALLOW_DEPLOYMENT)
    return await started(user, _stack_job(panel, _stack(panel, user, node, name, ep), name, ep, "restart"), wait)


@router.get("/stacks/{node}/{name}/logs")
async def stack_logs(request: Request, node: str, name: str, ep: str = "local", tail: int = 100, service: str = "", panel: Panel = Depends(get_panel), user: dict = LOGS):
    where = _stack(panel, user, node, name, ep)
    _, lines = await collect_logs(panel.node_client(where), name, ep, max(1, min(tail, 1000)), [service] if service else [])
    return {"stack": name, "lines": [{"at": at, "service": who, "line": line} for at, who, line in lines[-MAX_LOG_LINES:]]}


@router.delete("/stacks/{node}/{name}")
async def delete_stack(node: str, name: str, ep: str = "local", volumes: bool = False, wait: int = 0, panel: Panel = Depends(get_panel), user: dict = DELETE):
    owner_can(user, Permission.ALLOW_DEPLOYMENT)
    if volumes:
        owner_can(user, Permission.ALLOW_DELETING_VOLUMES)
    return await started(user, remove_stack(panel, _stack(panel, user, node, name, ep), name, ep, volumes), wait)


# --- węzły i hosty proxy ---------------------------------------------------------------------------------------------------------


@router.get("/nodes/{node}")
def get_node(node: str, panel: Panel = Depends(get_panel), user: dict = READ):
    whole(user)
    row = _node(panel, node)
    info, host = row.get("info") or {}, resources.recent(row["id"]).get("host") or {}
    keys = ("cpu", "ram", "swap", "disk", "ram_used", "ram_total", "disk_used", "disk_total", "load")
    return {"id": row["id"], "name": row["name"], "status": row["status"], "version": info.get("version"), "port_pool": info.get("port_pool"),
            "apps": [a["slug"] for a in panel.db.fetchall("SELECT slug FROM apps WHERE node_id = ? ORDER BY slug", [row["id"]])],
            "usage": {k: host.get(k) for k in keys} if host else None}  # fmt: skip


class ProxyHost(Body):
    domains: list[str]
    node: int | str | None = None
    port: int | None = Field(None, ge=1, le=65535)
    scheme: Literal["http", "https"] = "http"
    target: str = ""
    https: bool = True
    ssl_forced: bool = True
    websockets: bool = True
    max_body_mb: int = Field(100, ge=0, le=100_000)


class ProxyChanges(Body):
    domains: list[str] | None = None
    node: int | str | None = None
    port: int | None = Field(None, ge=1, le=65535)
    scheme: Literal["http", "https"] | None = None
    target: str | None = None
    https: bool | None = None
    ssl_forced: bool | None = None
    websockets: bool | None = None
    max_body_mb: int | None = Field(None, ge=0, le=100_000)


def _site_view(panel: Panel, site: dict[str, Any]) -> dict[str, Any]:
    target = site.get("target") or {}
    node = panel.node(target["node_id"]) if target.get("node_id") else None
    app = panel.db.get("apps", site["app_id"]) if site.get("app_id") else None
    where = f"{target.get('scheme') or 'http'}://{target['host']}:{target.get('port')}{target.get('path') or ''}" if target.get("host") else None
    return {"id": site["id"], "domains": site["domains"], "node": node["name"] if node else None, "port": target.get("port"), "target": where, "https": bool(site.get("cert_id")),
            "ssl_forced": bool(site["ssl_forced"]), "enabled": bool(site["enabled"]), "app": app["slug"] if app else None}  # fmt: skip


def _site(panel: Panel, user: dict, site_id: int) -> dict[str, Any]:
    whole(user)
    site = panel.db.get("sites", site_id)
    if not site or site["kind"] != "proxy" or site.get("archived"):
        raise HTTPException(404, t("api.no_site"))
    return site


async def _save_site(panel: Panel, site_id: int | None, body: ProxyHost | ProxyChanges, wait: int, user: dict) -> Any:
    args = body.model_dump(exclude={"node"}, exclude_none=True)
    if body.node is not None:
        args["node_id"] = _node(panel, body.node)["id"]
    taken = {d: s["id"] for s in panel.db.all("sites") if s["id"] != site_id for d in s["domains"]}
    if clash := next((d for d in (x.strip().lower() for x in body.domains or []) if d in taken), None):
        raise HTTPException(409, t("api.domain_taken", domain=clash, id=taken[clash]))
    try:
        out = await mcp_hosting.save_proxy(panel, site_id, args)
    except ValidationError:
        raise
    except ValueError as exc:
        raise _bad(exc) from exc
    view = {"host": _site_view(panel, panel.db.get("sites", out["site_id"])), "gateway": out["gateway"]}
    if not out.get("cert_job_id"):
        return {**view, "job": None}
    return await started(user, panel.jobs.get(out["cert_job_id"]), wait, None, **view)


@router.get("/proxy-hosts")
def list_proxy_hosts(panel: Panel = Depends(get_panel), user: dict = READ):
    whole(user)
    return {"hosts": [_site_view(panel, s) for s in panel.db.all("sites") if s["kind"] == "proxy" and not s.get("archived")]}


@router.post("/proxy-hosts")
async def create_proxy_host(body: ProxyHost, wait: int = 0, panel: Panel = Depends(get_panel), user: dict = PROXY):
    whole(user)
    if (body.node is None or body.port is None) and not body.target:
        raise HTTPException(400, t("api.need_target"))
    return await _save_site(panel, None, body, wait, user)


@router.patch("/proxy-hosts/{host_id}")
async def update_proxy_host(host_id: int, body: ProxyChanges, wait: int = 0, panel: Panel = Depends(get_panel), user: dict = PROXY):
    site = _site(panel, user, host_id)
    if site.get("app_id"):
        raise HTTPException(409, t("api.site_of_app"))
    if not body.model_dump(exclude_none=True):
        raise HTTPException(400, t("api.nothing"))
    return await _save_site(panel, host_id, body, wait, user)


@router.delete("/proxy-hosts/{host_id}")
async def delete_proxy_host(host_id: int, panel: Panel = Depends(get_panel), user: dict = DELETE):
    owner_can(user, Permission.ALLOW_PROXY)
    site = _site(panel, user, host_id)
    if site.get("app_id"):
        raise HTTPException(409, t("api.site_of_app"))
    out = await mcp_hosting._delete_proxy_host(panel, user, {"site_id": site["id"], "confirm": True})
    return {"deleted": site["domains"], "gateway": out["gateway"]}


# --- opis API i nieznane adresy ------------------------------------------------------------------------------------------------------


@router.get("/openapi.json", include_in_schema=False)
def openapi(request: Request):
    """Publiczny, bo to sam opis: bez danych, wersji panelu i nazw aplikacji."""
    from ..services import api_docs

    return api_docs.schema(str(request.base_url).rstrip("/"))


@router.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"], include_in_schema=False)
def unknown(path: str):
    """Musi być ostatnia. Bez niej literówka w adresie kończyłaby się stroną HTML."""
    raise HTTPException(404, t("api.no_route"))
