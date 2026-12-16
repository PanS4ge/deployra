"""„Szybkie ustawienia” na stronie aplikacji: podpięte pliki konfiguracji i wybrane klucze, zmieniane na żywo w kontenerze."""

from __future__ import annotations

import asyncio
import posixpath
from typing import Any

import httpx
from fastapi import APIRouter, Depends, Form, HTTPException, Request

from deployra_common.client import RemoteError

from ..context import Panel, get_panel
from ..deps import current_user, require
from ..i18n import t
from ..permissions import Permission
from ..services import config_values, deploy
from ..web import render, toast, toast_headers
from .apps import _app
from .docker import _p, start_path

router = APIRouter(dependencies=[Depends(current_user)])

AUTO_PIN = 12  # mały plik: od razu wszystkie klucze; większy — wybór z listy
CONFIG_DIRS = {"config", "conf", "configs", "settings", "etc", "data"}
NOISE = {"package.json", "package-lock.json", "composer.json", "composer.lock", "tsconfig.json", "pnpm-lock.yaml", "manifest.json"}
READ, WRITE = Permission.ALLOW_CONTAINER_FILES, Permission.ALLOW_CONTAINER_FILES_WRITE
ERRORS = (RemoteError, httpx.HTTPError, asyncio.TimeoutError, LookupError, ValueError)
_locks: dict[int, asyncio.Lock] = {}


class Target:
    """Kontenery jednej aplikacji — jedna lista z węzła na całe żądanie."""

    def __init__(self, panel: Panel, app: dict) -> None:
        self.panel, self.app, self.containers = panel, app, []
        self.ep, self.client = "local", None

    async def open(self) -> "Target":
        from ..services.uptime import app_containers

        node = self.panel.node(self.app["node_id"])
        if not node:
            raise LookupError(t("apps.node_missing"))
        self.ep = deploy.load(self.panel, self.app)[0].endpoint or "local"
        self.client = self.panel.node_client(node)
        found = app_containers(await self.client.get(_p("/api/containers", self.ep)) or [], self.app)
        self.containers = sorted(found, key=lambda c: c.get("state") != "running")
        if not self.containers:
            raise LookupError(t("apps.no_container", name=self.app["name"]))
        return self

    def cid(self, name: str | None) -> str:
        if not name:
            return self.containers[0]["id"]
        match = next((c for c in self.containers if c["name"] == name), None)
        if not match:
            raise LookupError(t("cfg.no_container", name=name))
        return match["id"]

    async def read(self, row: dict) -> tuple[str, str]:
        """(treść, format). ValueError/LookupError z powodem, gdy pliku nie da się użyć."""
        fmt = config_values.format_of(row["path"])
        if not fmt:
            raise ValueError(t("cfg.err_format"))
        data = await self.client.get(_p(f"/api/containers/{self.cid(row.get('container'))}/files/read", self.ep), params={"path": row["path"]})
        if data.get("is_binary") or data.get("truncated") or "�" in (data.get("content") or ""):
            raise ValueError(t("cfg.err_binary"))
        return data.get("content") or "", fmt

    async def write(self, row: dict, text: str) -> None:
        await self.client.post(_p(f"/api/containers/{self.cid(row.get('container'))}/files/write", self.ep), json={"path": row["path"], "content": text})

    async def restart(self, row: dict) -> None:
        await self.client.post(_p(f"/api/containers/{self.cid(row.get('container'))}/action/restart", self.ep))


def _reason(exc: Exception) -> str:
    if isinstance(exc, RemoteError):
        return exc.detail
    if isinstance(exc, (httpx.HTTPError, asyncio.TimeoutError)):
        return t("msg.node_not_responding")
    return str(exc)


def _row(panel: Panel, app: dict, fid: int) -> dict:
    row = panel.db.get("app_config_files", fid)
    if not row or row["app_id"] != app["id"]:
        raise HTTPException(404)
    return row


async def _file(target: Target, row: dict) -> dict[str, Any]:
    """Plik do pokazania: przypięte klucze z bieżącymi wartościami albo powód, dlaczego ich nie ma."""
    try:
        text, fmt = await target.read(row)
        found = {f.id: f for f in config_values.fields(text, fmt)}
    except ERRORS as exc:
        return {"row": row, "fields": [], "missing": [], "error": _reason(exc)}
    pinned = [(config_values.field_id(p), config_values.label(p)) for p in row.get("pinned") or []]
    return {"row": row, "fields": [found[i] for i, _ in pinned if i in found], "missing": [name for i, name in pinned if i not in found], "error": None}


async def _card(request: Request, panel: Panel, app: dict, message: str | None = None):
    rows = panel.db.fetchall("SELECT * FROM app_config_files WHERE app_id = ? ORDER BY id", [app["id"]])
    files: list[dict] = []
    if rows:
        try:
            target = await Target(panel, app).open()
            files = list(await asyncio.gather(*(_file(target, r) for r in rows)))
            await _mark_lost_on_deploy(target, files)
        except ERRORS as exc:
            files = [{"row": r, "fields": [], "missing": [], "error": _reason(exc)} for r in rows]
    return render(request, "apps/_config.html", app=app, files=files, headers=toast_headers(message) if message else None)


async def _mark_lost_on_deploy(target: Target, files: list[dict]) -> None:
    """Plik spoza wolumenów wróci przy wdrożeniu do wersji z obrazu — mówimy o tym przy pliku."""
    mounts: dict[str, list[str]] = {}
    for f in files:
        if f["error"]:
            continue
        try:
            cid = target.cid(f["row"].get("container"))
            if cid not in mounts:
                info = await target.client.get(_p(f"/api/containers/{cid}", target.ep)) or {}
                mounts[cid] = [m.get("Destination", "").rstrip("/") for m in info.get("Mounts") or []]
        except ERRORS:
            continue
        path = f["row"]["path"]
        f["temporary"] = not any(m and (path == m or path.startswith(m + "/")) for m in mounts[cid])


@router.get("/apps/{app_id}/config")
async def card(request: Request, app: dict = Depends(_app), panel: Panel = Depends(get_panel), user: dict = Depends(require(READ))):
    return await _card(request, panel, app)


@router.get("/apps/{app_id}/config/attach")
async def attach_form(request: Request, container: str = "", app: dict = Depends(_app), panel: Panel = Depends(get_panel),
                      user: dict = Depends(require(WRITE))):  # fmt: skip
    """Formularz podpięcia z plikami konfiguracji znalezionymi w katalogu aplikacji."""
    found, error, names = [], None, []
    try:
        target = await Target(panel, app).open()
        names = [c["name"] for c in target.containers]
        found = await _find(target, target.cid(container or None))
    except ERRORS as exc:
        error = _reason(exc)
    used = {(r["container"] or "", r["path"]) for r in panel.db.fetchall("SELECT * FROM app_config_files WHERE app_id = ?", [app["id"]])}
    here = "" if len(names) < 2 else container or names[0]
    return render(request, "apps/_config_attach.html", app=app, found=[p for p in found if (here, p) not in used], error=error, names=names,
                  container=container)  # fmt: skip


async def _find(target: Target, cid: str) -> list[str]:
    info = await target.client.get(_p(f"/api/containers/{cid}", target.ep)) or {}
    found = [m["Destination"] for m in info.get("Mounts") or [] if config_values.format_of(m.get("Destination") or "")]  # podpięty pojedynczy plik

    async def listing(path: str) -> list[dict]:
        try:
            data = await asyncio.wait_for(target.client.get(_p(f"/api/containers/{cid}/files", target.ep), params={"path": path}), 15)
        except ERRORS:
            return []
        return data.get("items") or []

    items = await listing(start_path(info))
    dirs = [i["path"] for i in items if i.get("is_dir") and i["name"].lower() in CONFIG_DIRS][:5]
    for extra in await asyncio.gather(*(listing(d) for d in dirs)):
        items = items + extra
    found += [i["path"] for i in items if not i.get("is_dir") and config_values.format_of(i["name"]) and i["name"] not in NOISE]
    return list(dict.fromkeys(found))[:40]


@router.post("/apps/{app_id}/config/attach")
async def attach(request: Request, path: str = Form(...), container: str = Form(""), app: dict = Depends(_app), panel: Panel = Depends(get_panel),
                 user: dict = Depends(require(WRITE))):  # fmt: skip
    row: dict[str, Any] = {"app_id": app["id"], "path": posixpath.normpath("/" + path.strip().lstrip("/")), "container": None}
    try:
        target = await Target(panel, app).open()
        if len(target.containers) > 1:  # jedyny kontener zapisujemy jako „główny” — po wdrożeniu może mieć inną nazwę
            row["container"] = container.strip() or target.containers[0]["name"]
        text, fmt = await target.read(row)
        found = config_values.fields(text, fmt)
        if not found:
            raise ValueError(t("cfg.err_empty"))
    except ERRORS as exc:
        return toast(_reason(exc), "err", status=400)
    attached = panel.db.fetchall("SELECT * FROM app_config_files WHERE app_id = ?", [app["id"]])
    if any(r["path"] == row["path"] and r["container"] == row["container"] for r in attached):
        return toast(t("cfg.already"), "warn", status=400)
    small = len(found) <= AUTO_PIN
    fid = panel.db.insert("app_config_files", **row, pinned=[list(f.path) for f in found] if small else [], restart=0)
    if small:
        return await _card(request, panel, app, t("cfg.attached", path=row["path"]))
    return _picker(request, app, _row(panel, app, fid), found)


def _picker(request: Request, app: dict, row: dict, found: list):
    pinned = {config_values.field_id(p) for p in row.get("pinned") or []}
    return render(request, "apps/_config_keys.html", app=app, row=row, found=found, pinned=pinned)


@router.get("/apps/{app_id}/config/{fid}/keys")
async def keys(request: Request, fid: int, app: dict = Depends(_app), panel: Panel = Depends(get_panel), user: dict = Depends(require(WRITE))):
    row = _row(panel, app, fid)
    try:
        text, fmt = await (await Target(panel, app).open()).read(row)
        return _picker(request, app, row, config_values.fields(text, fmt))
    except ERRORS as exc:
        return toast(_reason(exc), "err", status=400)


@router.post("/apps/{app_id}/config/{fid}/keys")
async def keys_save(request: Request, fid: int, app: dict = Depends(_app), panel: Panel = Depends(get_panel), user: dict = Depends(require(WRITE))):
    row, chosen = _row(panel, app, fid), set((await request.form()).getlist("key"))
    try:
        text, fmt = await (await Target(panel, app).open()).read(row)
        panel.db.update("app_config_files", fid, pinned=[list(f.path) for f in config_values.fields(text, fmt) if f.id in chosen])
    except ERRORS as exc:
        return toast(_reason(exc), "err", status=400)
    return await _card(request, panel, app)


@router.post("/apps/{app_id}/config/{fid}/set")
async def set_value(request: Request, fid: int, key: str = Form(...), value: str = Form(""), old: str = Form(""), app: dict = Depends(_app),
                    panel: Panel = Depends(get_panel), user: dict = Depends(require(WRITE))):  # fmt: skip
    row = _row(panel, app, fid)
    try:
        async with _locks.setdefault(fid, asyncio.Lock()):  # dwie zmiany w jednym pliku nie nadpiszą się nawzajem
            target = await Target(panel, app).open()
            text, fmt = await target.read(row)
            field = next((f for f in config_values.fields(text, fmt) if f.id == key), None)
            if not field:
                raise ValueError(t("cfg.err_gone"))
            if field.kind == "bool":  # odznaczony przełącznik nie przysyła wartości
                value = "true" if value == "true" else "false"
            if field.value == value:
                return _field(request, app, row, field)
            if field.value != old:  # plik zmienił się od otwarcia strony — pokaż, co jest teraz
                return _field(request, app, row, field, None, t("cfg.changed_meanwhile", key=field.label), "warn")
            text = config_values.replace(text, fmt, key, value)
            await target.write(row, text)
            if row.get("restart"):
                await target.restart(row)
            fresh = next(f for f in config_values.fields(text, fmt) if f.id == key)
    except ERRORS as exc:
        return toast(_reason(exc), "err", status=400)
    return _field(request, app, row, fresh, field.value, t("cfg.saved_restart" if row.get("restart") else "cfg.saved", key=fresh.label))


def _field(request: Request, app: dict, row: dict, field: Any, previous: str | None = None, message: str | None = None, level: str = "ok"):
    return render(request, "apps/_config_field.html", app=app, row=row, f=field, previous=previous,
                  headers=toast_headers(message, level) if message else None)  # fmt: skip


@router.post("/apps/{app_id}/config/{fid}/restart-mode")
def restart_mode(fid: int, restart: str = Form(""), app: dict = Depends(_app), panel: Panel = Depends(get_panel),
                 user: dict = Depends(require(WRITE)), _power: dict = Depends(require(Permission.ALLOW_MODIFY_DOCKERS))):  # fmt: skip
    _row(panel, app, fid)
    panel.db.update("app_config_files", fid, restart=int(bool(restart)))
    return toast(t("cfg.restart_on" if restart else "cfg.restart_off"))


@router.post("/apps/{app_id}/config/{fid}/detach")
async def detach(request: Request, fid: int, app: dict = Depends(_app), panel: Panel = Depends(get_panel), user: dict = Depends(require(WRITE))):
    _row(panel, app, fid)
    panel.db.delete("app_config_files", fid)
    _locks.pop(fid, None)
    return await _card(request, panel, app, t("cfg.detached"))
