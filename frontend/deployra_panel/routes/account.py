"""Moje konto: zmiana hasła, 2FA (TOTP + kody zapasowe), aktywne sesje. Także dla kont „tylko przypisane serwery”."""

from __future__ import annotations

import time

from fastapi import APIRouter, Depends, Form, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from deployra_common import totp
from deployra_common.passwords import hash_password, verify_password

from ..context import Panel, get_panel
from ..deps import current_user
from ..i18n import t
from ..services import access, account_security, notify, webpush, wireguard
from ..web import redirect, render, toast

router = APIRouter()
_PENDING: dict[str, tuple[str, float]] = {}  # sesja → (nowy sekret 2FA czekający na potwierdzenie kodem, wygaśnięcie)


def _ip(request: Request) -> str:
    from .auth import _client_ip

    return _client_ip(request)


@router.get("/account")
def account_page(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(current_user)):
    return render(request, "account.html", title=t("account.title"), sessions=panel.sessions.of_user(user["id"]),
                  current=account_security_handle(user), has_2fa=account_security.has_2fa(user),
                  backup_left=sum(1 for c in user.get("backup_codes") or [] if c), push=_push(panel, user), forced=bool(panel.db.setting("require_2fa")))  # fmt: skip


def _push(panel: Panel, user: dict) -> dict | None:
    """Powiadomienia mówią o całym panelu, więc konta „tylko przypisane serwery” ich nie dostają."""
    return None if access.is_scoped(user) else {"key": webpush.public_key(panel), "devices": webpush.devices(panel, user["id"])}


@router.post("/account/push/subscribe")
async def push_subscribe(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(current_user)):
    if access.is_scoped(user) or not user.get("sid"):
        return toast(t("msg.forbidden"), "err", status=403)
    try:
        data = await request.json()
    except ValueError:
        data = None
    sub_id = await run_in_threadpool(webpush.subscribe, panel, user, data, request.headers.get("user-agent", ""))
    errors = await webpush.send(panel, notify.Message(t("push.hello_title"), t("push.hello_text"), "ok"), sub_id)
    if errors:
        return JSONResponse({"error": t("push.test_failed", error=errors[0])}, status_code=502)
    return {"id": sub_id}


@router.post("/account/push/off")
async def push_off(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(current_user)):
    form = await request.form()
    webpush.unsubscribe_endpoint(panel, user["id"], str(form.get("endpoint") or ""))
    return {"ok": True}


@router.post("/account/push/{sub_id}/test")
async def push_test(sub_id: int, panel: Panel = Depends(get_panel), user: dict = Depends(current_user)):
    if sub_id not in {device["id"] for device in webpush.devices(panel, user["id"])}:
        return toast(t("push.gone"), "err", status=404)
    errors = await webpush.send(panel, notify.Message(t("notify.test_title"), t("push.hello_text")), sub_id)
    return toast(t("push.test_failed", error=errors[0]), "err", status=502) if errors else toast(t("push.test_sent"))


@router.post("/account/push/{sub_id}/delete")
def push_delete(request: Request, sub_id: int, panel: Panel = Depends(get_panel), user: dict = Depends(current_user)):
    webpush.unsubscribe(panel, user["id"], sub_id)
    return redirect(request, "/account", t("push.removed"))


def account_security_handle(user: dict) -> str:
    from ..security import handle

    return handle(user.get("sid") or "")


async def _check_password(panel: Panel, request: Request, user: dict, password: str) -> bool:
    ticket = await run_in_threadpool(panel.limiter.attempt, _ip(request), user["email"])
    ok = ticket is not None and await run_in_threadpool(verify_password, password, user.get("password_hash"))
    if ok:
        await run_in_threadpool(panel.limiter.release, ticket)
    return ok


@router.post("/account/password")
async def change_password(request: Request, current: str = Form(""), password: str = Form(""), password_repeat: str = Form(""),
                          panel: Panel = Depends(get_panel), user: dict = Depends(current_user)):  # fmt: skip
    if user.get("token_id"):
        return toast(t("msg.forbidden"), "err", status=403)
    if not await _check_password(panel, request, user, current):
        return toast(t("msg.bad_current_password"), "err", status=403)
    if len(password) < 8:
        return toast(t("msg.password_short"), "err", status=400)
    if password != password_repeat:
        return toast(t("msg.passwords_differ"), "err", status=400)
    panel.db.update("users", user["id"], password_hash=await run_in_threadpool(hash_password, password))
    panel.sessions.destroy_others(user["id"], user.get("sid"))
    return redirect(request, "/account", t("account.password_changed"))


@router.post("/account/2fa/start")
def start_2fa(request: Request, user: dict = Depends(current_user)):
    if account_security.has_2fa(user):
        return toast(t("account.2fa_already"), "warn", status=409)
    secret = totp.new_secret()
    _PENDING[user["sid"]] = (secret, time.time() + 600)
    uri = totp.uri(secret, user["email"])
    response = render(request, "account/_2fa_setup.html", secret=secret, uri=uri, qr=wireguard.qr_svg(uri))
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/account/2fa/enable")
def enable_2fa(request: Request, code: str = Form(""), panel: Panel = Depends(get_panel), user: dict = Depends(current_user)):
    pending = _PENDING.get(user["sid"])
    if not pending or pending[1] < time.time():
        return toast(t("account.2fa_expired"), "err", status=400)
    step = totp.verify(pending[0], code)
    if step is None:
        return toast(t("account.bad_code"), "err", status=400)
    _PENDING.pop(user["sid"], None)
    panel.db.update("users", user["id"], totp_secret=panel.sealer.seal(pending[0]), totp_step=step)
    codes = account_security.new_backup_codes(panel, user["id"])
    panel.sessions.destroy_others(user["id"], user.get("sid"))
    panel.sessions.mark_reauth(user["sid"])
    response = render(request, "account/_backup_codes.html", codes=codes, fresh=True)
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/account/2fa/backup")
async def regenerate_backup(request: Request, code: str = Form(""), panel: Panel = Depends(get_panel), user: dict = Depends(current_user)):
    try:
        ok = account_security.has_2fa(user) and await run_in_threadpool(account_security.try_code, panel, user, _ip(request), code)
    except account_security.TooManyCodes:
        return toast(t("msg.too_many_attempts"), "err", status=429)
    if not ok:
        return toast(t("account.bad_code"), "err", status=403)
    codes = await run_in_threadpool(account_security.new_backup_codes, panel, user["id"])
    response = render(request, "account/_backup_codes.html", codes=codes, fresh=False)
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/account/2fa/disable")
async def disable_2fa(request: Request, password: str = Form(""), code: str = Form(""), panel: Panel = Depends(get_panel),
                      user: dict = Depends(current_user)):  # fmt: skip
    if panel.db.setting("require_2fa"):
        return toast(t("account.2fa_required_by_admin"), "err", status=403)
    try:
        ok = await run_in_threadpool(account_security.confirm, panel, user, _ip(request), password, code)
    except account_security.TooManyCodes:
        return toast(t("msg.too_many_attempts"), "err", status=429)
    if not ok:
        return toast(t("account.bad_password_or_code"), "err", status=403)
    panel.db.update("users", user["id"], totp_secret=None, totp_step=None, backup_codes=None)
    return redirect(request, "/account", t("account.2fa_disabled"))


@router.post("/account/sessions/{value}/revoke")
def revoke_session(request: Request, value: str, panel: Panel = Depends(get_panel), user: dict = Depends(current_user)):
    if not panel.sessions.destroy_by_handle(user["id"], value):
        return toast(t("account.no_session"), "err", status=404)
    return redirect(request, "/account", t("account.session_revoked"))


@router.post("/account/sessions/revoke-others")
def revoke_others(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(current_user)):
    panel.sessions.destroy_others(user["id"], user.get("sid"))
    return redirect(request, "/account", t("account.others_revoked"))
