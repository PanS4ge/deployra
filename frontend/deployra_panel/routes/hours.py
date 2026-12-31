"""Karta „Godziny pracy” na stronie aplikacji (zasady w `services/hours.py`)."""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, Request

from .. import clock
from ..context import Panel, get_panel
from ..deps import current_user, require
from ..i18n import t
from ..permissions import Permission
from ..services import hours
from ..web import render, toast
from .apps import _app

router = APIRouter(dependencies=[Depends(current_user)])
CHANGED = {"hours-changed": True}
START = [{"days": list(range(7)), "from": "14:00", "to": "23:00"}]


@router.get("/apps/{app_id}/hours")
def card(request: Request, app: dict = Depends(_app), user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT_MODIFICATIONS))):
    saved = app.get("work_hours") if isinstance(app.get("work_hours"), dict) else {}
    zone = saved.get("zone") if hours.of(app) else request.cookies.get(clock.COOKIE)
    return render(request, "apps/_hours.html", app=app, active=bool(hours.of(app)), windows=saved.get("windows") or START, summary=hours.describe(app),
                  zone=str(clock.zone(zone) or ""), server=clock.server_now())  # fmt: skip


@router.post("/apps/{app_id}/hours")
async def save(request: Request, app: dict = Depends(_app), panel: Panel = Depends(get_panel),
               user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT_MODIFICATIONS, Permission.ALLOW_MODIFY_DOCKERS))):  # fmt: skip
    form = await request.form()
    zone = clock.zone(request.cookies.get(clock.COOKIE))
    try:
        hours.save(panel, app["id"], bool(form.get("on")), json.loads(str(form.get("windows") or "[]")), str(zone or ""))
    except ValueError as exc:
        return toast(t("hours.need_window") if isinstance(exc, json.JSONDecodeError) else str(exc), "err", status=400)
    return toast(t("hours.saved" if form.get("on") else "hours.turned_off"), extra=CHANGED)
