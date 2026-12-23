"""Klonowanie aplikacji: okno na stronie aplikacji i start zadania (zasady w `services/clone.py`)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from pydantic import ValidationError

from ..context import Panel, get_panel
from ..deps import current_user, require
from ..i18n import t
from ..permissions import Permission, has
from ..services import clone, deploy
from ..web import host_access_denied, redirect, render, toast
from .apps import _app, _deploying, _errors, host_problems, move_targets
from .minecraft import panel_url

router = APIRouter(dependencies=[Depends(current_user)])


@router.get("/apps/{app_id}/clone")
async def window(request: Request, app: dict = Depends(_app), panel: Panel = Depends(get_panel),
                 user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT))):  # fmt: skip
    view = await clone.overview(panel, app)
    allowed = {n["id"] for n in view["nodes"]}
    tiles = [tile for tile in move_targets(panel, app, view["spec"]) if tile["node"]["id"] in allowed]
    owner = panel.db.get("users", app["owner_id"]) if app.get("owner_id") else None
    return render(request, "apps/_clone.html", app=app, view=view, tiles=tiles, owner=owner, version=clone.VERSION,
                  base_domain=panel.db.setting("base_domain") or "")  # fmt: skip


@router.post("/apps/{app_id}/clone")
async def start(request: Request, app: dict = Depends(_app), panel: Panel = Depends(get_panel),
                user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT))):  # fmt: skip
    form = await request.form()
    name = str(form.get("name") or "").strip()[:60]
    node = panel.node(int(form["node_id"])) if str(form.get("node_id") or "").isdigit() else None
    if not name:
        return toast(t("guest.no_name"), "err", status=400)
    if not node or node["status"] != "paired":
        return toast(t("msg.pick_paired_node"), "err", status=400)
    if _deploying(panel, app):
        return toast(t("msg.deploy_running"), "warn", status=409)
    if denied := host_access_denied(user, host_problems(deploy.load(panel, app)[0])):  # klon dostaje ten sam dostęp do hosta
        return denied
    stop = bool(form.get("stop"))
    if stop and not has(user, Permission.ALLOW_DEPLOYMENT_MODIFICATIONS):  # przerwa w działaniu oryginału to już zmiana w nim
        return toast(t("clone.err.no_stop"), "err", status=403)
    try:
        app_id, order = await clone.create(panel, app, node, name, str(form.get("domain") or ""), bool(form.get("data")), stop,
                                           bool(form.get("start")), panel_url(request, panel))  # fmt: skip
    except (ValidationError, ValueError) as exc:
        return toast(_errors(exc), "err", status=400)
    title = t("clone.job", app=app["slug"], name=panel.db.get("apps", app_id)["slug"])
    job = panel.jobs.start("clone", title, lambda job: clone.run(panel, job, app_id, order))
    panel.db.update("apps", app_id, last_job=job.id)
    panel.notify(t("clone.notify", user=user["email"], app=app["name"], name=name))
    return redirect(request, f"/apps/{app_id}?job={job.id}")
