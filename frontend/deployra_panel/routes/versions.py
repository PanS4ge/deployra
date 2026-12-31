"""Historia wersji aplikacji: lista, powrót do wybranej i powrót do najnowszej."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from ..context import Panel, get_panel
from ..deps import current_user, require
from ..i18n import t
from ..permissions import Permission
from ..services import app_versions, deploy
from ..web import host_access_denied, redirect, render, toast
from .apps import _app, _deploying, host_problems

router = APIRouter(dependencies=[Depends(current_user)])


@router.get("/apps/{app_id}/versions")
def card(request: Request, app: dict = Depends(_app), panel: Panel = Depends(get_panel),
         user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT_MODIFICATIONS))):  # fmt: skip
    spec, options = deploy.load(panel, app)
    return render(request, "apps/_versions.html", app=app, items=app_versions.versions(panel, app), pin=app_versions.pinned(spec, options),
                  keep=app_versions.KEEP)  # fmt: skip


@router.post("/apps/{app_id}/versions/{version_id}/restore")
async def restore(request: Request, version_id: int, app: dict = Depends(_app), panel: Panel = Depends(get_panel),
                  user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT_MODIFICATIONS))):  # fmt: skip
    form = await request.form()
    if _deploying(panel, app):
        return toast(t("msg.deploy_running"), "warn", status=409)
    with_settings = bool(form.get("with_settings"))
    try:
        wanted = host_problems(app_versions.target(panel, app, version_id, with_settings)[0])
        if wanted != host_problems(deploy.load(panel, app)[0]) and (denied := host_access_denied(user, wanted)):
            return denied
        job = app_versions.restore(panel, app, version_id, with_settings)
    except (LookupError, ValueError) as exc:
        return toast(str(exc), "err", status=400)
    return redirect(request, f"/apps/{app['id']}?job={job.id}")


@router.post("/apps/{app_id}/versions/latest")
async def latest(request: Request, app: dict = Depends(_app), panel: Panel = Depends(get_panel),
           user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT_MODIFICATIONS))):  # fmt: skip
    if _deploying(panel, app):
        return toast(t("msg.deploy_running"), "warn", status=409)
    job = app_versions.unpin(panel, app)
    return redirect(request, f"/apps/{app['id']}?job={job.id}")
