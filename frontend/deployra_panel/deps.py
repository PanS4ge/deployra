"""Zależności FastAPI: zalogowany użytkownik i uprawnienia."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from typing import Any
from urllib.parse import urlparse

from fastapi import Depends, HTTPException, Request, WebSocket
from fastapi.concurrency import run_in_threadpool

from .context import Panel, get_panel
from .i18n import t
from .permissions import Permission, has
from .security import SESSION_COOKIE
from .services.account_security import has_2fa

WS_CHECK_SECONDS = 20
CONTAINER = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")


class LoginRequired(Exception):
    """Brak sesji — przekierowanie na /login."""


class Forbidden(Exception):
    def __init__(self, message: str | None = None) -> None:
        message = message or t("msg.forbidden")
        super().__init__(message)
        self.message = message


def current_user(request: Request) -> dict[str, Any]:
    user = getattr(request.state, "user", None)
    if not user:
        raise LoginRequired()
    return user


def require(*perms: Permission) -> Callable[..., dict[str, Any]]:
    def dependency(user: dict = Depends(current_user)) -> dict[str, Any]:
        if not all(has(user, perm) for perm in perms):
            raise Forbidden()
        return user

    return dependency


def require_any(*perms: Permission) -> Callable[..., dict[str, Any]]:
    """Wystarczy jedno z uprawnień (np. podgląd, który ma sens przy kilku różnych)."""

    def dependency(user: dict = Depends(current_user)) -> dict[str, Any]:
        if not any(has(user, perm) for perm in perms):
            raise Forbidden()
        return user

    return dependency


def node_or_404(request: Request, node_id: int, panel: Panel = Depends(get_panel)) -> dict[str, Any]:
    if not CONTAINER.match(str(request.path_params.get("cid", "x"))):  # trafia do adresu API węzła i do skryptów strony
        raise HTTPException(404, t("msg.bad_container"))
    node = panel.node(node_id)
    if not node:
        raise HTTPException(404, t("msg.no_node"))
    return node


# --- WebSockety (terminale): nie przechodzą przez middleware sesji, więc te same warunki sprawdzamy tutaj ---


async def ws_session(websocket: WebSocket, panel: Panel) -> dict[str, Any] | None:
    """Sesja z ciasteczka albo None, także gdy konto ma hasło tymczasowe albo nie włączyło 2FA wymaganego przez administratora."""
    session = await run_in_threadpool(panel.sessions.load, websocket.cookies.get(SESSION_COOKIE))
    if session and session.get("must_change_password"):
        return None
    if session and not has_2fa(session) and await run_in_threadpool(panel.db.setting, "require_2fa"):
        return None
    return session


def same_origin(websocket: WebSocket) -> bool:
    """Obrona przed cross-site WebSocket hijacking."""
    origin = websocket.headers.get("origin")
    return not origin or urlparse(origin).netloc == websocket.headers.get("host")


async def ws_still_allowed(websocket: WebSocket, panel: Panel, allowed: Callable[[dict[str, Any]], bool]) -> None:
    """Kończy się, gdy sesja otwartego terminala przestała działać: wylogowanie, usunięte konto, odebrane uprawnienie."""
    while True:
        await asyncio.sleep(WS_CHECK_SECONDS)
        session = await ws_session(websocket, panel)
        if not session or not await run_in_threadpool(allowed, session):
            return
