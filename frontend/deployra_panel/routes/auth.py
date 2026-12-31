"""Logowanie, wylogowanie i pierwsza konfiguracja."""

from __future__ import annotations

import asyncio
import hashlib
import re
import time
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response
from loguru import logger

from deployra_common.passwords import dummy_hash, hash_password, needs_rehash, verify_password

from .. import themes
from ..context import Panel, get_panel
from ..db import now
from ..deps import current_user
from ..i18n import LANG_COOKIE, catalog, lang, t
from ..permissions import Permission
from ..security import SESSION_COOKIE, client_ip
from ..services import account_mail, account_security, audit, forward_auth, mailer, passkeys, sso, suffixes
from ..web import redirect, render, safe_next, toast

router = APIRouter()
EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _client_ip(request: Request) -> str:
    panel: Panel = request.app.state.panel
    return client_ip(request, panel.trusted_proxies())


def start_session(request: Request, response: Response, panel: Panel, user_id: int) -> str:
    old = request.cookies.get(SESSION_COOKIE)
    if old:  # logowanie zawsze dostaje nową sesję; poprzednia z tej przeglądarki przestaje działać
        panel.sessions.destroy(old)
    sid, _ = panel.sessions.create(user_id, _client_ip(request), request.headers.get("user-agent"))
    account = panel.db.get("users", user_id) or {}
    # ślad w logach kontenera (przeszukiwalny z MCP): kto, skąd i która sesja — skrót, nie sam identyfikator
    logger.info(f"sesja: nowa {hashlib.sha256(sid.encode()).hexdigest()[:10]} konto={user_id} ({account.get('email')}) ip={_client_ip(request)}"
                f"{' (zastąpiła ' + hashlib.sha256(old.encode()).hexdigest()[:10] + ')' if old else ''}")
    secure = panel.config.secure_cookies or request.url.scheme == "https"
    response.set_cookie(
        SESSION_COOKIE, sid, max_age=panel.config.session_hours * 3600, httponly=True, samesite="lax", secure=secure, path="/"
    )
    return sid


@router.get("/login")
def login_page(request: Request, next: str = "/", panel: Panel = Depends(get_panel)):
    next = safe_next(next)
    if request.state.user:
        return redirect(request, next if next.startswith(forward_auth.START_PATH) else "/")
    return render(request, "auth/login.html", title=t("auth.title_login"), next=next, providers=sso.providers(panel, only_panel=True),
                  passkey=passkeys.any_for(panel, request.headers.get("host")), forgot=mailer.reset_on(panel))  # fmt: skip


@router.post("/login")
async def login(
    request: Request,
    email: str = Form(...),
    password: str = Form(...),
    next: str = Form("/"),
    panel: Panel = Depends(get_panel),
):
    ip, account = _client_ip(request), email.strip().lower()[:190]
    if await run_in_threadpool(panel.limiter.blocked, ip):
        return toast(t("msg.too_many_attempts"), "err", status=429)
    wait = await run_in_threadpool(panel.limiter.delay, account)
    if wait:  # zgadywanie hasła jednego konta zwalnia, ale go nie blokuje (obcy nie zablokuje właściciela)
        await asyncio.sleep(wait)
    ticket = await run_in_threadpool(panel.limiter.attempt, ip, account)  # próba liczy się przed sprawdzeniem hasła
    if ticket is None:
        return toast(t("msg.too_many_attempts"), "err", status=429)
    user = await run_in_threadpool(panel.db.fetchone, "SELECT * FROM users WHERE email = ?", [account])
    # nieistniejące konto też liczy hash — czas odpowiedzi nie zdradza, które adresy mają konto
    ok = await run_in_threadpool(verify_password, password, user["password_hash"] if user else dummy_hash())
    if not ok or not user:
        audit.record(panel, "login", email=account, ip=ip, ok=False, user=user if user else None)
        logger.info(f"logowanie nieudane: {account} ip={ip}")
        await _failed_spike(panel)
        return toast(t("msg.bad_login"), "err", status=401)
    if account_security.has_2fa(user):  # dopiero połowa logowania: znajomość hasła nie zeruje licznika błędnych kodów
        await run_in_threadpool(panel.limiter.release, ticket)
    else:
        await run_in_threadpool(panel.limiter.success, ticket, account)
    if needs_rehash(user["password_hash"]):  # starszy, słabszy hash — przeliczamy przy okazji
        panel.db.update("users", user["id"], password_hash=await run_in_threadpool(hash_password, password))
    if user.get("activation"):
        return await _not_active(panel, user)
    if account_security.has_2fa(user):
        return await second_step(request, panel, user, next)
    response = redirect(request, _after_login(user, next), _who(user))
    start_session(request, response, panel, user["id"])
    await _logged_in(panel, user, ip, request)
    return response


async def _not_active(panel: Panel, user: dict) -> Response:
    """Dobre hasło, ale konto czeka na kliknięcie linku z maila. Link mógł wygasnąć albo zginąć, więc wysyłamy nowy."""
    try:
        if not account_mail.too_soon(panel, user["id"], "activate", account_mail.LINK_GAP):
            await account_mail.send_activation(panel, user)
    except mailer.MailError as exc:
        return toast(t("mail.not_active_failed", error=exc), "err", status=403)
    return toast(t("mail.not_active"), "warn", status=403)


async def second_step(request: Request, panel: Panel, user: dict, next: str, samesite: str = "strict") -> Response:
    """Drugi krok: kod z aplikacji albo z e-maila. Sesja powstaje dopiero po nim. Po powrocie od zewnętrznego dostawcy
    ciasteczko musi być Lax, bo Strict przeglądarka pominęłaby po przejściu z innej strony."""
    problem = None
    if account_security.by_email(user):
        try:
            await account_mail.send_code(panel, user)
        except mailer.MailError as exc:  # zostaje kod zapasowy
            problem = t("mail.code_failed", error=exc)
    response = redirect(request, "/login/2fa?" + urlencode({"next": safe_next(next)}), problem, "err")
    pending = forward_auth._pack(panel, "login-2fa", {"u": user["id"], "e": time.time() + PENDING_TTL})
    response.set_cookie(PENDING_COOKIE, pending, max_age=PENDING_TTL, httponly=True, samesite=samesite,
                        secure=panel.config.secure_cookies or request.url.scheme == "https", path="/login")  # fmt: skip
    return response


def _after_login(user: dict, next: str) -> str:
    """Adres po zalogowaniu. Hasło tymczasowe trzeba najpierw zmienić, a potem wraca się tam, dokąd się szło."""
    target = safe_next(next)
    return "/login/password?" + urlencode({"next": target}) if user.get("must_change_password") else target


def _who(user: dict) -> str:
    """„Zalogowano jako …” — od razu widać, gdy przeglądarka podstawiła cudze zapisane dane logowania."""
    name = " ".join(x for x in (user.get("name"), user.get("surname")) if x) or user["email"]
    return t("auth.logged_in_as", name=name, email=user["email"])


_BACKGROUND: set[asyncio.Task] = set()


def _in_background(coro: Any) -> None:
    """Alert wysyłany w tle: wolny SMTP albo webhook nie może trzymać logowania przez kilka sekund."""
    task = asyncio.create_task(coro)
    _BACKGROUND.add(task)
    task.add_done_callback(_BACKGROUND.discard)


async def _logged_in(panel: Panel, user: dict, ip: str, request: Request) -> None:
    """Wpis w dzienniku + alert, gdy konto loguje się z adresu, z którego jeszcze nigdy się nie logowało."""
    agent = (request.headers.get("user-agent") or "")[:200]

    def note() -> bool:
        new_ip = audit.had_logins(panel, user["id"]) and not audit.known_ip(panel, user["id"], ip)
        audit.record(panel, "login", user=user, ip=ip, agent=agent)
        return new_ip

    if await run_in_threadpool(note):
        account_mail.notice(panel, user, "new_ip", ip=ip, agent=agent or "?")
        from ..services import alerts
        from ..services.notify import Message

        message = Message(t("alerts.title.login_new_ip", name=user["email"]), t("account.new_ip_text", ip=ip, agent=agent or "?"), "warn")
        _in_background(alerts.event(panel, "login_new_ip", message))


async def _failed_spike(panel: Panel) -> None:
    count = await run_in_threadpool(audit.recent_failures, panel, 10)
    if count in (20, 100, 500):  # raz przy przekroczeniu progu, nie przy każdej próbie
        from ..services import alerts
        from ..services.notify import Message

        _in_background(alerts.event(panel, "login_failed_spike", Message(t("alerts.title.login_failed_spike", name="panel"),
                                                                         t("account.failed_spike_text", count=count), "err")))  # fmt: skip


@router.get("/session/token")
def session_token(request: Request):
    """Aktualny token CSRF tej przeglądarki — karta otwarta przed ponownym logowaniem (w innej karcie) odświeża nim swój,
    zamiast zasypywać błędami CSRF. Tylko dla tej samej strony (GET, odpowiedź nieczytelna dla obcych witryn)."""
    from fastapi.responses import JSONResponse

    user = request.state.user
    if not user:
        return JSONResponse({"user": None}, status_code=401, headers={"Cache-Control": "no-store"})
    return JSONResponse({"csrf": request.state.csrf, "user": user["id"], "name": user.get("name") or user["email"]},
                        headers={"Cache-Control": "no-store"})


PENDING_COOKIE, PENDING_TTL = "dpl_login2fa", 600


def _pending_user(request: Request, panel: Panel) -> dict | None:
    data = forward_auth._unpack(panel, "login-2fa", request.cookies.get(PENDING_COOKIE))
    return panel.db.get("users", int(data["u"])) if data and isinstance(data.get("u"), int) else None


@router.get("/login/2fa")
def login_2fa_page(request: Request, next: str = "/", panel: Panel = Depends(get_panel)):
    user = _pending_user(request, panel)
    if not user:
        return redirect(request, "/login")
    sent_to = account_mail.masked(user["email"]) if account_security.by_email(user) else None
    return render(request, "auth/login_2fa.html", title=t("auth.title_login"), next=safe_next(next), sent_to=sent_to)


@router.post("/login/2fa/resend")
async def resend_code(request: Request, panel: Panel = Depends(get_panel)):
    user = _pending_user(request, panel)
    if not user or not account_security.by_email(user):
        return toast(t("account.2fa_expired"), "err", status=401)
    return await send_code_toast(panel, user)


async def send_code_toast(panel: Panel, user: dict) -> Response:
    try:
        sent = await account_mail.send_code(panel, user)
    except mailer.MailError as exc:
        return toast(t("mail.code_failed", error=exc), "err", status=502)
    return toast(t("mail.code_sent", email=account_mail.masked(user["email"])) if sent else t("mail.code_wait", seconds=account_mail.CODE_GAP),
                 "ok" if sent else "warn")  # fmt: skip


@router.post("/login/2fa")
async def login_2fa(request: Request, code: str = Form(""), next: str = Form("/"), panel: Panel = Depends(get_panel)):
    ip = _client_ip(request)
    user = _pending_user(request, panel)
    if not user:
        return toast(t("account.2fa_expired"), "err", status=401)
    try:
        ok = await run_in_threadpool(account_security.try_code, panel, user, ip, code)
    except account_security.TooManyCodes:
        return toast(t("msg.too_many_attempts"), "err", status=429)
    if not ok:
        audit.record(panel, "login_2fa", user=user, ip=ip, ok=False)
        await _failed_spike(panel)
        return toast(t("account.bad_code"), "err", status=401)
    response = redirect(request, _after_login(user, next), _who(user))
    sid = start_session(request, response, panel, user["id"])
    panel.sessions.mark_reauth(sid)  # świeżo po 2FA — WebSSH bez ponownego pytania przez chwilę
    response.delete_cookie(PENDING_COOKIE, path="/login")
    await _logged_in(panel, user, ip, request)
    return response


@router.get("/login/password")
def temp_password_page(request: Request, next: str = "/", user: dict = Depends(current_user)):
    if not user.get("must_change_password"):
        return redirect(request, safe_next(next))
    return render(request, "auth/temp_password.html", title=t("account.set_password"), next=safe_next(next))


@router.post("/login/password")
async def replace_temp_password(request: Request, password: str = Form(""), password_repeat: str = Form(""), next: str = Form("/"),
                                panel: Panel = Depends(get_panel), user: dict = Depends(current_user)):  # fmt: skip
    """Własne hasło zamiast tymczasowego. Bez pytania o obecne, więc działa tylko, dopóki konto ma hasło tymczasowe."""
    if not user.get("must_change_password"):
        return toast(t("msg.forbidden"), "err", status=403)
    if len(password) < 8:
        return toast(t("msg.password_short"), "err", status=400)
    if password != password_repeat:
        return toast(t("msg.passwords_differ"), "err", status=400)
    if await run_in_threadpool(verify_password, password, user["password_hash"]):
        return toast(t("account.same_password"), "err", status=400)
    panel.db.update("users", user["id"], password_hash=await run_in_threadpool(hash_password, password), must_change_password=0)
    panel.sessions.destroy_others(user["id"], user.get("sid"))
    return redirect(request, safe_next(next), t("account.password_set"))


# logowanie Deployra na hostach aplikacji: routes/forward.py


@router.post("/logout")
def logout(request: Request, panel: Panel = Depends(get_panel)):
    sid = request.cookies.get(SESSION_COOKIE)
    if sid:
        panel.sessions.destroy(sid)
    response = redirect(request, "/login", t("msg.logged_out"))
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response


@router.post("/language")
def set_language(request: Request, lang: str = Form(...), panel: Panel = Depends(get_panel)):
    """Język interfejsu: zapisany przy koncie (gdy zalogowany) i w ciasteczku (dla ekranu logowania)."""
    code = catalog.supported(lang)
    if not code:
        return toast("?", "err", status=400)
    user = request.state.user
    if user:
        panel.db.update("users", user["id"], lang=code)
    response = Response(status_code=204, headers={"HX-Refresh": "true"})
    response.set_cookie(LANG_COOKIE, code, max_age=365 * 86400, samesite="lax", path="/")
    return response


@router.post("/theme")
def set_theme(request: Request, theme: str = Form(...), panel: Panel = Depends(get_panel)):
    """Motyw: przy koncie (gdy zalogowany) i w ciasteczku (dla ekranu logowania). Kolory przełącza od razu przeglądarka."""
    if theme not in themes.THEMES:
        return toast("?", "err", status=400)
    if request.state.user:
        panel.db.update("users", request.state.user["id"], theme=theme)
    response = Response(status_code=204)
    response.set_cookie(themes.COOKIE, theme, max_age=365 * 86400, samesite="lax", path="/")
    return response


@router.get("/setup")
def setup_page(request: Request, panel: Panel = Depends(get_panel)):
    if panel.has_users():
        return redirect(request, "/")
    panel.setup_code()
    host = (request.headers.get("host") or "").split(":")[0]
    base = suffixes.zone(host) if "." in host and not host.replace(".", "").isdigit() else "example.com"
    return render(request, "auth/setup.html", title=t("auth.title_setup"), host=host, base=base, db=panel.db.dialect)


async def _setup_refused(request: Request, panel: Panel, code: str) -> Response | None:
    import hmac

    ticket = await run_in_threadpool(panel.limiter.attempt, _client_ip(request))
    if ticket is None:
        return toast(t("msg.too_many_attempts"), "err", status=429)
    if not hmac.compare_digest(code.strip().upper().encode(), (panel.setup_code() or "").encode()):
        return toast(t("setup.bad_code"), "err", status=403)
    await run_in_threadpool(panel.limiter.release, ticket)
    return None


@router.post("/setup/restore")
async def setup_restore(request: Request, file: UploadFile, password: str = Form(""), setup_code: str = Form(""), panel: Panel = Depends(get_panel)):
    """Nowy serwer: zamiast zakładać konto, panel wstaje z pełnej kopii."""
    from ..services import panel_backup

    if panel.has_users():
        return redirect(request, "/")
    if refused := await _setup_refused(request, panel, setup_code):
        return refused
    done = await run_in_threadpool(panel_backup.restore, panel, await file.read(), password)
    await panel_backup.after(panel, request.app)
    return redirect(request, "/login", t("fullbackup.restored", count=done["rows"]))


@router.post("/setup")
async def setup(
    request: Request,
    name: str = Form(""),
    surname: str = Form(""),
    email: str = Form(...),
    password: str = Form(...),
    password_repeat: str = Form(...),
    panel_domain: str = Form(""),
    base_domain: str = Form(""),
    acme_email: str = Form(""),
    cloudflare_token: str = Form(""),
    setup_code: str = Form(""),
    panel: Panel = Depends(get_panel),
):
    if panel.has_users():
        return redirect(request, "/")
    if refused := await _setup_refused(request, panel, setup_code):
        return refused
    email = email.strip().lower()
    if not EMAIL.match(email):
        return toast(t("msg.bad_email"), "err", status=400)
    if len(password) < 8:
        return toast(t("msg.password_short"), "err", status=400)
    if password != password_repeat:
        return toast(t("msg.passwords_differ"), "err", status=400)
    base = base_domain.strip().lower().removeprefix("*.").strip(".")
    password_hash = await run_in_threadpool(hash_password, password)
    with panel.db.transaction():
        user_id = panel.db.insert(
            "users", email=email, password_hash=password_hash, name=name.strip()[:60], surname=surname.strip()[:60],
            permissions=Permission.FULL_ACCESS.value, undeletable=1, created_at=now(), lang=lang(),
        )  # fmt: skip
        panel.db.set_setting("panel_domain", panel_domain.strip().lower())
        panel.db.set_setting("base_domain", base)
        panel.db.set_setting("acme_email", (acme_email.strip() or email).lower())
        panel.db.set_setting("cloudflare_token", panel.sealer.seal(cloudflare_token.strip()))
        panel.db.set_setting("gravatar_default", "identicon")
    panel.drop_setup_code()
    panel.notify(t("msg.welcome"), "ok")
    response = redirect(request, "/", t("msg.account_created"))
    start_session(request, response, panel, user_id)
    return response
