"""Zakładka „Kopie” stacka i aktualizacje jego obrazów."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Form, HTTPException, Request

from deployra_common.client import RemoteError

from ..context import Panel, get_panel
from ..deps import current_user, node_or_404, require
from ..i18n import t
from ..permissions import Permission, has
from ..services import app_updates, deploy, stack_rows, stack_updates, volume_backups
from ..web import redirect, refresh, render, toast
from .docker import _client, _q, ep_param
from .stacks import stack_name

router = APIRouter(dependencies=[Depends(current_user)])
DEPLOY = Depends(require(Permission.ALLOW_DEPLOYMENT))


def backup_place(name: str = Depends(stack_name), node: dict = Depends(node_or_404), ep: str = Depends(ep_param)) -> tuple[dict, str]:
    if ep != "local":  # węzeł pakuje dane tylko ze swojego Dockera
        raise HTTPException(409, t("vbackup.stack_only_local"))
    if not deploy.node_since(node, volume_backups.SINCE):
        raise HTTPException(409, t("guest.old_node", version=".".join(map(str, volume_backups.SINCE))))
    return node, name


async def known_row(panel: Panel, node: dict, name: str) -> dict[str, Any]:
    """Wiersz stacka, ale tylko takiego, który naprawdę jest na węźle."""
    if row := stack_rows.find(panel, node["id"], "local", name):
        return row
    await _client(panel, node).get(f"/api/stacks/{name}?ep=local")
    return stack_rows.ensure(panel, node["id"], "local", name)


def _sched(panel: Panel, node: dict, name: str) -> dict[str, Any] | None:
    row = stack_rows.find(panel, node["id"], "local", name)
    return volume_backups.schedule_for(panel, -row["id"]) if row else None


@router.get("/nodes/{node_id}/stacks/{name}/backups")
async def backups(request: Request, place: tuple = Depends(backup_place), panel: Panel = Depends(get_panel), user: dict = DEPLOY):
    node, name = place
    row = stack_rows.find(panel, node["id"], "local", name)
    try:
        data = await _client(panel, node).get(f"/api/stacks/{name}/data")
    except RemoteError as exc:
        data = {"volumes": [], "folders": [], "error": str(exc.detail)}
    card = await volume_backups.card(panel, -row["id"]) if row else {"sched": None, "items": [], "error": None}
    card["error"] = card["error"] or data.get("error")
    return render(request, "partials/volume_backups.html", base=f"/nodes/{node['id']}/stacks/{name}/backups", epq="", owner=name, data=data, **card)


@router.post("/nodes/{node_id}/stacks/{name}/backups")
async def save_backups(request: Request, place: tuple = Depends(backup_place), panel: Panel = Depends(get_panel), user: dict = DEPLOY):
    node, name = place
    form = await request.form()
    folders = None
    if has(user, Permission.ALLOW_DOCKER_HOST):  # bez tego uprawnienia zostają foldery wybrane przez administratora
        old = (_sched(panel, node, name) or {}).get("folders") or []
        offered = (await _client(panel, node).get(f"/api/stacks/{name}/data"))["folders"]
        folders = [f for f in dict.fromkeys(str(v) for v in form.getlist("folders")) if f in offered or f in old]
    volume_backups.save_form(panel, -(await known_row(panel, node, name))["id"], form, folders)
    return toast(t("vbackup.saved"), extra={"stack-backups": True})


@router.post("/nodes/{node_id}/stacks/{name}/backups/run")
async def run_backup(request: Request, place: tuple = Depends(backup_place), panel: Panel = Depends(get_panel), user: dict = DEPLOY):
    sched = _sched(panel, *place)
    if not sched:
        return toast(t("vbackup.no_schedule"), "warn", status=400)
    return redirect(request, f"/jobs/{volume_backups.start(panel, sched['id']).id}")


@router.post("/nodes/{node_id}/stacks/{name}/backups/restore")
async def restore_backup(request: Request, place: tuple = Depends(backup_place), panel: Panel = Depends(get_panel), user: dict = DEPLOY):
    name = str((await request.form()).get("name") or "")
    return redirect(request, f"/jobs/{volume_backups.restore_job(panel, _sched(panel, *place), name).id}")


@router.post("/nodes/{node_id}/stacks/{name}/backups/test")
async def test_backup(request: Request, place: tuple = Depends(backup_place), panel: Panel = Depends(get_panel), user: dict = DEPLOY):
    name = str((await request.form()).get("name") or "")
    return redirect(request, f"/jobs/{volume_backups.test_job(panel, _sched(panel, *place), name).id}")


# --- aktualizacje obrazów ---------------------------------------------------------------------------


def _row(name: str = Depends(stack_name), node: dict = Depends(node_or_404), ep: str = Depends(ep_param), panel: Panel = Depends(get_panel)) -> dict[str, Any] | None:
    return stack_rows.find(panel, node["id"], ep, name)


@router.post("/nodes/{node_id}/stacks/{name}/images/update")
async def update_images(request: Request, row: dict | None = Depends(_row), panel: Panel = Depends(get_panel), user: dict = DEPLOY):
    """Nowy build albo nowa wersja, o której mówi pasek na stronie stacka."""
    changes = stack_updates.plan(panel, row) if row else None
    if changes is None:
        return toast(t("appupd.nothing"), "warn")
    return redirect(request, f"/jobs/{stack_updates.start(panel, row, changes).id}")


@router.post("/nodes/{node_id}/stacks/{name}/images/ignore")
def ignore_images(row: dict | None = Depends(_row), panel: Panel = Depends(get_panel), user: dict = DEPLOY):
    if row and row.get("items"):
        panel.db.update("stacks", row["id"], ignored=app_updates.signature(row["items"]))
    return refresh(t("appupd.ignored_msg", count=1))


@router.post("/nodes/{node_id}/stacks/{name}/images/policy")
async def images_policy(policy: str = Form(""), name: str = Depends(stack_name), node: dict = Depends(node_or_404), ep: str = Depends(ep_param),
                        panel: Panel = Depends(get_panel), user: dict = DEPLOY):  # fmt: skip
    if policy not in app_updates.POLICIES:
        raise ValueError(t("appupd.bad_settings"))
    if not stack_rows.find(panel, node["id"], ep, name):
        await _client(panel, node).get(f"/api/stacks/{name}{_q(ep) or '?ep=local'}")
    stack_updates.set_policy(panel, stack_rows.ensure(panel, node["id"], ep, name)["id"], policy)
    return toast(t("msg.settings_saved"))
