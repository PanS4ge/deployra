"""Projekty: lista, strona projektu, co do niego należy, kto ma dostęp i działania na całości."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request

from deployra_common.client import RemoteError

from ..context import Panel, get_panel
from ..deps import current_user, require
from ..i18n import t
from ..permissions import Permission, has
from ..services import access, projects, resources, stack_rows
from ..web import redirect, render, toast

router = APIRouter(dependencies=[Depends(current_user)])

_edit = require(Permission.ALLOW_DEPLOYMENT_MODIFICATIONS)
NODE_WAIT = 6  # sekundy na listę stacków z jednego węzła; wolny węzeł nie blokuje okna


def _project(project_id: int, panel: Panel = Depends(get_panel)) -> dict[str, Any]:
    try:
        return projects.get(panel, project_id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.get("/projects")
def index(request: Request, panel: Panel = Depends(get_panel)):
    return render(request, "projects/list.html", title=t("projects.title"), items=projects.listing(panel), colors=projects.COLORS)


@router.post("/projects")
async def create(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(_edit)):
    form = await request.form()
    try:
        project_id = projects.save(panel, None, str(form.get("name") or ""), str(form.get("color") or ""), str(form.get("note") or ""))
    except ValueError as exc:
        return toast(str(exc), "err", status=400)
    return redirect(request, f"/projects/{project_id}", t("projects.created"))


@router.get("/projects/{project_id}")
def page(request: Request, project: dict = Depends(_project), panel: Panel = Depends(get_panel), user: dict = Depends(current_user)):
    apps = projects.rows(panel, project["id"], projects.APP)
    for app in apps:
        app["usage"] = resources.app_usage(app)
    nodes = {n["id"]: n["name"] for n in panel.db.fetchall("SELECT id, name FROM nodes")}
    may_share = has(user, Permission.ALLOW_MODIFYING_USERS)  # adresy kont widzi tylko ten, kto nimi zarządza
    members = projects.members(panel, project["id"]) if may_share else []
    taken = {m["user_id"] for m in members}
    accounts = [u for u in panel.db.fetchall("SELECT id, email, scoped FROM users ORDER BY email") if u["id"] not in taken] if may_share else []
    stacks = [{**row, "href": stack_rows.page(row)} for row in projects.rows(panel, project["id"], projects.STACK)]
    return render(request, "projects/page.html", title=project["name"], project=project, colors=projects.COLORS, apps=apps, nodes=nodes, stacks=stacks,
                  dbs=projects.rows(panel, project["id"], projects.DB), members=members, accounts=accounts, perms=access.ALL, names=access.NAMES)  # fmt: skip


@router.post("/projects/{project_id}")
async def update(request: Request, project: dict = Depends(_project), panel: Panel = Depends(get_panel), user: dict = Depends(_edit)):
    form = await request.form()
    try:
        projects.save(panel, project["id"], str(form.get("name") or ""), str(form.get("color") or ""), str(form.get("note") or ""))
    except ValueError as exc:
        return toast(str(exc), "err", status=400)
    return redirect(request, f"/projects/{project['id']}", t("projects.saved"))


@router.post("/projects/{project_id}/delete")
def delete(request: Request, project: dict = Depends(_project), panel: Panel = Depends(get_panel), user: dict = Depends(_edit)):
    projects.delete(panel, project["id"])
    return redirect(request, "/projects", t("projects.deleted", name=project["name"]))


# --- co należy do projektu -------------------------------------------------------------------------------


async def _stacks_of(panel: Panel, node: dict[str, Any]) -> list[dict[str, Any]]:
    """Stacki węzła ze wszystkich jego Dockerów, bez tych, które są aplikacjami."""
    out = []
    apps = {a["slug"] for a in panel.db.fetchall("SELECT slug FROM apps WHERE node_id = ? AND kind = 'compose'", [node["id"]])}
    for ep in [e["id"] for e in (node.get("info") or {}).get("endpoints") or [{"id": "local"}]]:
        try:
            found = await asyncio.wait_for(panel.node_client(node).get(f"/api/stacks?ep={ep}"), NODE_WAIT)
        except (RemoteError, httpx.HTTPError, TimeoutError):
            continue
        out += [{"node_id": node["id"], "node": node["name"], "ep": ep, "name": s["name"]} for s in (found if isinstance(found, list) else []) if s["name"] not in apps]
    return out


@router.get("/projects/{project_id}/add")
async def choices(request: Request, project: dict = Depends(_project), panel: Panel = Depends(get_panel), user: dict = Depends(_edit)):
    """Wszystko, czego w tym projekcie jeszcze nie ma. Stacki znają tylko węzły, więc lista czyta się dopiero po kliknięciu."""
    names = {p["id"]: p["name"] for p in projects.names(panel)}
    nodes = panel.db.fetchall("SELECT * FROM nodes WHERE status = 'paired' ORDER BY name")
    in_apps, in_dbs, in_stacks = (projects.of_kind(panel, kind) for kind in (projects.APP, projects.DB, projects.STACK))
    known = {(row["node_id"], row["ep"], row["name"]): row["id"] for row in panel.db.fetchall("SELECT id, node_id, ep, name FROM stacks")}
    labels = {n["id"]: n["name"] for n in nodes}
    groups = [
        ("apps", [{"value": f"app:{a['id']}", "name": a["name"], "hint": labels.get(a["node_id"], ""), "at": in_apps.get(a["id"])}
                  for a in panel.db.fetchall("SELECT id, name, node_id FROM apps ORDER BY name")]),
        ("stacks", [{"value": f"stack:{s['node_id']}:{s['ep']}:{s['name']}", "name": s["name"], "hint": s["node"],
                     "at": in_stacks.get(known.get((s["node_id"], s["ep"], s["name"]), 0))}
                    for found in await asyncio.gather(*(_stacks_of(panel, n) for n in nodes)) for s in found]),
        ("dbs", [{"value": f"db:{d['id']}", "name": d["name"], "hint": labels.get(d["node_id"], ""), "at": in_dbs.get(d["id"])}
                 for d in panel.db.fetchall("SELECT id, name, node_id FROM db_connections ORDER BY name")]),
    ]  # fmt: skip
    shown = [(key, [{**i, "at": names.get(i["at"])} for i in items if i["at"] != project["id"]]) for key, items in groups]
    return render(request, "projects/_add.html", project=project, groups=[(key, items) for key, items in shown if items])


def _item(panel: Panel, value: str) -> tuple[str, int]:
    """`app:12`, `db:3` albo `stack:<węzeł>:<docker>:<nazwa>` → rodzaj i numer w bazie."""
    from .stacks import NAME

    kind, _, rest = value.partition(":")
    if kind in (projects.APP, projects.DB) and rest.isdigit():
        return kind, int(rest)
    parts = rest.split(":")
    if kind == projects.STACK and len(parts) == 3 and parts[0].isdigit() and NAME.match(parts[2]):
        node = panel.node(int(parts[0]))
        if node and parts[1] in {"local", *(e["id"] for e in (node.get("info") or {}).get("endpoints") or [])}:
            return kind, stack_rows.ensure(panel, node["id"], parts[1], parts[2])["id"]
    raise ValueError(t("projects.missing_item"))


@router.post("/projects/{project_id}/items")
async def add_items(request: Request, project: dict = Depends(_project), panel: Panel = Depends(get_panel), user: dict = Depends(_edit)):
    picked = (await request.form()).getlist("item")
    if not picked:
        return toast(t("projects.pick_item"), "err", status=400)
    try:
        for value in picked:
            projects.assign(panel, *_item(panel, str(value)), project["id"])
    except ValueError as exc:
        return toast(str(exc), "err", status=400)
    return redirect(request, f"/projects/{project['id']}", t("projects.items_added", count=len(picked)))


@router.post("/projects/{project_id}/items/{kind}/{item_id}/remove")
def remove_item(request: Request, kind: str, item_id: int, project: dict = Depends(_project), panel: Panel = Depends(get_panel), user: dict = Depends(_edit)):
    if projects.of_kind(panel, kind).get(item_id) != project["id"]:
        return toast(t("projects.missing_item"), "err", status=404)
    projects.assign(panel, kind, item_id, None)
    return redirect(request, f"/projects/{project['id']}", t("projects.item_removed"))


# --- konta --------------------------------------------------------------------------------------------------


@router.post("/projects/{project_id}/members")
async def set_member(request: Request, project: dict = Depends(_project), panel: Panel = Depends(get_panel),
                     user: dict = Depends(require(Permission.ALLOW_MODIFYING_USERS))):  # fmt: skip
    form = await request.form()
    perms = "".join(p for p in access.ALL if form.get(f"perm_{p}"))
    try:
        projects.set_member(panel, user, project["id"], int(str(form.get("user_id") or "0")), perms)
    except ValueError as exc:
        return toast(str(exc), "err", status=400)
    if form.get("quiet"):
        return toast(t("servers.saved"))
    return redirect(request, f"/projects/{project['id']}", t("projects.member_added"))


@router.post("/projects/{project_id}/members/{user_id}/remove")
def remove_member(request: Request, user_id: int, project: dict = Depends(_project), panel: Panel = Depends(get_panel),
                  user: dict = Depends(require(Permission.ALLOW_MODIFYING_USERS))):  # fmt: skip
    projects.remove_member(panel, project["id"], user_id)
    return redirect(request, f"/projects/{project['id']}", t("projects.member_removed"))


# --- wszystko naraz ------------------------------------------------------------------------------------------


@router.post("/projects/{project_id}/run/{action}")
async def run(request: Request, action: str, project: dict = Depends(_project), panel: Panel = Depends(get_panel),
              user: dict = Depends(require(Permission.ALLOW_MODIFY_DOCKERS, Permission.ALLOW_DEPLOYMENT))):  # fmt: skip
    if action not in projects.ACTIONS:
        raise HTTPException(404, t("msg.bad_data"))
    title = t("projects.job", action=t(f"projects.do_{action}"), name=project["name"])
    job = panel.jobs.start("node", title, lambda job: projects.run_all(panel, job, project["id"], action))
    panel.notify(f"{user['email']}: {title}")
    return redirect(request, f"/jobs/{job.id}")
