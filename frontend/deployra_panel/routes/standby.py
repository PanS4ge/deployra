"""Karta „Zapasowy węzeł” na stronie aplikacji (zasady w `services/standby.py`)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from ..context import LOCAL_UPSTREAM, Panel, get_panel
from ..deps import current_user, require
from ..i18n import t
from ..permissions import Permission
from ..services import deploy, standby
from ..web import redirect, render, toast
from .apps import _app, _deploying

router = APIRouter(dependencies=[Depends(current_user)])
CHANGED = {"standby-changed": True}


def _int(value: object) -> int:
    return int(str(value)) if str(value or "").isdigit() else 0


@router.get("/apps/{app_id}/standby")
def card(request: Request, app: dict = Depends(_app), panel: Panel = Depends(get_panel),
         user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT_MODIFICATIONS))):  # fmt: skip
    spec, options = deploy.load(panel, app)
    row, running = standby.row_for(panel, app["id"]), standby.busy(app["id"])
    node = panel.node(app["node_id"]) or {}
    return render(
        request, "apps/_standby.html", app=app, row=row, blocked=standby.blocked(spec, options), node=node,
        spare=panel.node(row["node_id"]) if row else None, home=panel.node(row["home_node_id"]) if row else None,
        running=running[1] if running else None, nodes=standby.candidates(panel, app), minutes=standby.MINUTES, hours=standby.HOURS,
        since=".".join(map(str, standby.SINCE)), with_panel=node.get("proxy_address") == LOCAL_UPSTREAM,
        no_domain=not app.get("domains") and bool(spec.container_port),
    )  # fmt: skip


@router.post("/apps/{app_id}/standby")
async def save(request: Request, app: dict = Depends(_app), panel: Panel = Depends(get_panel),
               user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT_MODIFICATIONS))):  # fmt: skip
    form = await request.form()
    job = await standby.enable(panel, app, _int(form.get("node_id")), _int(form.get("minutes")), _int(form.get("sync_hours")), bool(form.get("auto_back")))
    return toast(t("standby.turned_on") if job else t("standby.saved"), extra=CHANGED)


@router.post("/apps/{app_id}/standby/sync")
async def refresh(app: dict = Depends(_app), panel: Panel = Depends(get_panel),
                  user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT_MODIFICATIONS))):  # fmt: skip
    if _deploying(panel, app):
        return toast(t("msg.deploy_running"), "warn", status=409)
    standby.start_sync(panel, app)
    return toast(t("standby.sync_started"), extra=CHANGED)


@router.post("/apps/{app_id}/standby/switch")
async def switch(request: Request, app: dict = Depends(_app), panel: Panel = Depends(get_panel),
                 user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT_MODIFICATIONS))):  # fmt: skip
    if _deploying(panel, app):
        return toast(t("msg.deploy_running"), "warn", status=409)
    job = standby.start_switch(panel, app, "manual" if await standby.primary_alive(panel, app) else "down")
    return redirect(request, f"/apps/{app['id']}?job={job.id}")


@router.post("/apps/{app_id}/standby/off")
async def off(app: dict = Depends(_app), panel: Panel = Depends(get_panel),
              user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT_MODIFICATIONS))):  # fmt: skip
    standby.disable(panel, app)
    return toast(t("standby.turned_off"), extra=CHANGED)
