"""Logowanie bez hasła (klucze dostępu, konta Google, GitHub, Discord, OpenID Connect) i linki z maili: aktywacja, nowy adres, reset hasła."""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, RedirectResponse, Response
from loguru import logger

from ..context import Panel, get_panel
from ..deps import Forbidden, current_user, require
from ..i18n import t
from ..permissions import Permission
from ..services import account_mail, account_security, audit, forward_auth, mailer, passkeys, sso
from ..web import redirect, render, safe_next, toast

from deployra_common.passwords import hash_password
from .auth import EMAIL, _after_login, _client_ip, _failed_spike, _logged_in, _who, second_step, start_session

router = APIRouter()
KEY_COOKIE = "dpl_passkey"
FRESH = 600  # tyle po potwierdzeniu tożsamości nie pytamy ponownie o hasło


def person(user: dict = Depends(current_user)) -> dict:
    """Zalogowana osoba, nie token API: sposobów logowania nie zmienia się z programu."""
    if not user.get("sid"):
        raise Forbidden
    return user


def _secure(request: Request, panel: Panel) -> bool:
    return panel.config.secure_cookies or request.url.scheme == "https"


async def _json(request: Request) -> dict[str, Any]:
    body = await request.body()
    try:
        data = json.loads(body) if len(body) <= passkeys.MAX_BODY else None
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise HTTPException(400, t("passkey.failed"))
    return data


async def _confirm(panel: Panel, request: Request, user: dict, password: str, code: str) -> Response | None:
    """Nowy sposób logowania to dostęp na stałe, więc sama otwarta sesja nie wystarczy. None = tożsamość potwierdzona."""
    if panel.sessions.reauth_fresh(user, FRESH):
        return None
    try:
        ok = await run_in_threadpool(account_security.confirm, panel, user, _client_ip(request), password, code)
    except account_security.TooManyCodes:
        return toast(t("msg.too_many_attempts"), "err", status=429)
    if not ok:
        return toast(t("account.bad_password_or_code") if account_security.has_2fa(user) else t("msg.bad_current_password"), "err", status=403)
    panel.sessions.mark_reauth(user["sid"])
    return None


# --- klucze dostępu ---------------------------------------------------------------------------


def _with_challenge(request: Request, panel: Panel, options: dict[str, Any], cookie: str) -> Response:
    response = JSONResponse(options, headers={"Cache-Control": "no-store"})
    response.set_cookie(KEY_COOKIE, cookie, max_age=passkeys.TTL, httponly=True, samesite="strict", secure=_secure(request, panel), path="/")
    return response


@router.post("/login/passkey/options")
def passkey_options(request: Request, panel: Panel = Depends(get_panel)):
    return _with_challenge(request, panel, *passkeys.start_login(panel, request.headers.get("host")))


@router.post("/login/passkey")
async def passkey_login(request: Request, panel: Panel = Depends(get_panel)):
    ip, data = _client_ip(request), await _json(request)
    ticket = await run_in_threadpool(panel.limiter.attempt, ip)
    if ticket is None:
        return toast(t("msg.too_many_attempts"), "err", status=429)
    try:
        user = await run_in_threadpool(passkeys.finish_login, panel, request.headers.get("host"), request.cookies.get(KEY_COOKIE), data.get("credential"))
    except ValueError as exc:
        audit.record(panel, "login_passkey", ip=ip, ok=False)
        await _failed_spike(panel)
        return toast(str(exc), "err", status=401)
    await run_in_threadpool(panel.limiter.release, ticket)
    response = redirect(request, _after_login(user, str(data.get("next") or "/")), _who(user))
    panel.sessions.mark_reauth(start_session(request, response, panel, user["id"]))  # urządzenie właśnie sprawdziło właściciela
    response.delete_cookie(KEY_COOKIE, path="/")
    await _logged_in(panel, user, ip, request)
    return response


@router.post("/account/passkeys/options")
async def passkey_add_options(request: Request, password: str = Form(""), code: str = Form(""), panel: Panel = Depends(get_panel),
                              user: dict = Depends(person)):  # fmt: skip
    if refused := await _confirm(panel, request, user, password, code):
        return refused
    options, cookie = await run_in_threadpool(passkeys.start_add, panel, user, request.headers.get("host") or "")
    return _with_challenge(request, panel, options, cookie)


@router.post("/account/passkeys")
async def passkey_add(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(person)):
    data = await _json(request)
    if not panel.sessions.reauth_fresh(user, FRESH + passkeys.TTL):
        return toast(t("passkey.expired"), "err", status=403)
    await run_in_threadpool(passkeys.finish_add, panel, user, request.headers.get("host") or "", request.cookies.get(KEY_COOKIE), data.get("credential"),
                            str(data.get("name") or ""))  # fmt: skip
    account_mail.notice(panel, user, "passkey")
    response = redirect(request, "/account#passkeys", t("passkey.added"))
    response.delete_cookie(KEY_COOKIE, path="/")
    return response


@router.post("/account/passkeys/{key_id}/delete")
def passkey_delete(request: Request, key_id: int, panel: Panel = Depends(get_panel), user: dict = Depends(person)):
    if not passkeys.delete(panel, user["id"], key_id):
        return toast(t("passkey.unknown"), "err", status=404)
    return redirect(request, "/account#passkeys", t("passkey.removed"))


# --- zewnętrzne konta -------------------------------------------------------------------------


def _sso_error(request: Request, message: str, status: int = 401, back: str = "/login") -> Response:
    return render(request, "auth/sso_error.html", status_code=status, title=t("auth.title_login"), message=message, back=back)


async def _go(request: Request, panel: Panel, provider: dict, mode: str, target: str, user_id: int = 0) -> Response:
    url, cookie = await sso.begin(panel, provider, sso.base_url(panel, request), mode, target, user_id)
    response = redirect(request, url)
    # Lax: dostawca odsyła zwykłym przejściem z innej strony, a wtedy ciasteczka Strict przeglądarka nie wyśle
    response.set_cookie(sso.STATE_COOKIE, cookie, max_age=sso.STATE_TTL, httponly=True, samesite="lax", secure=_secure(request, panel), path="/login/sso")
    return response


@router.get("/login/sso/callback")
async def sso_callback(request: Request, code: str = "", state: str = "", error: str = "", panel: Panel = Depends(get_panel)):
    """Powrót od dostawcy. Cel (logowanie, połączenie konta, strona za proxy) jest w podpisanym ciasteczku, nie w adresie."""
    back = "/login"
    try:
        data = sso.read_state(panel, request.cookies.get(sso.STATE_COOKIE), state)
        back = "/account" if data["m"] == "link" else "/login"
        provider = sso.provider(panel, data["p"])
        if not provider:
            raise sso.SsoError(t("sso.gone"))
        if error or not code:
            raise sso.SsoError(t("sso.refused", name=provider["name"], error=error[:80] or "code"))
        identity = await sso.finish(panel, provider, sso.base_url(panel, request), code, data["v"])
        if data["m"] == "site":
            response = await run_in_threadpool(_enter_site, panel, provider, identity, data["t"])
        elif data["m"] == "link":
            response = await run_in_threadpool(_link, request, panel, provider, identity, data["u"])
        else:
            response = await _login(request, panel, provider, identity, data["t"])
    except sso.SsoError as exc:
        response = _sso_error(request, str(exc), back=back)
    response.delete_cookie(sso.STATE_COOKIE, path="/login/sso")
    response.headers["Cache-Control"] = "no-store"
    return response


async def _login(request: Request, panel: Panel, provider: dict, identity: sso.Identity, next: str) -> Response:
    ip = _client_ip(request)
    try:
        user = await run_in_threadpool(sso.user_for, panel, provider, identity)
    except sso.SsoError:
        audit.record(panel, "login_sso", email=(identity.emails or [""])[0], ip=ip, target=provider["name"], ok=False)
        raise
    if user.get("activation"):
        raise sso.SsoError(t("mail.not_active_link"))
    if account_security.has_2fa(user):  # zewnętrzne konto zastępuje hasło, a nie drugi składnik
        return await second_step(request, panel, user, next, samesite="lax")
    response = redirect(request, _after_login(user, next), _who(user))
    start_session(request, response, panel, user["id"])
    await _logged_in(panel, user, ip, request)
    return response


def _link(request: Request, panel: Panel, provider: dict, identity: sso.Identity, user_id: int) -> Response:
    user = request.state.user
    if not user or user["id"] != user_id:  # w międzyczasie ktoś się wylogował albo zmienił konto
        raise sso.SsoError(t("sso.expired"))
    sso.link(panel, provider, identity, user_id)
    audit.record(panel, "sso_link", user=user, ip=_client_ip(request), target=provider["name"])
    account_mail.notice(panel, user, "sso", name=provider["name"])
    return redirect(request, "/account#sso", t("sso.linked", name=provider["name"]))


def _enter_site(panel: Panel, provider: dict, identity: sso.Identity, rd: str) -> Response:
    target = forward_auth.parse_rd(rd)
    acl = forward_auth.site_acl(panel, target[0]) if target else None
    if not target or not acl:
        raise sso.SsoError(t("fwd.no_login_here"))
    email = sso.allowed_email((acl.get("sso") or {}).get("allow") or [], identity.emails)
    if not email or not sso.still_allowed(panel, acl, provider["id"], email):
        audit.record(panel, "access_login", email=(identity.emails or [""])[0], target=target[0], ok=False, reason="sso")
        raise sso.SsoError(t("sso.not_invited", host=target[0], email=(identity.emails or [identity.name or "?"])[0]))
    logger.info(f"logowanie na {target[0]}: {provider['name']} {email}")
    return RedirectResponse(forward_auth.sso_start(panel, provider["id"], email, *target), status_code=302)


@router.get("/login/sso/{provider_id}")
async def sso_start(request: Request, provider_id: int, next: str = "/", rd: str = "", panel: Panel = Depends(get_panel)):
    """`rd`: adres strony za logowaniem Deployra; bez niego to logowanie do panelu."""
    provider = sso.provider(panel, provider_id)
    if not provider or not (rd or provider["allow_panel"]):
        return _sso_error(request, t("sso.gone"), 404)
    domain = str(panel.db.setting("panel_domain") or "").strip().lower()
    host = forward_auth.hostname(request.headers.get("host"))
    if domain and host != domain and "." in host and not host.replace(".", "").isdigit():
        # dostawca odeśle na domenę panelu, więc ciasteczko logowania też musi tam powstać
        return RedirectResponse(f"https://{domain}{request.url.path}?{request.url.query}", status_code=302)
    try:
        return await _go(request, panel, provider, "site" if rd else "login", rd or safe_next(next))
    except sso.SsoError as exc:
        return _sso_error(request, str(exc), 502)


@router.post("/account/sso/{provider_id}/link")
async def sso_link(request: Request, provider_id: int, password: str = Form(""), code: str = Form(""), panel: Panel = Depends(get_panel),
                   user: dict = Depends(person)):  # fmt: skip
    provider = sso.provider(panel, provider_id)
    if not provider or not provider["allow_panel"]:
        return toast(t("sso.gone"), "err", status=404)
    if refused := await _confirm(panel, request, user, password, code):
        return refused
    return await _go(request, panel, provider, "link", "", user["id"])


@router.post("/account/sso/{provider_id}/unlink")
def sso_unlink(request: Request, provider_id: int, panel: Panel = Depends(get_panel), user: dict = Depends(person)):
    sso.unlink(panel, provider_id, user["id"])
    return redirect(request, "/account#sso", t("sso.unlinked"))


# --- linki z maili ----------------------------------------------------------------------------
# GET tylko pokazuje stronę z przyciskiem: skanery poczty same otwierają adresy z wiadomości i zużyłyby jednorazowy link.


def _mail_page(request: Request, kind: str, token: str, found: tuple[dict, dict] | None) -> Response:
    row, user = found or ({}, {})
    response = render(request, "auth/mail_action.html", status_code=200 if found else 410, title=t(f"mail.{kind}_title"), kind=kind, token=token, found=bool(found),
                      email=row.get("email"), new_password=kind == "reset" or (kind == "activate" and bool(user.get("must_change_password"))))  # fmt: skip
    response.headers["Referrer-Policy"] = "no-referrer"  # link z adresu strony nie może wyciec
    return response


def _new_password(password: str, repeat: str) -> str:
    if len(password) < 8:
        raise ValueError(t("msg.password_short"))
    if password != repeat:
        raise ValueError(t("msg.passwords_differ"))
    return hash_password(password)


@router.get("/login/activate")
def activate_page(request: Request, token: str = "", panel: Panel = Depends(get_panel)):
    return _mail_page(request, "activate", token, account_mail.look(panel, "activate", token))


@router.post("/login/activate")
def activate(request: Request, token: str = Form(""), password: str = Form(""), password_repeat: str = Form(""), panel: Panel = Depends(get_panel)):
    found = account_mail.look(panel, "activate", token)
    if not found or not found[1].get("activation"):
        return toast(t("mail.link_dead"), "err", status=410)
    row, user = found
    values = {"activation": None, "email_self": 0}
    if user.get("must_change_password"):  # konto założone bez hasła albo z tymczasowym
        values.update(password_hash=_new_password(password, password_repeat), must_change_password=0)
    if not account_mail.use(panel, row):
        return toast(t("mail.link_dead"), "err", status=410)
    panel.db.update("users", user["id"], **values)
    audit.record(panel, "account_activate", user=user, ip=_client_ip(request))
    return redirect(request, "/login", t("mail.activated"))


@router.get("/login/email")
def confirm_email_page(request: Request, token: str = "", panel: Panel = Depends(get_panel)):
    return _mail_page(request, "email", token, account_mail.look(panel, "email", token))


@router.post("/login/email")
async def confirm_email(request: Request, token: str = Form(""), panel: Panel = Depends(get_panel)):
    found = await run_in_threadpool(account_mail.look, panel, "email", token)
    if not found or not await run_in_threadpool(account_mail.use, panel, found[0]):
        return toast(t("mail.link_dead"), "err", status=410)
    new, user = found[0]["email"], found[1]
    if panel.db.fetchone("SELECT id FROM users WHERE email = ?", [new]):
        return toast(t("msg.user_exists"), "err", status=409)
    panel.db.update("users", user["id"], email=new, email_self=0)
    audit.record(panel, "account_email", user=user, ip=_client_ip(request), target=new)
    await email_changed(panel, user, new)
    return redirect(request, "/settings/users" if request.state.user else "/login", t("mail.email_changed", email=new))


async def email_changed(panel: Panel, user: dict, new: str) -> None:
    """Ostrzeżenie na stary adres i alert: zmiana e-maila to droga do przejęcia konta."""
    account_mail.forget(panel, user["id"], "reset", "2fa")
    account_mail.notice(panel, user, "email", new=new)
    account_mail.run(panel, account_mail.account_alert(panel, "account_email_changed", user, t("alerts.text.account_email_changed", old=user["email"], new=new)))


@router.get("/login/forgot")
def forgot_page(request: Request, panel: Panel = Depends(get_panel)):
    if not mailer.reset_on(panel):
        return redirect(request, "/login")
    return render(request, "auth/forgot.html", title=t("mail.reset_title"))


@router.post("/login/forgot")
async def forgot(request: Request, email: str = Form(""), panel: Panel = Depends(get_panel)):
    """Odpowiedź jest zawsze taka sama i od razu, żeby nie zdradzać, które adresy mają konto."""
    if not mailer.reset_on(panel):
        return toast(t("msg.forbidden"), "err", status=403)
    email = email.strip().lower()[:190]
    if not EMAIL.match(email):
        return toast(t("msg.bad_email"), "err", status=400)
    if await run_in_threadpool(panel.limiter.attempt, _client_ip(request)) is None:
        return toast(t("msg.too_many_attempts"), "err", status=429)

    async def work() -> None:
        user = panel.db.fetchone("SELECT * FROM users WHERE email = ?", [email])
        if user and not user.get("activation") and not account_mail.too_soon(panel, user["id"], "reset", account_mail.LINK_GAP):
            try:
                await account_mail.send_reset(panel, user)
            except mailer.MailError:
                pass  # powód jest w dzienniku poczty i w alercie, a tu zdradziłby, że konto istnieje

    account_mail.run(panel, work())
    audit.record(panel, "password_forgot", email=email, ip=_client_ip(request))
    return redirect(request, "/login", t("mail.reset_sent"))


@router.get("/login/reset")
def reset_page(request: Request, token: str = "", panel: Panel = Depends(get_panel)):
    return _mail_page(request, "reset", token, account_mail.look(panel, "reset", token) if mailer.reset_on(panel) else None)


@router.post("/login/reset")
def reset(request: Request, token: str = Form(""), password: str = Form(""), password_repeat: str = Form(""), panel: Panel = Depends(get_panel)):
    """Nowe hasło nie loguje i nie omija 2FA; kończy wszystkie sesje konta."""
    found = account_mail.look(panel, "reset", token) if mailer.reset_on(panel) else None
    if not found or found[0]["email"] != found[1]["email"]:
        return toast(t("mail.link_dead"), "err", status=410)
    row, user = found
    hashed = _new_password(password, password_repeat)
    if not account_mail.use(panel, row):
        return toast(t("mail.link_dead"), "err", status=410)
    panel.db.update("users", user["id"], password_hash=hashed, must_change_password=0)
    panel.sessions.destroy_for_user(user["id"])
    audit.record(panel, "password_reset", user=user, ip=_client_ip(request))
    account_mail.notice(panel, user, "password")
    return redirect(request, "/login", t("mail.password_reset"))


# --- ustawienia -------------------------------------------------------------------------------
# Pełny dostęp: kto dopisze własny serwer logowania, mógłby się nim zalogować na dowolne konto.


@router.get("/settings/signin")
def signin_page(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.FULL_ACCESS))):
    counts = {r["provider_id"]: r["n"] for r in panel.db.fetchall("SELECT provider_id, COUNT(*) AS n FROM sso_identities GROUP BY provider_id")}
    return render(request, "settings/signin.html", title=t("sso.title"), tab="signin", providers=sso.providers(panel), kinds=sso.KINDS, counts=counts,
                  names={key: kind["name"] for key, kind in sso.KINDS.items()},
                  callback=sso.base_url(panel, request) + sso.CALLBACK, has_domain=bool(panel.db.setting("panel_domain")))  # fmt: skip


@router.post("/settings/signin/save")
async def signin_save(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.FULL_ACCESS))):
    form = {k: str(v) for k, v in (await request.form()).items()}
    provider_id = int(form.get("id") or 0) or None
    if provider_id and not panel.db.get("sso_providers", provider_id):
        raise HTTPException(404, t("sso.gone"))
    row_id = await run_in_threadpool(lambda: sso.save(
        panel, provider_id, kind=form.get("kind", ""), name=form.get("name", ""), client_id=form.get("client_id", ""),
        client_secret=form.get("client_secret", ""), issuer=form.get("issuer", ""), allow_panel=bool(form.get("allow_panel")),
        match_email=bool(form.get("match_email")), trust_email=bool(form.get("trust_email")), enabled=not provider_id or bool(form.get("enabled"))))  # fmt: skip
    try:
        await sso.endpoints(panel.db.get("sso_providers", row_id))
    except sso.SsoError as exc:  # zapisane, ale od razu widać literówkę w adresie serwera
        return redirect(request, "/settings/signin", str(exc), "warn")
    return redirect(request, "/settings/signin", t("sso.saved"))


@router.post("/settings/signin/{provider_id}/delete")
def signin_delete(request: Request, provider_id: int, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.FULL_ACCESS))):
    sso.delete(panel, provider_id)
    return redirect(request, "/settings/signin", t("sso.removed"))


@router.get("/settings/mail")
def mail_page(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.FULL_ACCESS))):
    """Skrzynka panelu. Pełny dostęp: kto podstawi własny serwer, zobaczy kody i linki do cudzych kont."""
    conf = mailer.config(panel)
    return render(request, "settings/mail.html", title=t("mail.title"), tab="mail", conf={k: v for k, v in conf.items() if not k.endswith("_password")},
                  presets=mailer.PRESETS, log=mailer.recent(panel), down=[a for a in panel.db.fetchall("SELECT * FROM alerts WHERE rule = 'mail_down' AND status = 'firing'")])  # fmt: skip


@router.post("/settings/mail/save")
async def mail_save(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.FULL_ACCESS))):
    form = {k: str(v) for k, v in (await request.form()).items()}
    conf = mailer.parse(panel, form, sso.base_url(panel, request))
    result = await mailer.test(conf)
    if result["smtp"]:  # z niedziałającą skrzynką nowe konta nie dostałyby linku
        return toast(t("mail.test_smtp", error=result["smtp"]), "err", status=400)
    await run_in_threadpool(mailer.save, panel, conf)
    if result.get("imap"):
        return redirect(request, "/settings/mail", t("mail.test_imap", error=result["imap"]), "warn")
    return redirect(request, "/settings/mail", t("mail.saved"))


@router.post("/settings/mail/test")
async def mail_test(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.FULL_ACCESS))):
    try:
        await mailer.send(panel, user["email"], t("mail.try_subject"), t("mail.try_text"))
    except mailer.MailError as exc:
        return redirect(request, "/settings/mail", str(exc), "err")
    return redirect(request, "/settings/mail", t("mail.try_sent", email=user["email"]))


@router.post("/settings/mail/delete")
def mail_delete(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.FULL_ACCESS))):
    mailer.remove(panel)
    return redirect(request, "/settings/mail", t("mail.removed"))
