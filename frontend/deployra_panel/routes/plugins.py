"""Ustawienia → Pluginy: lista, włączanie, ustawienia, wgrywanie ZIP i usuwanie. Do tego tajne adresy pluginów (`/hooks/plugin/…`)."""

from __future__ import annotations

import io
import json
import tempfile
import zipfile
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response

from ..context import Panel, get_panel
from ..deps import Forbidden, current_user, require
from ..i18n import t
from ..permissions import Permission, has
from ..plugins import MAX_ZIP, Plugin, localized
from ..web import redirect, render, toast

router = APIRouter(dependencies=[Depends(current_user)])
public = APIRouter()  # bez sesji: tajny token w adresie
MAX_HOOK = 1024 * 1024
EXAMPLE = next((p for p in (Path(__file__).parents[i] / "examples" / "plugins" / "notes" for i in (2, 3)) if p.is_dir()), None)  # obraz / repo
SETTINGS = Depends(require(Permission.ALLOW_SETTINGS))
RISKY = Depends(require(Permission.ALLOW_RISKY_SETTINGS))


@router.get("/settings/plugins")
def page(request: Request, panel: Panel = Depends(get_panel), user: dict = SETTINGS):
    plugins = sorted(panel.plugins.plugins.values(), key=lambda p: (not p.builtin, p.name.lower()))
    return render(request, "settings/plugins.html", title=t("settings.tab_plugins"), tab="plugins", plugins=plugins,
                  plugins_dir=panel.config.plugins_dir, example=EXAMPLE is not None)  # fmt: skip


@router.get("/settings/plugins/example.zip")
def example(user: dict = SETTINGS):
    """Przykładowy plugin do przeróbki; ten sam plik można od razu wgrać."""
    if EXAMPLE is None:
        raise HTTPException(404)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(p for p in EXAMPLE.rglob("*") if p.is_file() and "__pycache__" not in p.parts):
            zf.write(path, f"{EXAMPLE.name}/{path.relative_to(EXAMPLE).as_posix()}")
    return Response(buffer.getvalue(), media_type="application/zip", headers={"Content-Disposition": f'attachment; filename="{EXAMPLE.name}.zip"'})


def _may_run(plugin: Plugin | None, user: dict) -> None:
    """Kod z zewnątrz działa z pełnymi uprawnieniami panelu, więc uruchamia go tylko ktoś z ryzykownymi ustawieniami."""
    if plugin and "code" in plugin.capabilities and not plugin.builtin and not has(user, Permission.ALLOW_RISKY_SETTINGS):
        raise Forbidden(t("plugins.code_needs_risky"))


def _base(request: Request, panel: Panel) -> str:
    """Adres panelu dla innych programów: domena, a bez niej to, co jest w pasku przeglądarki."""
    domain = str(panel.db.setting("panel_domain") or "").strip()
    return f"https://{domain}" if domain else str(request.base_url).rstrip("/")


@router.get("/settings/plugins/{plugin_id}")
def detail(request: Request, plugin_id: str, panel: Panel = Depends(get_panel), user: dict = SETTINGS):
    plugin = panel.plugins._get(plugin_id)
    fields = [{"spec": f, "value": panel.plugins.value(plugin, f.key)} for f in (plugin.manifest.settings if plugin.manifest else [])]
    for item in fields:
        if item["spec"].type == "secret":  # do przeglądarki idzie tylko to, czy sekret jest zapisany
            item["value"] = bool(item["value"])
    hooks = panel.plugins.hook_list(plugin, _base(request, panel)) if plugin.enabled else []
    return render(request, "settings/plugin.html", title=plugin.name, tab="plugins", plugin=plugin, fields=fields, hooks=hooks, text=localized)


@router.post("/settings/plugins/{plugin_id}/settings")
async def save_settings(request: Request, plugin_id: str, panel: Panel = Depends(get_panel), user: dict = SETTINGS):
    form = await request.form()
    plugin = await run_in_threadpool(panel.plugins.save_settings, plugin_id, form)
    return redirect(request, f"/settings/plugins/{plugin.id}", t("plugins.settings_saved", name=plugin.name))


@router.post("/settings/plugins/{plugin_id}/hooks/{name}/renew")
def renew_hook(request: Request, plugin_id: str, name: str, panel: Panel = Depends(get_panel), user: dict = SETTINGS):
    plugin = panel.plugins._get(plugin_id)
    if name not in plugin.hooks:
        raise LookupError(t("plugins.not_found"))
    panel.plugins.hook_token(plugin, name, fresh=True)
    return redirect(request, f"/settings/plugins/{plugin.id}", t("plugins.hook_renewed"))


@router.post("/settings/plugins/{plugin_id}/reload")
def reload(request: Request, plugin_id: str, panel: Panel = Depends(get_panel), user: dict = SETTINGS):
    _may_run(panel.plugins.plugins.get(plugin_id), user)
    plugin = panel.plugins.reload(plugin_id)
    if plugin.error:
        return redirect(request, "/settings/plugins", t("plugins.failed", name=plugin.name, error=plugin.error), "err")
    return redirect(request, "/settings/plugins", t("plugins.reloaded", name=plugin.name))


@router.post("/settings/plugins/rescan")
def rescan(request: Request, panel: Panel = Depends(get_panel), user: dict = SETTINGS):
    panel.plugins.discover()
    return redirect(request, "/settings/plugins", t("plugins.rescanned", count=len(panel.plugins.plugins)))


@router.post("/settings/plugins/{plugin_id}/enable")
def enable(request: Request, plugin_id: str, panel: Panel = Depends(get_panel), user: dict = SETTINGS):
    _may_run(panel.plugins.plugins.get(plugin_id), user)
    plugin = panel.plugins.enable(plugin_id)
    if plugin.error:
        return redirect(request, "/settings/plugins", t("plugins.failed", name=plugin.name, error=plugin.error), "err")
    return redirect(request, "/settings/plugins", t("plugins.enabled", name=plugin.name))


@router.post("/settings/plugins/{plugin_id}/disable")
def disable(request: Request, plugin_id: str, panel: Panel = Depends(get_panel), user: dict = SETTINGS):
    plugin = panel.plugins.disable(plugin_id)
    return redirect(request, "/settings/plugins", t("plugins.disabled", name=plugin.name))


@router.post("/settings/plugins/upload")
async def upload(request: Request, file: UploadFile, panel: Panel = Depends(get_panel), user: dict = RISKY):
    if not (file.filename or "").lower().endswith(".zip"):
        return toast(t("plugins.zip_only"), "err", status=400)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "plugin.zip"
        size = 0
        with path.open("wb") as out:
            while chunk := await file.read(1 << 20):
                size += len(chunk)
                if size > MAX_ZIP:
                    return toast(t("plugins.zip_too_big"), "err", status=413)
                out.write(chunk)
        plugin = await run_in_threadpool(panel.plugins.install_zip, path)
    if plugin.error:
        return redirect(request, "/settings/plugins", t("plugins.failed", name=plugin.name, error=plugin.error), "err")
    return redirect(request, "/settings/plugins", t("plugins.installed", name=plugin.name))


@router.post("/settings/plugins/{plugin_id}/delete")
def delete(request: Request, plugin_id: str, panel: Panel = Depends(get_panel), user: dict = RISKY):
    name = panel.plugins._get(plugin_id).name
    panel.plugins.remove(plugin_id)
    return redirect(request, "/settings/plugins", t("plugins.removed", name=name))


@public.post("/hooks/plugin/{plugin_id}/{name}/{token}")
async def plugin_hook(request: Request, plugin_id: str, name: str, token: str, panel: Panel = Depends(get_panel)):
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_HOOK:
            raise HTTPException(413, t("plugins.hook_too_big"))
    text = body.decode("utf-8", "replace")
    try:
        data = json.loads(text)
    except ValueError:
        data = text
    result = await panel.plugins.call_hook(plugin_id, name, token, data)
    return JSONResponse({"ok": True} if result is None else result)
