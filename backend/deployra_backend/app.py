"""Aplikacja FastAPI backendu."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from loguru import logger

from deployra_common import i18n
from deployra_common.i18n import tr
from deployra_common.server import BufferBody

from .context import Context
from .routes import apps_routes, db_routes, docker_routes, pve_routes, share_routes, stack_routes, system


def _docker_errors() -> tuple[type, type]:
    try:
        from docker import errors

        return errors.NotFound, errors.APIError
    except ImportError:  # pragma: no cover
        return LookupError, RuntimeError


async def ensure_sftp(ctx: Context) -> None:
    """Uruchamia serwer SFTP (leniwie — przy pierwszym koncie albo starcie z kontami)."""
    if ctx.sftp or not ctx.config.sftp_enabled:
        return
    from .services.sftp_server import SftpService

    service = SftpService(ctx.state, ctx.config.sites_dir, ctx.config.data_dir / "ssh_host_ed25519_key")
    try:
        port = ctx.state.get("sftp_port") or ctx.config.sftp_port
        await service.start(ctx.config.sftp_bind or getattr(ctx, "bind_host", ""), port)
        ctx.sftp = service
    except OSError as exc:
        logger.error(tr("node.log.sftp_failed", error=exc))


async def _keep_vpn(ctx: Context) -> None:
    """Pilnuje tuneli WireGuard aplikacji (po restarcie serwera, padzie tunelu, zmianie IP serwera VPN)."""
    from .services import vpn

    while True:
        await asyncio.sleep(vpn.INTERVAL)
        try:
            await asyncio.to_thread(vpn.keep_up, ctx)
        except Exception as exc:  # noqa: BLE001 — pętla ma żyć tak długo jak węzeł
            logger.warning(f"vpn: {exc}")


def create_app(ctx: Context, *, start_services: bool = True, bind_host: str = "") -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        ctx.bind_host = bind_host
        keeper = None
        if start_services:
            from .services import self_update, transfer

            self_update.mark_booted(ctx.config)  # po samodzielnej aktualizacji: znak dla pomocnika, że nowa wersja wstała
            transfer.cleanup(ctx.config)  # paczki po przerwanych przenosinach
            if ctx.state.get("sftp_users"):  # asyncssh to ~20 MB RAM — ładujemy dopiero, gdy są konta
                await ensure_sftp(ctx)
            keeper = asyncio.create_task(_keep_vpn(ctx))
        yield
        if keeper:
            keeper.cancel()
        await asyncio.to_thread(ctx.pve.close)
        if ctx.sftp:
            await ctx.sftp.stop()

    app = FastAPI(title="Deployra Backend", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.ctx = ctx
    i18n.language_middleware(app)
    app.add_middleware(BufferBody)  # podpis formularzy z plikami (FastAPI czyta je przed zależnościami)

    not_found, api_error = _docker_errors()

    @app.exception_handler(not_found)
    async def _not_found(_: Request, exc: Exception) -> JSONResponse:
        return JSONResponse({"detail": tr("node.not_found", what=getattr(exc, "explanation", None) or exc)}, status_code=404)

    @app.exception_handler(api_error)
    async def _api_error(_: Request, exc: Exception) -> JSONResponse:
        return JSONResponse({"detail": getattr(exc, "explanation", None) or str(exc)}, status_code=409)

    @app.exception_handler(ValueError)
    async def _value(_: Request, exc: ValueError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(PermissionError)
    async def _perm(_: Request, exc: PermissionError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=403)

    @app.exception_handler(LookupError)
    async def _lookup(_: Request, exc: LookupError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=404)

    @app.exception_handler(RuntimeError)
    async def _runtime(_: Request, exc: RuntimeError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=409)

    app.include_router(system.public)
    app.include_router(system.router)
    app.include_router(docker_routes.router)
    app.include_router(docker_routes.upload_router)
    app.include_router(docker_routes.ws_router)
    app.include_router(stack_routes.router)  # przed `apps_routes`, które bierze każde `/stacks/{nazwa}/{akcja}`
    app.include_router(apps_routes.router)
    app.include_router(apps_routes.upload_router)
    app.include_router(db_routes.router)
    app.include_router(share_routes.router)
    app.include_router(pve_routes.router)
    app.include_router(pve_routes.ws_router)
    return app
