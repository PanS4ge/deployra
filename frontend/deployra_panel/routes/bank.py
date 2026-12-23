"""Bank danych konta bez wglądu we wszystkie bazy: własne połączenia i bazy własnych aplikacji (zasady w `services/bank.py`)."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Request

from ..context import Panel, get_panel
from ..deps import current_user
from ..i18n import t
from ..services import bank, databases
from ..web import redirect, render, toast
from .databases import browser_page, row_action, sql_result

router = APIRouter(dependencies=[Depends(current_user)])


async def _source(panel: Panel, user: dict, key: str) -> databases.Source:
    try:
        return await bank.resolve(panel, user, key)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc


def _own(panel: Panel, user: dict, conn_id: int) -> dict:
    try:
        return bank.own_connection(panel, user, conn_id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.get("/bank")
def bank_page(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(current_user)):
    if bank.sees_all(user):
        return redirect(request, "/databases")
    return render(request, "databases/bank.html", title=t("db.title"), connections=bank.own_connections(panel, user), nodes=bank.nodes_for(panel, user),
                  home="/bank")  # fmt: skip


@router.get("/bank/discovered")
async def discovered(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(current_user)):
    return render(request, "databases/_discovered.html", items=await bank.own_containers(panel, user), home="/bank")


@router.post("/bank/connections")
async def create_connection(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(current_user)):
    values = await asyncio.to_thread(bank.parse_form, panel, user, await request.form())
    return redirect(request, f"/bank/c{databases.create(panel, values)}", t("db.saved"))


@router.post("/bank/connections/test")
async def test_connection(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(current_user)):
    form = await request.form()
    existing = _own(panel, user, int(form["conn_id"])) if str(form.get("conn_id") or "").isdigit() else None
    values = await asyncio.to_thread(bank.parse_form, panel, user, form, existing)
    if existing and "password" not in values:
        values["password"] = existing.get("password")
    source = await asyncio.to_thread(bank.guarded, panel, databases.connection_source(panel, {"id": 0, **values}))
    try:
        data = await databases.call(panel, source, "overview", timeout=30)
    except databases.DbError as exc:
        return toast(t("db.test_failed", error=str(exc)), "err")
    return toast(t("db.test_ok", version=data.get("version", "?"), user=data.get("user", "?")))


@router.post("/bank/connections/{conn_id}")
async def update_connection(conn_id: int, request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(current_user)):
    existing = _own(panel, user, conn_id)
    databases.update(panel, conn_id, await asyncio.to_thread(bank.parse_form, panel, user, await request.form(), existing))
    return redirect(request, f"/bank/c{conn_id}", t("db.saved"))


@router.post("/bank/connections/{conn_id}/login")
def connection_login(conn_id: int, request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(current_user)):
    return render(request, "databases/_login.html", login=bank.login(panel, _own(panel, user, conn_id)))


@router.post("/bank/connections/{conn_id}/delete")
def delete_connection(conn_id: int, request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(current_user)):
    if _own(panel, user, conn_id).get("container"):  # jedyny ślad po haśle do bazy założonej przez administratora
        raise ValueError(t("bank.managed"))
    databases.delete(panel, conn_id)
    return redirect(request, "/bank", t("db.deleted"))


@router.get("/bank/{key}")
async def browser(key: str, request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(current_user)):
    return await browser_page(request, panel, await _source(panel, user, key), "/bank", True)


@router.post("/bank/{key}/row/{op}")
async def row(key: str, op: str, request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(current_user)):
    return await row_action(request, panel, await _source(panel, user, key), op)


@router.post("/bank/{key}/sql")
async def run_sql(key: str, request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(current_user)):
    return await sql_result(request, panel, await _source(panel, user, key))
