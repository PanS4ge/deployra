"""Pliki udostępniane linkiem: panel zakłada plik, dosyła kawałki, czyta go dla pobierającego i kasuje."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from ..context import Context, get_ctx
from ..services import shares
from . import signed

router = APIRouter(prefix="/api/shares", dependencies=[Depends(signed)])


class NewShare(BaseModel):
    size: int = Field(ge=0)


@router.post("")
def create(body: NewShare, ctx: Context = Depends(get_ctx)) -> dict:
    return {"id": shares.create(ctx.config, body.size)}


@router.post("/{share_id}")
async def write(share_id: str, offset: int, request: Request, ctx: Context = Depends(get_ctx)) -> dict:
    return {"size": await asyncio.to_thread(shares.write, ctx.config, share_id, offset, await request.body())}


@router.get("/{share_id}")
def download(share_id: str, ctx: Context = Depends(get_ctx)) -> FileResponse:
    """Z obsługą `Range`, żeby przerwane pobieranie dało się wznowić."""
    return FileResponse(shares.existing(ctx.config, share_id), media_type="application/octet-stream")


@router.delete("/{share_id}")
def remove(share_id: str, ctx: Context = Depends(get_ctx)) -> dict:
    shares.remove(ctx.config, share_id)
    return {"ok": True}
