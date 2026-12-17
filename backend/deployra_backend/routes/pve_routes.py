"""Proxmox po SSH: klucz węzła, akceptacja klucza hosta, podłączenie i terminal na Proxmoxie."""

from __future__ import annotations

import asyncio
import json
import time

from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field

from deployra_common.i18n import tr

from ..context import Context, get_ctx
from . import signed

router = APIRouter(prefix="/api/proxmox/ssh", dependencies=[Depends(signed)])
ws_router = APIRouter(prefix="/api/proxmox/ssh")
IDLE_SECONDS = 30 * 60


class Target(BaseModel):
    host: str = Field(max_length=253)
    port: int = 22


class ConnectBody(Target):
    fingerprint: str = Field(max_length=100)


def _remote_only(ctx: Context) -> None:
    if ctx.config.proxmox:
        raise HTTPException(409, tr("node.pve.is_proxmox"))


@router.get("")
def status(ctx: Context = Depends(get_ctx)) -> dict:
    _remote_only(ctx)
    return {"public_key": ctx.pve.public_key(), "connected": ctx.pve.public()}


@router.post("/hostkey")
async def host_key(body: Target, ctx: Context = Depends(get_ctx)) -> dict:
    _remote_only(ctx)
    fingerprint, _ = await ctx.pve.fetch_host_key(body.host, body.port)
    return {"fingerprint": fingerprint}


@router.post("/connect")
def connect(body: ConnectBody, ctx: Context = Depends(get_ctx)) -> dict:
    _remote_only(ctx)
    entities = ctx.pve.configure(body.host, body.port, body.fingerprint)
    return {"lxc": sum(e["kind"] == "lxc" for e in entities), "qemu": sum(e["kind"] == "qemu" for e in entities),
            "docker": sum(e["has_docker"] for e in entities)}  # fmt: skip


@router.delete("")
def disconnect(ctx: Context = Depends(get_ctx)) -> dict:
    _remote_only(ctx)
    ctx.pve.forget()
    return {"ok": True}


@ws_router.websocket("/terminal")
async def terminal(websocket: WebSocket, cols: int = 120, rows: int = 32) -> None:
    """Powłoka roota na Proxmoxie: bajty binarne = PTY, tekst JSON = sterowanie (jak terminal kontenera)."""
    ctx: Context = websocket.app.state.ctx
    try:
        ctx.guard.check_websocket(websocket)
    except (PermissionError, HTTPException):
        await websocket.close(code=4401)
        return
    await websocket.accept()
    try:
        conn = await ctx.pve.connect()
    except RuntimeError as exc:
        await websocket.send_text(json.dumps({"type": "error", "message": str(exc)}))
        await websocket.close()
        return
    last = time.monotonic()
    try:
        async with conn:
            process = await conn.create_process(term_type="xterm-256color", term_size=(max(cols, 10), max(rows, 2)), encoding=None)

            async def pump_out() -> None:
                while data := await process.stdout.read(65536):
                    await websocket.send_bytes(data)

            async def pump_in() -> None:
                nonlocal last
                while True:
                    message = await websocket.receive()
                    if message["type"] == "websocket.disconnect":
                        return
                    if message.get("bytes"):
                        last = time.monotonic()
                        process.stdin.write(message["bytes"])
                    elif message.get("text"):
                        try:
                            control = json.loads(message["text"])
                        except ValueError:
                            continue
                        if control.get("type") == "resize":
                            process.change_terminal_size(max(int(control.get("cols", 80)), 10), max(int(control.get("rows", 24)), 2))

            async def idle() -> None:
                while time.monotonic() - last < IDLE_SECONDS:
                    await asyncio.sleep(30)

            tasks = [asyncio.create_task(pump_out()), asyncio.create_task(pump_in()), asyncio.create_task(idle())]
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in tasks:
                    task.cancel()
                process.close()
    except (WebSocketDisconnect, OSError):
        pass
    finally:
        try:
            await websocket.send_text(json.dumps({"type": "exit"}))
            await websocket.close()
        except Exception:  # noqa: BLE001 — klient już rozłączony
            pass
