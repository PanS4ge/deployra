"""Proxmox podłączony do węzła po SSH: klucz węzła, akceptacja klucza hosta, odłączenie i terminal (panel ↔ węzeł ↔ Proxmox)."""

from __future__ import annotations

import time
from typing import Any
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Depends, Form, Request, WebSocket
from fastapi.concurrency import run_in_threadpool
from loguru import logger

from deployra_common.client import RemoteError

from ..context import Panel, get_panel
from ..deps import node_or_404, require, same_origin, ws_session, ws_still_allowed
from ..i18n import t
from ..permissions import Permission, has
from ..security import Sessions, client_ip
from ..services import deploy, node_ssh
from ..web import redirect, render, toast
from .terminal import bridge

router = APIRouter()
SSH = Permission.ALLOW_NODE_SSH
SINCE, SINCE_TEXT = (4, 2, 0), "4.2.0"


def remote(node: dict) -> dict | None:
    """Proxmox podłączony do węzła po SSH (None, gdy go nie ma albo węzeł sam stoi na Proxmoxie)."""
    return (node.get("info") or {}).get("proxmox_ssh") or None


async def _refresh(panel: Panel, node: dict) -> None:
    """Przełącznik CT i zakładka Proxmox biorą dane z zapisanych informacji o węźle."""
    try:
        panel.db.update("nodes", node["id"], info=await panel.node_client(node).get("/api/info"))
    except (RemoteError, httpx.HTTPError, OSError) as exc:
        logger.warning(f"Proxmox SSH, {node['name']}: {exc}")


@router.get("/nodes/{node_id}/proxmox/ssh")
async def card(request: Request, node: dict = Depends(node_or_404), panel: Panel = Depends(get_panel), user: dict = Depends(require(SSH))):
    """Karta w ustawieniach węzła, ładowana osobno, żeby wyłączony węzeł nie wstrzymywał całej strony."""
    values: dict[str, Any] = {"node": node, "status": None, "error": None, "since": None}
    if not deploy.node_since(node, SINCE):
        values["since"] = SINCE_TEXT
    else:
        try:
            values["status"] = await panel.node_client(node).get("/api/proxmox/ssh")
        except RemoteError as exc:
            values["error"] = exc.detail
        except (httpx.HTTPError, OSError):
            values["error"] = t("msg.offline")
    return render(request, "nodes/_proxmox_ssh.html", **values)


@router.post("/nodes/{node_id}/proxmox/ssh/hostkey")
async def host_key(request: Request, host: str = Form(""), port: int = Form(22), node: dict = Depends(node_or_404),
                   panel: Panel = Depends(get_panel), user: dict = Depends(require(SSH))):  # fmt: skip
    target = {"host": host.strip(), "port": port}
    result = await panel.node_client(node).post("/api/proxmox/ssh/hostkey", json=target)
    return render(request, "nodes/_proxmox_hostkey.html", node=node, fingerprint=result["fingerprint"], **target)


@router.post("/nodes/{node_id}/proxmox/ssh/connect")
async def connect(request: Request, host: str = Form(...), port: int = Form(22), fingerprint: str = Form(...), node: dict = Depends(node_or_404),
                  panel: Panel = Depends(get_panel), user: dict = Depends(require(SSH))):  # fmt: skip
    body = {"host": host.strip(), "port": port, "fingerprint": fingerprint.strip()}
    found = await panel.node_client(node).post("/api/proxmox/ssh/connect", json=body, timeout=60)
    logger.warning(f"Proxmox SSH: {user['email']} podłączył Proxmoxa do węzła {node['name']} ({body['fingerprint']})")
    await _refresh(panel, node)
    return redirect(request, f"/nodes/{node['id']}/proxmox", t("pve.connected", lxc=found["lxc"], qemu=found["qemu"], docker=found["docker"]))


@router.post("/nodes/{node_id}/proxmox/ssh/disconnect")
async def disconnect(request: Request, node: dict = Depends(node_or_404), panel: Panel = Depends(get_panel), user: dict = Depends(require(SSH))):
    await panel.node_client(node).delete("/api/proxmox/ssh")
    await _refresh(panel, node)
    return redirect(request, f"/nodes/{node['id']}/settings#proxmox", t("pve.disconnected"))


@router.get("/nodes/{node_id}/proxmox/ssh/terminal")
def terminal_page(request: Request, node: dict = Depends(node_or_404), user: dict = Depends(require(SSH))):
    title = f"Proxmox · {node['name']}"
    if not remote(node):
        return redirect(request, f"/nodes/{node['id']}/settings#proxmox", t("pve.not_connected"), "warn")
    if not Sessions.reauth_fresh(user, node_ssh.REAUTH_SECONDS):
        return render(request, "nodes/ssh_reauth.html", title=title, heading_text=title, node=node, to="proxmox")
    return render(request, "nodes/terminal.html", title=title, heading=title, node=node, ssh_mode=True, ep="local", cid="",
                  ws_path=f"/nodes/{node['id']}/proxmox/ssh/ws")  # fmt: skip


@router.websocket("/nodes/{node_id}/proxmox/ssh/ws")
async def terminal_ws(websocket: WebSocket, node_id: int, cols: int = 120, rows: int = 32) -> None:
    """Powłoka roota na Proxmoxie: te same warunki co WebSSH (uprawnienie, Origin, świeże potwierdzenie hasłem i 2FA)."""
    panel: Panel = websocket.app.state.panel
    session = await ws_session(websocket, panel)
    if not session or not has(session, SSH) or session.get("scoped"):
        await websocket.close(code=4401)
        return
    if not same_origin(websocket):
        await websocket.close(code=4403)
        return
    if not Sessions.reauth_fresh(session, node_ssh.REAUTH_SECONDS):
        await websocket.close(code=4428)
        return
    node = panel.node(node_id)
    if not node or not remote(node):
        await websocket.close(code=4400)
        return
    await websocket.accept()
    from ..services import audit

    entry = {"user": session, "ip": client_ip(websocket, panel.trusted_proxies()), "target": f"{node['name']}/proxmox"}
    await run_in_threadpool(audit.record, panel, "ssh_open", **entry)
    started = time.time()
    try:
        await bridge(websocket, panel.node_client(node), "/api/proxmox/ssh/terminal?" + urlencode({"cols": max(cols, 10), "rows": max(rows, 2)}),
                     lambda: ws_still_allowed(websocket, panel, lambda s: has(s, SSH) and not s.get("scoped")))  # fmt: skip
    finally:
        await run_in_threadpool(audit.record, panel, "ssh_close", **entry, seconds=int(time.time() - started))
