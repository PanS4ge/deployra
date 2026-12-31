"""Ustawienia: ogólne, DNS/Cloudflare (z tunelem), użytkownicy, kopia zapasowa, strefa ryzyka."""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import time

import httpx
from fastapi import APIRouter, Depends, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response

from deployra_common.client import RemoteError
from deployra_common.passwords import hash_password, verify_password

from ..context import Panel, get_panel
from ..db import now
from ..i18n import catalog, t
from ..deps import current_user, require
from ..permissions import GROUPS, LABELS, RISKY, Permission, encode, grantable, has, parse
from ..security import SESSION_COOKIE
from ..services import access, account_mail, account_security, bank, cloudflared, db_backups, db_move, dns, guest, mailer, projects, sleep
from ..services.persistent_jobs import ARCHIVE_CHOICES
from ..web import redirect, render, toast

router = APIRouter(dependencies=[Depends(current_user)])
EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
GENERAL_KEYS = ("panel_domain", "base_domain", "acme_email", "default_page", "default_page_target", "gravatar_default", "image_prefix", "language", "theme")
MAX_PAGE = 512 * 1024  # własna strona 404 jedzie na bramkę w każdym stanie proxy


@router.get("/settings")
def general(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_SETTINGS))):
    return render(
        request, "settings/general.html", title=t("nav.settings"), tab="general",
        s=panel.db.settings(), db=panel.db.dialect,
        apps=panel.db.all("apps"), sites=panel.db.all("sites"), archive_days=panel.jobs.archive_days(), archive_choices=ARCHIVE_CHOICES,
        sleep_conf=sleep.config(panel), sleep_scopes=sleep.SCOPES, sleep_minutes=sleep.MINUTES, sleep_label=sleep.label,
    )


@router.post("/settings")
async def save_general(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_SETTINGS))):
    form = await request.form()
    page = form.get("default_page_file")
    if getattr(page, "filename", ""):
        raw = await page.read(MAX_PAGE + 1)
        try:
            html = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            html = ""
        if len(raw) > MAX_PAGE or not html.strip() or "\0" in html:
            return toast(t("settings.default_page_bad_file"), "err", status=400)
        panel.db.set_setting("default_page_html", html)
    elif form.get("default_page") == "custom" and not panel.db.setting("default_page_html"):
        return toast(t("settings.default_page_no_file"), "err", status=400)
    for key in GENERAL_KEYS:
        value = str(form.get(key) or "").strip()
        if key == "base_domain":
            value = value.lower().removeprefix("*.").strip(".")
        if key == "language":
            value = catalog.supported(value) or ""
            panel.default_language = value or panel.config.language or None
        panel.db.set_setting(key, value)
    panel.db.set_setting("acme_staging", bool(form.get("acme_staging")))
    days = str(form.get("jobs_archive_days") or "")
    if days.isdigit() and int(days) in ARCHIVE_CHOICES:
        panel.db.set_setting("jobs_archive_days", int(days))
        panel.jobs.auto_archive()
    if form.get("sleep_scope"):
        await sleep.save_config(panel, str(form["sleep_scope"]), sleep.parse_minutes(form.get("sleep_minutes")) or sleep.DEFAULT_MINUTES)
    from ..services import proxy_state

    await proxy_state.push(panel)
    if form.get("default_page") == "custom" and (old := await proxy_state.gateways_older_than(panel, (4, 3, 0))):
        return toast(t("settings.default_page_old_gateway", name=", ".join(old), version="4.3.0"), "warn")
    return toast(t("msg.settings_saved"))


# --- DNS i Cloudflare -------------------------------------------------------------------------


@router.get("/settings/dns")
def dns_page(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_SETTINGS))):
    s = panel.db.settings()
    return render(request, "settings/dns.html", title=t("settings.tab_dns"), tab="dns", s=s, has_token=bool(s.get("cloudflare_token")),
                  tunnel=cloudflared.state(panel))  # fmt: skip


@router.post("/settings/dns")
async def save_dns(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_SETTINGS))):
    form = await request.form()
    token = str(form.get("cloudflare_token") or "").strip()
    if token:
        panel.db.set_setting("cloudflare_token", panel.sealer.seal(token))
    if form.get("clear_token"):
        panel.db.set_setting("cloudflare_token", None)
    panel.db.set_setting("cloudflare_proxied", bool(form.get("cloudflare_proxied")))
    public_ip = str(form.get("public_ip") or "").strip()
    if public_ip:
        import ipaddress

        try:
            ipaddress.ip_address(public_ip)
        except ValueError:
            return toast(t("msg.bad_ip"), "err", status=400)
    panel.db.set_setting("public_ip", public_ip)
    return redirect(request, "/settings/dns", t("msg.dns_saved"))


@router.post("/settings/dns/verify")
async def verify_token(panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_SETTINGS))):
    cf = dns.client(panel)
    if not cf:
        return toast(t("msg.no_cf_token"), "warn")
    try:
        active = await cf.verify()
        zones = await cf.zones()
    except (dns.DnsError, httpx.HTTPError) as exc:
        return toast(t("msg.token_broken", error=exc), "err", status=400)
    finally:
        await cf.aclose()
    names = ", ".join(z["name"] for z in zones) or t("msg.no_zones")
    return toast(t("msg.token_active" if active else "msg.token_inactive", zones=names), "ok" if active else "warn")


@router.post("/settings/dns/tunnel")
async def enable_tunnel(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_TUNNEL))):
    try:
        await cloudflared.enable(panel)
    except (cloudflared.TunnelError, dns.DnsError, RemoteError, httpx.HTTPError) as exc:
        return toast(f"Cloudflare Tunnel: {getattr(exc, 'detail', exc)}", "err", status=400)  # nazwa własna + szczegóły błędu
    return redirect(request, "/settings/dns", t("msg.cf_tunnel_on"))


@router.post("/settings/dns/tunnel/disable")
async def disable_tunnel(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_TUNNEL))):
    await cloudflared.disable(panel)
    return redirect(request, "/settings/dns", t("msg.cf_tunnel_off"), "warn")


# --- użytkownicy ------------------------------------------------------------------------------


@router.get("/settings/users")
def users_page(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(current_user)):
    rows = panel.db.all("users")
    request.state.require_2fa = bool(panel.db.setting("require_2fa"))
    if not any(has(user, p) for p in USER_ADMIN):  # bez zarządzania kontami: tylko własne konto (zmiana hasła, imienia)
        rows = [r for r in rows if r["id"] == user["id"]]
    zones, hidden = guest.known_domains(panel), panel.db.setting("hidden_domains") or []
    return render(request, "settings/users.html", title=t("nav.users"), tab="users", users=rows, labels=LABELS, risky=RISKY,
                  parse=parse, grantable=grantable, groups=GROUPS, zones=zones, hidden=[d for d in zones if d in hidden], invites=mailer.activation_on(panel),
                  nodes=panel.db.fetchall("SELECT id, name, info FROM nodes WHERE status = 'paired' ORDER BY name"))  # fmt: skip


USER_ADMIN = (Permission.ALLOW_CREATING_USERS_SETTING, Permission.ALLOW_MODIFYING_USERS, Permission.ALLOW_DELETING_USERS)


def _admin_account(row: dict) -> bool:
    """Pierwsze konto albo konto z pełnym dostępem."""
    return bool(row.get("undeletable")) or Permission.FULL_ACCESS in parse(row.get("permissions"))


def _outranks(panel: Panel, actor: dict, target: dict) -> bool:
    """Czy konto może coś, czego `actor` nie może. Zmiana jego hasła albo e-maila byłaby przejęciem tych uprawnień."""
    if has(actor, Permission.FULL_ACCESS):
        return False
    grants = panel.db.fetchall("SELECT perms FROM grants WHERE user_id = ?", [target["id"]])
    theirs = parse(target.get("permissions")) | {access.NEEDS[p] for g in grants for p in g["perms"] or "" if p in access.NEEDS}
    return _admin_account(target) or any(not has(actor, p) for p in theirs)


@router.post("/settings/users/save")
async def save_user(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(current_user)):
    form = await request.form()
    user_id = int(form.get("id") or 0) or None
    target = panel.db.get("users", user_id) if user_id else None
    if user_id and not target:
        raise HTTPException(404, t("msg.no_user"))
    if target and target["id"] != user["id"] and not has(user, Permission.ALLOW_MODIFYING_USERS):
        return toast(t("msg.no_perm_edit_users"), "err", status=403)
    if target and target["id"] != user["id"] and _admin_account(target) and not has(user, Permission.FULL_ACCESS):
        # hasło / e-mail administratora = przejęcie pełnego dostępu
        return toast(t("msg.no_perm_edit_admin"), "err", status=403)
    if target and target["id"] != user["id"] and _outranks(panel, user, target):
        return toast(t("msg.no_perm_edit_stronger"), "err", status=403)
    if not target and not has(user, Permission.ALLOW_CREATING_USERS_SETTING):
        return toast(t("msg.no_perm_create_users"), "err", status=403)
    email = str(form.get("email") or "").strip().lower()
    password = str(form.get("password") or "")
    if not EMAIL.match(email):
        return toast(t("msg.bad_email"), "err", status=400)
    clash = panel.db.fetchone("SELECT id FROM users WHERE email = ?", [email])
    if clash and (not target or clash["id"] != target["id"]):
        return toast(t("msg.user_exists"), "err", status=400)
    invite = not target and mailer.activation_on(panel)  # nowe konto zaczyna działać po kliknięciu linku z maila
    if not target and not password and not invite:
        return toast(t("msg.password_short"), "err", status=400)
    if password and len(password) < 8:
        return toast(t("msg.password_short"), "err", status=400)
    if target and target["id"] == user["id"] and (password or email != target["email"]):
        current = str(form.get("current_password") or "")  # sesja na cudzym komputerze nie wystarczy do zmiany danych logowania
        if not await run_in_threadpool(verify_password, current, target["password_hash"]):
            return toast(t("msg.bad_current_password"), "err", status=403)
    # uprawnienia: można nadać tylko te, które samemu się ma (ryzykowne — tylko z ALLOW_RISKY_PERMISSIONS)
    requested = {p for p in Permission if form.get(f"perm_{p.name}")}
    current = parse(target["permissions"]) if target else set()
    final = set()
    for perm in Permission:
        if perm in requested and grantable(user, perm):
            final.add(perm)
        elif perm in current and not grantable(user, perm):
            final.add(perm)  # nie możesz odebrać czegoś, czego nie możesz nadać
    if target and target.get("undeletable"):
        final.add(Permission.FULL_ACCESS)
    values = {"email": email, "name": str(form.get("name") or "")[:60], "surname": str(form.get("surname") or "")[:60]}
    if target and target["id"] == user["id"]:
        final = current  # własnych uprawnień się nie zmienia
    # konto „tylko przypisane serwery” — nie dla siebie samego ani pierwszego administratora; bez pełnego dostępu
    mode = str(form.get("scoped") or "")
    scoped = mode in ("1", "2") and has(user, Permission.ALLOW_MODIFYING_USERS)
    if target and (target["id"] == user["id"] or target.get("undeletable")):
        scoped = bool(target.get("scoped"))
    if scoped:
        final.discard(Permission.FULL_ACCESS)
    values["scoped"] = int(scoped)
    if has(user, Permission.ALLOW_MODIFYING_USERS) and mode and not (target and target["id"] == user["id"]):  # „2”: sam postawi sobie serwer
        try:
            values["quota"] = guest.quota_from_form(panel, form) if scoped and mode == "2" else None
        except ValueError as exc:
            return toast(str(exc), "err", status=400)
    values["permissions"] = encode(final)
    if password:
        values["password_hash"] = await run_in_threadpool(hash_password, password)
    if not target or target["id"] != user["id"]:
        values["must_change_password"] = int(bool(form.get("must_change_password")))
    moved, note, level = bool(target and email != target["email"]), t("msg.user_saved"), "ok"
    if moved and target["id"] == user["id"] and mailer.configured(panel):  # nowy adres działa dopiero po potwierdzeniu, że to nasza skrzynka
        values["email"], moved = target["email"], False
        try:
            await account_mail.send_email_change(panel, target, email)
            note = t("mail.change_sent", email=email)
        except mailer.MailError as exc:
            note, level = t("mail.change_failed", error=exc), "err"
    elif moved:
        values["email_self"] = int(target["id"] == user["id"] and not has(user, Permission.ALLOW_MODIFYING_USERS))
    if invite:
        values["activation"] = "pending"
        if not password:  # hasło ustawi właściciel konta na stronie z linku
            values.update(password_hash=await run_in_threadpool(hash_password, secrets.token_urlsafe(32)), must_change_password=1)
    if target:
        panel.db.update("users", target["id"], **values)
        if moved and target.get("activation"):  # literówka w adresie zaproszenia
            note, level = await _invite(panel, target["id"])
        elif moved:
            from .signin import email_changed

            await email_changed(panel, target, email)
        if password:
            account_mail.notice(panel, {**target, "email": values["email"]}, "password")
        forced = values.get("must_change_password") and not target.get("must_change_password")
        if (password or forced) and target["id"] != user["id"]:
            panel.sessions.destroy_for_user(target["id"])  # zmiana hasła (albo jej wymuszenie) wylogowuje sesje tego konta
        elif password:  # własne hasło: zostaje tylko ta sesja
            panel.sessions.destroy_others(target["id"], user.get("sid"))
    else:
        new_id = panel.db.insert("users", undeletable=0, created_at=now(), **values)
        if invite:
            note, level = await _invite(panel, new_id)
    return redirect(request, "/settings/users", note, level)


async def _invite(panel: Panel, user_id: int) -> tuple[str, str]:
    """Link aktywacyjny na adres konta → (komunikat, poziom)."""
    target = panel.db.get("users", user_id)
    try:
        await account_mail.send_activation(panel, target)
    except mailer.MailError as exc:
        return t("mail.invite_failed", error=exc), "err"
    return t("mail.invited", email=target["email"]), "ok"


def _waiting(panel: Panel, user: dict, user_id: int) -> dict:
    target = panel.db.get("users", user_id)
    if not target or not target.get("activation"):
        raise HTTPException(404, t("msg.no_user"))
    if _outranks(panel, user, target):
        raise HTTPException(403, t("msg.no_perm_edit_stronger"))
    return target


@router.post("/settings/users/{user_id}/activation/resend")
async def resend_activation(request: Request, user_id: int, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_MODIFYING_USERS))):
    target = _waiting(panel, user, user_id)
    if account_mail.too_soon(panel, target["id"], "activate", account_mail.CODE_GAP):
        return toast(t("mail.code_wait", seconds=account_mail.CODE_GAP), "warn")
    return redirect(request, "/settings/users", *await _invite(panel, target["id"]))


@router.post("/settings/users/{user_id}/activation/skip")
def skip_activation(request: Request, user_id: int, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_MODIFYING_USERS))):
    """Mail nie dochodzi: administrator aktywuje konto sam. Bez hasła od administratora trzeba je najpierw ustawić w edycji konta."""
    target = _waiting(panel, user, user_id)
    panel.db.update("users", target["id"], activation=None)
    account_mail.forget(panel, target["id"], "activate")
    return redirect(request, "/settings/users", t("mail.activated_by_hand", email=target["email"]))


@router.post("/settings/users/domains")
def hide_domain(panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_MODIFYING_USERS)), domain: str = Form(""), hide: str = Form("")):
    """Ukrycie albo przywrócenie domeny na liście w przydziale konta. Bez przeładowania, żeby nie zgubić otwartego formularza."""
    domain = domain.strip().lower()
    try:
        guest.hide_domain(panel, domain, bool(hide))
    except ValueError as exc:
        return toast(str(exc), "err", status=400)
    return toast(t("guest.domain_hidden" if hide else "guest.domain_back", domain=domain))


@router.post("/settings/users/{user_id}/2fa/reset")
def reset_user_2fa(request: Request, user_id: int, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.FULL_ACCESS))):
    """Zgubiony telefon: pełny dostęp wyłącza 2FA innego konta (i kończy jego sesje)."""
    target = panel.db.get("users", user_id)
    if not target:
        raise HTTPException(404, t("msg.no_user"))
    panel.db.update("users", user_id, totp_secret=None, totp_step=None, backup_codes=None, email_2fa=0)
    panel.sessions.destroy_for_user(user_id)
    account_mail.notice(panel, target, "twofa_off")
    account_mail.run(panel, account_mail.account_alert(panel, "account_2fa_off", target, t("alerts.text.account_2fa_off", by=user["email"])))
    return redirect(request, "/settings/users", t("account.2fa_reset", email=target["email"]))


@router.post("/settings/users/require-2fa")
def require_2fa(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_RISKY_SETTINGS))):
    value = not bool(panel.db.setting("require_2fa"))
    if value and not account_security.has_2fa(user):
        return toast(t("account.enable_yours_first"), "err", status=400)
    panel.db.set_setting("require_2fa", value)
    return redirect(request, "/settings/users", t("account.require_on") if value else t("account.require_off"))


@router.post("/settings/users/{user_id}/delete")
def delete_user(request: Request, user_id: int, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_DELETING_USERS))):
    target = panel.db.get("users", user_id)
    if not target:
        raise HTTPException(404, t("msg.no_user"))
    if target.get("undeletable"):
        return toast(t("msg.first_admin"), "err", status=400)
    if target["id"] == user["id"]:
        return toast(t("msg.delete_self"), "err", status=400)
    if _outranks(panel, user, target):
        return toast(t("msg.no_perm_edit_stronger"), "err", status=403)
    panel.sessions.destroy_for_user(target["id"])
    with panel.db.transaction():
        panel.db.execute("UPDATE apps SET owner_id = NULL WHERE owner_id = ?", [target["id"]])  # serwery zostają, przejmuje je administrator
        bank.forget_user(panel, target["id"])
        for table in ("api_tokens", "grants", "project_members", "forward_sessions", "push_subscriptions", "passkeys", "sso_identities", "email_codes"):  # MySQL potrafi nadać ten sam numer następnemu kontu
            panel.db.execute(f"DELETE FROM {table} WHERE user_id = ?", [target["id"]])
        panel.db.delete("users", target["id"])
    return redirect(request, "/settings/users", t("msg.user_deleted", email=target["email"]))


# --- przypisane serwery (konta w stylu Pterodactyla) -------------------------------------------------


def _target_user(panel: Panel, user_id: int) -> dict:
    target = panel.db.get("users", user_id)
    if not target:
        raise HTTPException(404, t("msg.no_user"))
    return target


@router.get("/settings/users/{user_id}/servers")
def user_servers(request: Request, user_id: int, panel: Panel = Depends(get_panel),
                 user: dict = Depends(require(Permission.ALLOW_MODIFYING_USERS))):  # fmt: skip
    target = _target_user(panel, user_id)
    apps = panel.db.fetchall("SELECT a.id, a.name, a.slug, n.name AS node_name FROM apps a LEFT JOIN nodes n ON n.id = a.node_id ORDER BY a.name")
    nodes = panel.db.fetchall("SELECT id, name FROM nodes WHERE status = 'paired' ORDER BY name")
    return render(request, "settings/user_servers.html", title=t("servers.servers_of", email=target["email"]), tab="users", target=target,
                  grants=access.grants_for(panel, user_id), apps=apps, nodes=nodes, perms=access.ALL, names=access.NAMES,
                  app_only=access.APP_ONLY)  # fmt: skip


@router.post("/settings/users/{user_id}/servers")
async def add_user_server(request: Request, user_id: int, panel: Panel = Depends(get_panel),
                          user: dict = Depends(require(Permission.ALLOW_MODIFYING_USERS))):  # fmt: skip
    _target_user(panel, user_id)
    form = await request.form()
    kind = str(form.get("kind") or "app")
    perms = "".join(p for p in access.ALL if form.get(f"perm_{p}"))
    access.check_grantable(user, access.clean_perms(perms, kind))
    access.add(panel, user_id, kind, perms, app_id=int(form.get("app_id") or 0) or None, node_id=int(form.get("node_id") or 0) or None,
               container=str(form.get("container") or "").strip() or None)  # fmt: skip
    return redirect(request, f"/settings/users/{user_id}/servers", t("servers.added"))


@router.post("/settings/users/{user_id}/servers/{grant_id}")
async def update_user_server(request: Request, user_id: int, grant_id: int, panel: Panel = Depends(get_panel),
                             user: dict = Depends(require(Permission.ALLOW_MODIFYING_USERS))):  # fmt: skip
    row = panel.db.fetchone("SELECT * FROM grants WHERE id = ? AND user_id = ?", [grant_id, user_id])
    if not row:
        raise HTTPException(404, t("servers.not_found"))
    if row.get("project_id"):
        return toast(t("projects.grant_from_project"), "err", status=400)
    form = await request.form()
    perms = access.clean_perms("".join(p for p in access.ALL if form.get(f"perm_{p}")), row["kind"])
    access.check_grantable(user, "".join(p for p in perms if p not in (row["perms"] or "")))
    panel.db.update("grants", grant_id, perms=perms)
    return toast(t("servers.saved"))


@router.post("/settings/users/{user_id}/servers/{grant_id}/delete")
def delete_user_server(request: Request, user_id: int, grant_id: int, panel: Panel = Depends(get_panel),
                       user: dict = Depends(require(Permission.ALLOW_MODIFYING_USERS))):  # fmt: skip
    row = panel.db.fetchone("SELECT * FROM grants WHERE id = ? AND user_id = ?", [grant_id, user_id])
    if row and row.get("project_id"):
        return toast(t("projects.grant_from_project"), "err", status=400)
    if row:
        panel.db.delete("grants", grant_id)
        projects.resync(panel, row.get("app_id"))
    return redirect(request, f"/settings/users/{user_id}/servers", t("servers.removed"))


# --- kopia zapasowa -----------------------------------------------------------------------------

_DOWNLOADS: dict[str, tuple[str, bytes, float]] = {}  # sesja → pełna kopia do jednorazowego pobrania


@router.get("/settings/backup")
def backup_page(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_RISKY_SETTINGS))):
    from ..services import panel_backup

    config = panel.db.setting("backup_config") or {}
    db_schedules = db_backups.schedules(panel)
    running = [s["id"] for s in db_schedules if db_backups.is_running(s["id"])]
    return render(request, "settings/backup.html", title=t("settings.tab_backup"), tab="backup", config=config,
                  full_access=has(user, Permission.FULL_ACCESS), min_password=panel_backup.MIN_PASSWORD,
                  db_schedules=db_schedules, db_running=running, db_checking=[s["id"] for s in db_schedules if db_backups.is_checking(s["id"])])  # fmt: skip


@router.post("/settings/backup/storage")
async def save_backup_storage(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_RISKY_SETTINGS))):
    form = await request.form()
    curr = panel.db.setting("backup_config") or {}
    target = str(form.get("target") or "local")
    retention = int(form.get("retention") or 10)
    auto_hours = max(0, min(int(form.get("auto_hours") or 0), 24 * 30))
    secrets_included = bool(form.get("secrets_included"))

    s3_secret = str(form.get("s3_secret_key") or "").strip()
    ftp_pwd = str(form.get("ftp_password") or "").strip()
    sftp_pwd = str(form.get("sftp_password") or "").strip()

    conf = {
        **curr,
        "target": target,
        "retention": retention,
        "auto_hours": auto_hours,
        "secrets_included": secrets_included,
        "local_path": str(form.get("local_path") or "./backups").strip(),
        "s3_endpoint": str(form.get("s3_endpoint") or "https://s3.amazonaws.com").strip(),
        "s3_bucket": str(form.get("s3_bucket") or "").strip(),
        "s3_access_key": str(form.get("s3_access_key") or "").strip(),
        "s3_region": str(form.get("s3_region") or "us-east-1").strip(),
        "s3_prefix": str(form.get("s3_prefix") or "").strip(),
        "ftp_host": str(form.get("ftp_host") or "").strip(),
        "ftp_port": int(form.get("ftp_port") or 21),
        "ftp_user": str(form.get("ftp_user") or "").strip(),
        "ftp_path": str(form.get("ftp_path") or "/").strip(),
        "ftp_tls": bool(form.get("ftp_tls")),
        "sftp_host": str(form.get("sftp_host") or "").strip(),
        "sftp_port": int(form.get("sftp_port") or 22),
        "sftp_user": str(form.get("sftp_user") or "root").strip(),
        "sftp_path": str(form.get("sftp_path") or "/backups").strip(),
    }
    if s3_secret:
        conf["s3_secret_key"] = panel.sealer.seal(s3_secret)
    if ftp_pwd:
        conf["ftp_password"] = panel.sealer.seal(ftp_pwd)
    if sftp_pwd:
        conf["sftp_password"] = panel.sealer.seal(sftp_pwd)

    panel.db.set_setting("backup_config", conf)
    return redirect(request, "/settings/backup", t("msg.settings_saved"))


@router.post("/settings/backup/storage/test")
async def test_backup_storage(panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_RISKY_SETTINGS))):
    from ..services import backup_storage

    try:
        driver = backup_storage.get_driver(panel)
        msg = driver.test()
        return toast(msg, "ok")
    except Exception as exc:
        return toast(f"Błąd połączenia: {exc}", "err", status=400)


@router.post("/settings/backup/storage/run")
async def run_backup_now(panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_RISKY_SETTINGS))):
    from ..services import backup_storage

    res = backup_storage.run_backup(panel)
    if not res.get("ok"):
        from ..services import watch

        await watch.backup_failed(panel, res.get("error") or "?")
    if res.get("ok"):
        return toast(f"Kopia zapasowa wykonana pomyślnie ({res.get('filename')})", "ok")
    return toast(f"Błąd kopii zapasowej: {res.get('error')}", "err", status=500)


@router.get("/settings/backup/export")
def export(secrets_included: bool = False, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_RISKY_SETTINGS))):
    from ..services import backup_storage

    name, data = backup_storage.create_backup_payload(panel, secrets_included)
    return Response(data, media_type="application/json", headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.post("/settings/backup/full")
async def full_backup(request: Request, password: str = Form(""), panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.FULL_ACCESS))):
    """Plik czeka na jedno pobranie; hasło nie trafia do adresu."""
    from ..services import panel_backup

    raw = await run_in_threadpool(panel_backup.create, panel, password)
    for old in [sid for sid, item in _DOWNLOADS.items() if item[2] < time.time()]:
        del _DOWNLOADS[old]
    _DOWNLOADS[user["sid"]] = (panel_backup.filename(), raw, time.time() + 300)
    return redirect(request, "/settings/backup/full")


@router.get("/settings/backup/full")
def full_backup_file(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.FULL_ACCESS))):
    name, raw, until = _DOWNLOADS.pop(user["sid"], ("", b"", 0.0))
    if until < time.time():
        return redirect(request, "/settings/backup")
    return Response(raw, media_type="application/octet-stream", headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})


@router.post("/settings/backup/password")
def full_backup_password(request: Request, password: str = Form(""), panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.FULL_ACCESS))):
    """Z tym hasłem kopie na magazyn są pełne; puste wraca do samych ustawień."""
    from ..services import panel_backup

    config = {**(panel.db.setting("backup_config") or {}), "password": panel.sealer.seal(panel_backup.check_password(password)) if password else None}
    panel.db.set_setting("backup_config", config)
    return redirect(request, "/settings/backup", t("msg.settings_saved"))


@router.post("/settings/backup/import")
async def import_backup(request: Request, file: UploadFile, password: str = Form(""), panel: Panel = Depends(get_panel),
                        user: dict = Depends(require(Permission.ALLOW_RISKY_SETTINGS))):  # fmt: skip
    from ..services import backup_storage, panel_backup

    raw = await file.read()
    if panel_backup.is_full(raw):
        if not has(user, Permission.FULL_ACCESS):  # taka kopia podmienia także konta
            raise HTTPException(403, t("fullbackup.need_full"))
        done = await run_in_threadpool(panel_backup.restore, panel, raw, password)
        await panel_backup.after(panel, request.app)
        return redirect(request, "/login", t("fullbackup.restored", count=done["rows"]))
    try:
        data = json.loads(raw)
        if data.get("deployra") != 1 or not isinstance(data["tables"], dict):
            raise ValueError
    except (ValueError, AttributeError, KeyError):
        return toast(t("msg.not_backup"), "err", status=400)
    restored = 0
    raw_nginx = has(user, Permission.ALLOW_PROXY_ADVANCED)  # surowy nginx z pliku kopii tylko dla tych, którzy mogą go pisać
    from ..services import access_accounts, access_keys

    lists = {row["id"]: row["name"] for row in panel.db.all("access_lists")}
    try:
        with panel.db.transaction():
            for row in data["tables"].get("settings", []):
                value = json.loads(row["value"]) if data.get("version") == 2 else row["value"]  # automatyczne kopie do 5.3.2: zapis z bazy
                if row["skey"] == "cloudflare_token" and isinstance(value, dict):
                    value = panel.sealer.seal(value.get("plain"))
                panel.db.set_setting(row["skey"], value)
            tables = [name for name in ("access_lists", "access_accounts", "access_keys", "certificates", "sites", "streams")
                      if name in data["tables"] or name not in backup_storage.ONLY_WITH_SECRETS]  # fmt: skip
            for table in tables:
                panel.db.execute(f"DELETE FROM {table}")
                for row in data["tables"].get(table, []):
                    if table == "sites" and not raw_nginx:
                        row = {**row, "advanced": "", "locations": [{**loc, "advanced": ""} for loc in row.get("locations") or [] if isinstance(loc, dict)]}
                    panel.db.insert(table, **backup_storage.seal_plain(panel, table, row))
                    restored += 1
            after = {row["id"]: row["name"] for row in panel.db.all("access_lists")}
            for acl_id in [i for i, name in lists.items() if after.get(i) != name]:  # pod tym numerem jest już inna lista
                access_accounts.revoke_acl(panel, acl_id)
                if "access_keys" not in tables:
                    access_keys.delete_all(panel, acl_id)
            if "access_accounts" in tables:  # sesje wskazują konta po numerze, a pod nim może być już kto inny
                panel.db.execute("DELETE FROM forward_sessions WHERE account_id IS NOT NULL")
    except Exception as exc:  # noqa: BLE001 - obcy albo uszkodzony plik; transakcja cofnęła wszystko
        return toast(t("msg.bad_backup", error=str(exc)[:200]), "err", status=400)
    from ..services import proxy_state

    result = await proxy_state.push(panel)
    message, level = proxy_state.push_message(result)
    return redirect(request, "/settings/backup", t("msg.restored", count=restored) + " " + message, level)


# --- rejestry Docker -------------------------------------------------------------------------------


@router.get("/settings/registries")
def registries_page(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_SETTINGS))):
    from ..services import registries

    items = registries.list_registries(panel)
    return render(request, "settings/registries.html", title=t("settings.tab_registries"), tab="registries", items=items)


@router.post("/settings/registries")
async def add_registry_route(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_SETTINGS))):
    from ..services import registries

    form = await request.form()
    name = str(form.get("name") or "").strip()
    url = str(form.get("url") or "").strip()
    username = str(form.get("username") or "").strip()
    password = str(form.get("password") or "").strip()
    try:
        registries.add_registry(panel, name, url, username, password)
        return redirect(request, "/settings/registries", t("msg.registry_added"))
    except ValueError as exc:
        return toast(str(exc), "err", status=400)


@router.post("/settings/registries/{reg_id}/delete")
def delete_registry_route(request: Request, reg_id: int, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_SETTINGS))):
    from ..services import registries

    registries.delete_registry(panel, reg_id)
    return redirect(request, "/settings/registries", t("msg.registry_deleted"))


# --- zmienne współdzielone ------------------------------------------------------------------------


@router.get("/settings/env-groups")
def env_groups_page(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_SETTINGS))):
    from ..services import env_groups
    from .apps import editor_state

    items = []
    for group in env_groups.list_groups(panel):
        full = env_groups.get(panel, group["id"])
        items.append({**group, "enved": editor_state(f"eg-{group['id']}", full["env"], full["scopes"])})
    return render(request, "settings/env_groups.html", title=t("settings.tab_env_groups"), tab="env_groups", items=items,
                  enved_new=editor_state("eg-new", {}, {}))  # fmt: skip


async def _save_env_group(request: Request, panel: Panel, group_id: int | None):
    from ..services import env_groups
    from .apps import env_from_form

    form = await request.form()
    try:
        env, scopes = env_from_form(form)
        env_groups.save(panel, group_id, str(form.get("name") or ""), env, scopes)
    except ValueError as exc:
        return toast(str(exc), "err", status=400)
    return redirect(request, "/settings/env-groups", t("envg.msg.saved"))


@router.post("/settings/env-groups")
async def create_env_group(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_SETTINGS))):
    return await _save_env_group(request, panel, None)


@router.post("/settings/env-groups/{group_id}")
async def update_env_group(group_id: int, request: Request, panel: Panel = Depends(get_panel),
                           user: dict = Depends(require(Permission.ALLOW_SETTINGS))):  # fmt: skip
    return await _save_env_group(request, panel, group_id)


@router.post("/settings/env-groups/{group_id}/delete")
def delete_env_group(request: Request, group_id: int, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_SETTINGS))):  # fmt: skip
    from ..services import env_groups

    env_groups.delete(panel, group_id)
    return redirect(request, "/settings/env-groups", t("envg.msg.deleted"))


# --- Serwer MCP & Tokeny API ----------------------------------------------------------------------


_FRESH_TOKENS: dict[str, tuple[str, float]] = {}  # sesja → (nowy token, do kiedy pokazać); token nie trafia do adresu


@router.get("/settings/mcp")
def mcp_page(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_SETTINGS))):
    from ..services import tokens
    from ..services.mcp_server import registry

    fresh = _FRESH_TOKENS.pop(user.get("sid") or "", None)
    new_token = fresh[0] if fresh and fresh[1] > time.time() else ""
    everyone = has(user, Permission.FULL_ACCESS)  # pełny dostęp widzi i usuwa tokeny wszystkich kont
    token_list = tokens.list_tokens(panel, None if everyone else user["id"])
    base_url = str(request.base_url).rstrip("/")
    tools = registry.list_tools(user)
    return render(
        request, "settings/mcp.html", title=t("settings.tab_mcp"), tab="mcp",
        tokens=token_list, new_token=new_token, base_url=base_url, tools=tools, now_ts=time.time(),
    )


@router.post("/settings/mcp/tokens")
async def create_mcp_token_route(request: Request, panel: Panel = Depends(get_panel),
                                 user: dict = Depends(require(Permission.ALLOW_SETTINGS, Permission.ALLOW_MCP))):  # fmt: skip
    from ..services import tokens

    form = await request.form()
    name = str(form.get("name") or "Agent AI").strip()[:60]
    days = int(form.get("days") or 0) if str(form.get("days") or "0").isdigit() else 90
    raw_token, _ = tokens.create_token(panel, name, user["id"], days=min(days, 3650) or None)
    if user.get("sid"):
        _FRESH_TOKENS[user["sid"]] = (raw_token, time.time() + 300)
    return redirect(request, "/settings/mcp", t("mcp.token_created"))


@router.get("/settings/api")
def api_page(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_SETTINGS))):
    from ..services import tokens

    fresh = _FRESH_TOKENS.pop("api:" + (user.get("sid") or ""), None)
    rows = tokens.list_tokens(panel, None if has(user, Permission.FULL_ACCESS) else user["id"], api=True)
    apps = panel.db.fetchall("SELECT id, slug, name FROM apps ORDER BY name")
    groups = panel.db.fetchall("SELECT id, name FROM projects ORDER BY name")
    return render(
        request, "settings/api.html", projects=groups, project_names={p["id"]: p["name"] for p in groups}, title=t("api.title"), tab="api", tokens=rows, new_token=fresh[0] if fresh and fresh[1] > time.time() else "",
        base_url=str(request.base_url).rstrip("/"), now_ts=time.time(), scopes=tokens.SCOPES, apps=apps, names={a["id"]: a["name"] for a in apps},
    )  # fmt: skip


@router.get("/settings/api/docs")
def api_docs_page(request: Request, user: dict = Depends(require(Permission.ALLOW_SETTINGS))):
    from ..services import api_docs, tokens

    base_url = str(request.base_url).rstrip("/")
    return render(request, "settings/api_docs.html", title=t("apidoc.title"), tab="api", groups=api_docs.groups(base_url), scopes=tokens.SCOPES, errors=api_docs.ERRORS, base_url=base_url)


@router.post("/settings/api/tokens")
async def create_api_token(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_SETTINGS, Permission.ALLOW_MCP))):
    from ..services import tokens
    from .api import NEEDS

    form = await request.form()
    scopes = [s for s in tokens.SCOPES if s in form.getlist("scopes")]
    if not scopes:
        return toast(t("api.pick_scope"), "err", status=400)
    if missing := [t(f"api.scope.{s}") for s in scopes if s in NEEDS and not has(user, NEEDS[s])]:
        return toast(t("api.you_cannot", what=", ".join(missing)), "err", status=403)
    app_ids = project_id = None
    if form.get("which") == "project":
        project_id = int(form["project_id"]) if str(form.get("project_id") or "").isdigit() else 0
        if not panel.db.get("projects", project_id):
            return toast(t("api.pick_project"), "err", status=400)
    elif form.get("which") != "all":
        app_ids = [int(i) for i in form.getlist("app_ids") if str(i).isdigit() and panel.db.get("apps", int(i))]
        if not app_ids:
            return toast(t("api.pick_app"), "err", status=400)
    days = int(form["days"]) if str(form.get("days") or "").isdigit() else 90
    raw, _ = tokens.create_token(panel, str(form.get("name") or "") or "API", user["id"], days=min(days, 3650) or None, scopes=scopes, app_ids=app_ids, project_id=project_id)
    if user.get("sid"):
        _FRESH_TOKENS["api:" + user["sid"]] = (raw, time.time() + 300)
    return redirect(request, "/settings/api", t("mcp.token_created"))


@router.post("/settings/mcp/tokens/{token_id}/delete")
def delete_mcp_token_route(request: Request, token_id: int, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_SETTINGS))):
    from ..services import tokens

    if not tokens.delete_token(panel, token_id, None if has(user, Permission.FULL_ACCESS) else user["id"]):
        return toast(t("mcp.token_not_yours"), "err", status=404)
    back = "/settings/api" if "/settings/api" in request.headers.get("HX-Current-URL", "") else "/settings/mcp"
    return redirect(request, back, t("mcp.token_deleted"))


# --- dziennik zdarzeń ---------------------------------------------------------------------------------


@router.get("/settings/audit")
def audit_page(request: Request, email: str = "", action: str = "", q: str = "", days: int = 30, page: int = 1,
               panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_RISKY_SETTINGS))):  # fmt: skip
    from ..services import audit

    days, page = max(1, min(days, 3650)), max(1, page)
    rows = audit.listing(panel, email=email, action=action, query=q.strip()[:100], days=days, limit=101, offset=(page - 1) * 100)
    return render(request, "settings/audit.html", title=t("audit.title"), tab="audit", rows=rows[:100], more=len(rows) > 100,
                  page=page, f={"email": email, "action": action, "q": q, "days": days}, emails=audit.emails(panel),
                  actions=audit.actions(panel), keep=int(panel.db.setting("audit_days") or audit.DEFAULT_DAYS))  # fmt: skip


@router.get("/settings/audit.csv")
def audit_csv(email: str = "", action: str = "", q: str = "", days: int = 30, panel: Panel = Depends(get_panel),
              user: dict = Depends(require(Permission.ALLOW_RISKY_SETTINGS))):  # fmt: skip
    from ..services import audit

    rows = audit.listing(panel, email=email, action=action, query=q.strip()[:100], days=max(1, min(days, 3650)), limit=50_000)
    return Response(audit.to_csv(rows), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="deployra-audit.csv"'})  # fmt: skip


@router.post("/settings/audit/retention")
def audit_retention(request: Request, days: int = Form(90), panel: Panel = Depends(get_panel),
                    user: dict = Depends(require(Permission.ALLOW_RISKY_SETTINGS))):  # fmt: skip
    from ..services import audit

    panel.db.set_setting("audit_days", max(7, min(days, 3650)))
    audit.cleanup(panel)
    return redirect(request, "/settings/audit", t("audit.retention_saved"))


# --- baza danych panelu ----------------------------------------------------------------------------


@router.get("/settings/database")
def database_page(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_RISKY_SETTINGS))):
    return render(request, "settings/database.html", title=t("dbmove.title"), tab="database", info=db_move.overview(panel))


@router.post("/settings/database/test")
async def database_test(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_RISKY_SETTINGS))):
    url = await run_in_threadpool(db_move.url_from_form, await request.form())

    def check() -> str:
        db = db_move.connect(url)
        try:
            return db_move.version(db)
        finally:
            db.close()

    return toast(t("dbmove.test_ok", version=await run_in_threadpool(check)))


@router.post("/settings/database/move")
async def database_move(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_RISKY_SETTINGS))):
    if panel.config.db_pinned:
        return toast(t("dbmove.pinned"), "err", status=409)
    if any(job.kind == "db_move" and not job.done for job in panel.jobs.list()):
        return toast(t("dbmove.running"), "warn", status=409)
    url = await run_in_threadpool(db_move.url_from_form, await request.form())
    job = panel.jobs.start("db_move", t("dbmove.job", place=db_move.place(url)), lambda job: asyncio.to_thread(db_move.to_mysql, panel, job, url))
    return redirect(request, f"/jobs/{job.id}")


@router.post("/settings/database/sqlite")
async def database_back(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_RISKY_SETTINGS))):
    if panel.config.db_pinned or panel.db.dialect == "sqlite":
        return toast(t("dbmove.pinned"), "err", status=409)
    if any(job.kind == "db_move" and not job.done for job in panel.jobs.list()):
        return toast(t("dbmove.running"), "warn", status=409)
    job = panel.jobs.start("db_move", t("dbmove.job", place=db_move.SQLITE_NAME), lambda job: asyncio.to_thread(db_move.to_sqlite, panel, job))
    return redirect(request, f"/jobs/{job.id}")


# --- strefa ryzyka ---------------------------------------------------------------------------------


@router.get("/settings/risky")
def risky_page(request: Request, user: dict = Depends(require(Permission.ALLOW_RISKY_SETTINGS))):
    return render(request, "settings/risky.html", title=t("settings.tab_risky"), tab="risky")


@router.post("/settings/risky/reset")
def factory_reset(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_RISKY_SETTINGS))):
    """Fabryczny reset panelu: czyści bazę. Węzły i bramka zostają nietknięte (trzeba je potem zresetować i sparować)."""
    with panel.db.transaction():
        for table in panel.db.tables():  # wszystkie: tokeny, przypisania i hasła do rejestrów nie mogą zostać dla następnego właściciela
            panel.db.execute(f"DELETE FROM {table}")
    panel._clients.clear()
    response = redirect(request, "/setup", t("msg.factory_reset"), "warn")
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response
