"""Publiczna strona statusu (/status/<link>) i jej ustawienia w zakładce Uptime."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Request

from ..context import Panel, get_panel
from ..deps import current_user, require
from ..i18n import t
from ..permissions import Permission
from ..services import status_page
from ..web import redirect, render, toast

router = APIRouter()


@router.get("/status/{token}")
def public(request: Request, token: str, panel: Panel = Depends(get_panel)):
    data = status_page.view(panel, token)
    if data is None:
        raise HTTPException(404, t("status.gone"))
    response = render(request, "status.html", title=data["title"] or t("status.title"), data=data)
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    response.headers["Referrer-Policy"] = "no-referrer"  # adres strony jest jej jedynym zabezpieczeniem
    return response


@router.post("/uptime/status-page", dependencies=[Depends(current_user)])
async def save(request: Request, title: str = Form(""), action: str = Form("save"), panel: Panel = Depends(get_panel),
               user: dict = Depends(require(Permission.ALLOW_SETTINGS))):  # fmt: skip
    if action == "off":
        status_page.disable(panel)
        return redirect(request, "/uptime", t("status.disabled"))
    form = await request.form()
    chosen = {int(v): str(form.get(f"name_{v}") or "") for v in form.getlist("monitors") if str(v).isdigit()}
    if not chosen:
        return toast(t("status.pick_some"), "err", status=400)
    status_page.save(panel, title, chosen, new_link=action == "new_link")
    return redirect(request, "/uptime", t("status.link_changed" if action == "new_link" else "status.saved"))
