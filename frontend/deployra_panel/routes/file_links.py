"""Udostępnianie plików linkiem: strona w panelu (`router`) i pobieranie bez logowania (`public`)."""

from __future__ import annotations

import asyncio
import secrets
from typing import Any

import httpx
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, RedirectResponse, Response, StreamingResponse
from loguru import logger

from deployra_common.client import RemoteError

from ..context import Panel, get_panel
from ..deps import require
from ..i18n import lang, t
from ..permissions import Permission
from ..security import client_ip
from ..services import audit, file_links
from ..web import redirect, render, templates

ADMIN = Depends(require(Permission.ALLOW_PROXY))  # link wystawia coś na domenie, tak jak host proxy
router = APIRouter()
public = APIRouter()


# --- panel -------------------------------------------------------------------------------------------


def _link(link_id: int, panel: Panel = Depends(get_panel)) -> dict[str, Any]:
    link = panel.db.get("file_links", link_id)
    if not link:
        raise HTTPException(404, t("share.err.gone"))
    return link


@router.get("/share")
def page(request: Request, new: int = 0, panel: Panel = Depends(get_panel), user: dict = ADMIN):
    links = file_links.listing(panel, str(request.base_url))
    return render(
        request, "share.html", title=t("share.title"), links=links, made=next((x for x in links if x["id"] == new and x["state"] == "active"), None),
        nodes=panel.db.fetchall("SELECT * FROM nodes WHERE status = 'paired' ORDER BY name"), domains=file_links.domains(panel),
        panel_host=str(panel.db.setting("panel_domain") or "") or request.url.netloc, gateway=bool(panel.gateway_client()), chunk=file_links.CHUNK,
    )  # fmt: skip


@router.post("/share")
async def create(request: Request, panel: Panel = Depends(get_panel), user: dict = ADMIN):
    link = await file_links.start(panel, user, await request.form())
    return JSONResponse({"id": link["id"]})


@router.post("/share/{link_id}/part")
async def part(request: Request, offset: int, link: dict = Depends(_link), panel: Panel = Depends(get_panel), user: dict = ADMIN):
    if int(request.headers.get("content-length") or file_links.CHUNK + 1) > file_links.CHUNK:  # zanim treść trafi do pamięci
        raise ValueError(t("share.err.changed"))
    return JSONResponse({"size": await file_links.write(panel, link, offset, await request.body())})


@router.post("/share/{link_id}/done")
async def done(request: Request, link: dict = Depends(_link), panel: Panel = Depends(get_panel), user: dict = ADMIN):
    message, level = await file_links.finish(panel, link)
    return redirect(request, f"/share?new={link['id']}", message, level)


@router.post("/share/{link_id}/delete")
async def delete(request: Request, link: dict = Depends(_link), panel: Panel = Depends(get_panel), user: dict = ADMIN):
    gone = await file_links.close(panel, link)
    return redirect(request, "/share", t("share.deleted" if gone else "share.deleted_later"), "ok" if gone else "warn")


# --- pobieranie ----------------------------------------------------------------------------------------


def _page(request: Request, link: dict[str, Any] | None, *, status: int = 200, error: str | None = None, ready: bool = False,
          action: str = "") -> Response:  # fmt: skip
    """Strona pobierania. Skrypt startuje pobieranie sam, a podgląd linku w komunikatorze (bez skryptów) nie zużywa limitu."""
    nonce = secrets.token_urlsafe(16)
    response = templates.TemplateResponse(
        request, "share_public.html",
        {"t": t, "lang": lang(), "nonce": nonce, "link": link, "error": error, "ask": bool(link and link["password"]) and not ready,
         "action": action or (link or {}).get("token")},
        status_code=status,
    )  # fmt: skip
    response.headers["Content-Security-Policy"] = (
        f"default-src 'none'; style-src 'unsafe-inline'; script-src 'nonce-{nonce}'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    return response


def _gone(request: Request) -> Response:
    return _page(request, None, status=404)


@public.get("/_dl/{token}")
def landing(token: str, request: Request, panel: Panel = Depends(get_panel)):
    link = file_links.by_token(panel, token)
    ready = bool(link) and file_links.has_pass(panel, link, request.cookies.get(file_links.cookie_name(link)))
    if not link or (file_links.state(link) != "active" and not ready):
        return _gone(request)
    return _page(request, link, ready=ready)


@public.post("/_dl/{token}")
async def begin(token: str, request: Request, password: str = Form(""), panel: Panel = Depends(get_panel)):
    """Sprawdza hasło, liczy pobranie i odsyła do pliku z przepustką w ciasteczku."""
    link = await run_in_threadpool(file_links.by_token, panel, token)
    if not link:
        return _gone(request)
    cookie, target = file_links.cookie_name(link), RedirectResponse(f"{token}/file", status_code=303)  # względny, bo link bywa pod „/” i pod „/_dl/”
    if file_links.has_pass(panel, link, request.cookies.get(cookie)):  # ponowienie w tej samej przeglądarce
        return target
    if file_links.state(link) != "active":
        return _gone(request)
    ip = client_ip(request, panel.trusted_proxies())
    if link["password"]:
        limiter, key = panel.file_limiter, str(link["id"])
        if not await run_in_threadpool(limiter.blocked, ip):
            await asyncio.sleep(await run_in_threadpool(limiter.delay, key))
        ticket = await run_in_threadpool(limiter.attempt, ip, key)
        if ticket is None:
            return _page(request, link, status=429, error=t("share.pub.too_many"))
        if not file_links.check_password(panel, link, password):
            return _page(request, link, status=401, error=t("share.pub.bad_password"))
        await run_in_threadpool(limiter.release, ticket)
    if not await run_in_threadpool(file_links.take, panel, link):  # ktoś właśnie wziął ostatnie pobranie
        return _gone(request)
    await run_in_threadpool(audit.record, panel, "file_download", ip=ip, target=link["name"])
    secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    # bez `path`: przeglądarka sama zawęzi ciasteczko do katalogu linku, a aplikacja z tej domeny go nie zobaczy
    target.set_cookie(cookie, file_links.make_pass(panel, link), max_age=file_links.PASS_TTL, path=None, httponly=True, samesite="lax", secure=secure)
    return target


@public.get("/_dl/{token}/file")
async def download(token: str, request: Request, panel: Panel = Depends(get_panel)):
    link = await run_in_threadpool(file_links.by_token, panel, token)
    if not link or not file_links.has_pass(panel, link, request.cookies.get(file_links.cookie_name(link))):
        return RedirectResponse(f"../{token}", status_code=303) if link else _gone(request)
    node = panel.node(link["node_id"])
    wanted = {k: v for k in ("range", "if-range") if (v := request.headers.get(k))}
    try:
        source = panel.node_client(node or {"status": "gone"}).stream("GET", f"/api/shares/{link['file_id']}", headers=wanted)
        answer = await source.__aenter__()
    except (RemoteError, httpx.HTTPError, LookupError) as exc:
        if isinstance(exc, RemoteError) and exc.status == 416:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{int(link['size'])}"})
        logger.warning(f"plik linku #{link['id']}: {type(exc).__name__}: {exc}")
        return _page(request, link, status=503, error=t("share.pub.node_silent"), ready=True, action=f"../{token}")

    async def body():
        try:
            async for piece in answer.aiter_raw(1 << 18):
                yield piece
        finally:
            await source.__aexit__(None, None, None)

    headers = {k: v for k in ("content-length", "content-range", "accept-ranges", "etag", "last-modified") if (v := answer.headers.get(k))}
    return StreamingResponse(body(), status_code=answer.status_code, media_type="application/octet-stream", headers={
        **headers, "Content-Disposition": file_links.disposition(link["name"]), "X-Accel-Buffering": "no", "X-Robots-Tag": "noindex"})  # fmt: skip


@public.get("/_dl/{path:path}")
def nothing(path: str, request: Request):
    """Reszta adresów domeny tylko na pliki, także jej strona główna."""
    return _gone(request)
