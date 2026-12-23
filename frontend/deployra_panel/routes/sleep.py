"""Karta „Usypianie” na stronie aplikacji (zasady w `services/sleep.py`)."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, Request

from ..context import Panel, get_panel
from ..deps import current_user, require
from ..i18n import t
from ..permissions import Permission
from ..services import proxy_state, sleep
from ..web import redirect, render, toast
from .apps import _app, _deploying

router = APIRouter(dependencies=[Depends(current_user)])
CHANGED = {"sleep-changed": True}
PATIENCE = 25  # s; dłuższe budzenie toczy się dalej w tle, a przeglądarka dostaje odpowiedź


@router.get("/apps/{app_id}/sleep")
async def card(request: Request, app: dict = Depends(_app), panel: Panel = Depends(get_panel),
               user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT_MODIFICATIONS))):  # fmt: skip
    conf = sleep.config(panel)
    return render(request, "apps/_sleep.html", app=app, conf=conf, choice=sleep.choice(app), blocked=sleep.blocked(panel, app),
                  wanted=sleep.wanted(app, conf), after=sleep.label(sleep.idle_minutes(app, conf)), minutes=sleep.MINUTES, label=sleep.label,
                  waking=sleep.waking(app["id"]), old=await proxy_state.gateways_older_than(panel, sleep.SINCE),
                  version=".".join(map(str, sleep.SINCE)))  # fmt: skip


@router.post("/apps/{app_id}/sleep")
async def save(request: Request, app: dict = Depends(_app), panel: Panel = Depends(get_panel),
               user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT_MODIFICATIONS))):  # fmt: skip
    form = await request.form()
    await sleep.save_choice(panel, app, str(form.get("mode") or ""), sleep.parse_minutes(form.get("minutes")))
    return toast(t("sleep.saved_choice"), extra=CHANGED)


async def _finish(request: Request, app: dict, work, done: str):
    task = asyncio.ensure_future(work)
    sleep._TASKS.add(task)
    task.add_done_callback(sleep._TASKS.discard)
    await asyncio.wait({task}, timeout=PATIENCE)
    if not task.done():
        return toast(t("sleep.in_progress"), extra=CHANGED)
    if task.exception():
        return toast(getattr(task.exception(), "detail", None) or str(task.exception()), "err", status=400)
    return redirect(request, f"/apps/{app['id']}", done)


@router.post("/apps/{app_id}/sleep/now")
async def now(request: Request, app: dict = Depends(_app), panel: Panel = Depends(get_panel),
              user: dict = Depends(require(Permission.ALLOW_MODIFY_DOCKERS))):  # fmt: skip
    if _deploying(panel, app):
        return toast(t("msg.deploy_running"), "warn", status=409)
    if app["status"] != "running":
        return toast(t("sleep.only_running"), "err", status=400)
    if old := await proxy_state.gateways_older_than(panel, sleep.SINCE):
        return toast(t("sleep.old_gateway", name=", ".join(old), version=".".join(map(str, sleep.SINCE))), "err", status=400)
    return await _finish(request, app, sleep.put_to_sleep(panel, app["id"]), t("sleep.now_asleep"))


@router.post("/apps/{app_id}/sleep/wake")
async def wake(request: Request, app: dict = Depends(_app), panel: Panel = Depends(get_panel),
               user: dict = Depends(require(Permission.ALLOW_MODIFY_DOCKERS))):  # fmt: skip
    return await _finish(request, app, sleep.wake(panel, app["id"]), t("sleep.now_awake"))
