"""Logowanie przez zewnętrzne konto (OAuth2): Google, GitHub, Discord albo własny serwer OpenID Connect.

Identyfikator i sekret aplikacji OAuth podaje administrator. Tak uzyskaną tożsamość panel używa na dwa sposoby:
- logowanie do panelu: na konto, które jest z nią połączone (kont nie zakładamy). Gdy konto ma 2FA, kod dalej jest potrzebny,
- wejście na stronę za logowaniem Deployra: dla adresów e-mail albo domen wpisanych w liście dostępu, bez konta w panelu.

Liczy się tylko e-mail, który dostawca potwierdził. Token dostępu służy do jednego zapytania o tożsamość i nigdzie go nie zapisujemy.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

import httpx

from .. import __version__
from ..db import now
from ..i18n import t
from . import forward_auth

STATE_COOKIE, STATE_TTL = "dpl_sso", 600
CALLBACK = "/login/sso/callback"
DISCOVERY_TTL = 3600
TIMEOUT = 15
EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
DOMAIN = re.compile(r"^@([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z0-9-]{2,}$")

KINDS: dict[str, dict[str, Any]] = {
    "google": {"name": "Google", "icon": "google", "scope": "openid email profile", "issuer": "https://accounts.google.com",
               "docs": "https://console.cloud.google.com/apis/credentials"},
    "github": {"name": "GitHub", "icon": "github", "scope": "read:user user:email", "docs": "https://github.com/settings/developers",
               "authorize": "https://github.com/login/oauth/authorize", "token": "https://github.com/login/oauth/access_token",
               "userinfo": "https://api.github.com/user"},
    "discord": {"name": "Discord", "icon": "discord", "scope": "identify email", "docs": "https://discord.com/developers/applications",
                "authorize": "https://discord.com/oauth2/authorize", "token": "https://discord.com/api/oauth2/token",
                "userinfo": "https://discord.com/api/users/@me"},
    "oidc": {"name": "OpenID Connect", "icon": "person-badge", "scope": "openid email profile", "docs": ""},
}  # fmt: skip

_discovered: dict[str, tuple[float, dict[str, Any]]] = {}
transport: httpx.AsyncBaseTransport | None = None  # testy podstawiają tu udawanego dostawcę


class SsoError(ValueError):
    """Powód do pokazania na stronie logowania."""


@dataclass
class Identity:
    subject: str
    name: str = ""
    emails: list[str] = field(default_factory=list)  # tylko potwierdzone przez dostawcę


# --- dostawcy ---------------------------------------------------------------------------------


def providers(panel: Any, only_panel: bool = False) -> list[dict[str, Any]]:
    rows = panel.db.fetchall("SELECT * FROM sso_providers ORDER BY name")
    return [{**r, "icon": KINDS[r["kind"]]["icon"]} for r in rows if r["kind"] in KINDS and (r["enabled"] and r["allow_panel"] or not only_panel)]


def provider(panel: Any, provider_id: int | None) -> dict[str, Any] | None:
    row = panel.db.get("sso_providers", provider_id) if provider_id else None
    return row if row and row["enabled"] and row["kind"] in KINDS else None


def save(panel: Any, provider_id: int | None, *, kind: str, name: str, client_id: str, client_secret: str, issuer: str, allow_panel: bool,
         match_email: bool, trust_email: bool, enabled: bool = True) -> int:  # fmt: skip
    old = panel.db.get("sso_providers", provider_id) if provider_id else None
    kind = old["kind"] if old else kind
    if kind not in KINDS:
        raise ValueError(t("sso.bad_kind"))
    client_id, client_secret = client_id.strip(), client_secret.strip()
    if not client_id or not (client_secret or old):
        raise ValueError(t("sso.need_keys"))
    issuer = issuer.strip().rstrip("/") if kind == "oidc" else KINDS[kind].get("issuer")
    if kind == "oidc" and not _secure(issuer):
        raise ValueError(t("sso.bad_issuer"))
    values = {"name": name.strip()[:40] or KINDS[kind]["name"], "client_id": client_id[:500], "issuer": issuer, "allow_panel": int(allow_panel),
              "match_email": int(match_email), "trust_email": int(trust_email and kind == "oidc"), "enabled": int(enabled)}  # fmt: skip
    if client_secret:
        values["client_secret"] = panel.sealer.seal(client_secret)
    if old:
        panel.db.update("sso_providers", old["id"], **values)
        if old.get("issuer") != issuer:  # inny serwer: „ten sam” numer konta należy tam do kogoś innego
            panel.db.execute("DELETE FROM sso_identities WHERE provider_id = ?", [old["id"]])
            _leave_sites(panel, old["id"])
        return old["id"]
    return panel.db.insert("sso_providers", kind=kind, created_at=now(), **values)


def delete(panel: Any, provider_id: int) -> None:
    panel.db.execute("DELETE FROM sso_identities WHERE provider_id = ?", [provider_id])
    _leave_sites(panel, provider_id)
    panel.db.delete("sso_providers", provider_id)


def _leave_sites(panel: Any, provider_id: int) -> None:
    panel.db.execute("DELETE FROM forward_sessions WHERE sso_provider = ?", [provider_id])


def _secure(url: str | None) -> bool:
    try:
        parts = urlsplit(url or "")
        return bool(parts.hostname) and not parts.username and (parts.scheme == "https" or (parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1")))
    except ValueError:
        return False


def _http() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=TIMEOUT, transport=transport, headers={"User-Agent": f"Deployra/{__version__}", "Accept": "application/json"})


async def endpoints(row: dict[str, Any]) -> dict[str, Any]:
    """Adresy logowania dostawcy; serwer OpenID Connect sam je opisuje."""
    known = KINDS[row["kind"]]
    if known.get("authorize"):
        return {"authorize": known["authorize"], "token": known["token"], "userinfo": known["userinfo"], "basic": False}
    issuer = row["issuer"]
    at, cached = _discovered.get(issuer, (0.0, {}))
    if time.time() - at < DISCOVERY_TTL:
        return cached
    try:
        async with _http() as http:
            response = await http.get(f"{issuer}/.well-known/openid-configuration", follow_redirects=True)
            response.raise_for_status()
            data = response.json()
        found = {"authorize": data["authorization_endpoint"], "token": data["token_endpoint"], "userinfo": data["userinfo_endpoint"],
                 "basic": "client_secret_post" not in (data.get("token_endpoint_auth_methods_supported") or ["client_secret_basic"])}  # fmt: skip
        same = str(data.get("issuer") or "").rstrip("/") == issuer
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise SsoError(t("sso.no_server", name=row["name"], error=type(exc).__name__)) from exc
    if not same or not all(_secure(found[k]) for k in ("authorize", "token", "userinfo")):
        raise SsoError(t("sso.no_server", name=row["name"], error="issuer"))
    _discovered[issuer] = (time.time(), found)
    return found


# --- przebieg logowania -----------------------------------------------------------------------


def base_url(panel: Any, request: Any) -> str:
    """Adres panelu, który zna dostawca. Bez domeny panelu — ten, pod którym panel otwarto (podgląd na localhost)."""
    domain = str(panel.db.setting("panel_domain") or "").strip().lower()
    return f"https://{domain}" if domain else str(request.base_url).rstrip("/")


async def begin(panel: Any, row: dict[str, Any], base: str, mode: str, target: str, user_id: int = 0) -> tuple[str, str]:
    """(adres strony logowania dostawcy, wartość ciasteczka). `mode`: login, link (połączenie konta) albo site (strona za proxy)."""
    urls = await endpoints(row)
    state, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    cookie = forward_auth._pack(panel, "sso", {"s": state, "v": verifier, "p": row["id"], "m": mode, "t": target if len(target) <= 700 else "",
                                               "u": user_id, "e": time.time() + STATE_TTL})  # fmt: skip
    query = {"response_type": "code", "client_id": row["client_id"], "redirect_uri": base + CALLBACK, "scope": KINDS[row["kind"]]["scope"],
             "state": state, "code_challenge": challenge, "code_challenge_method": "S256"}  # fmt: skip
    if row["kind"] == "google":
        query["prompt"] = "select_account"
    return f"{urls['authorize']}{'&' if '?' in urls['authorize'] else '?'}{urlencode(query)}", cookie


def read_state(panel: Any, cookie: str | None, state: str) -> dict[str, Any]:
    data = forward_auth._unpack(panel, "sso", cookie)
    if not data or not state or not hmac.compare_digest(str(data.get("s")).encode(), state.encode()):
        raise SsoError(t("sso.expired"))
    return data


async def finish(panel: Any, row: dict[str, Any], base: str, code: str, verifier: str) -> Identity:
    """Kod z powrotu od dostawcy → potwierdzona tożsamość."""
    urls = await endpoints(row)
    secret = panel.sealer.unseal(row["client_secret"]) or ""
    form = {"grant_type": "authorization_code", "code": code, "redirect_uri": base + CALLBACK, "code_verifier": verifier}
    headers = {}
    if urls["basic"]:
        pair = f"{quote(row['client_id'], safe='')}:{quote(secret, safe='')}"
        headers["Authorization"] = "Basic " + base64.b64encode(pair.encode()).decode()
    else:
        form.update(client_id=row["client_id"], client_secret=secret)
    try:
        async with _http() as http:
            response = await http.post(urls["token"], data=form, headers=headers)
            data = response.json()
            token = data.get("access_token")
            if not token:  # np. zły sekret; treść odpowiedzi nie zawiera naszych danych
                raise SsoError(t("sso.refused", name=row["name"], error=str(data.get("error") or response.status_code)[:80]))
            auth = {"Authorization": f"Bearer {token}"}
            answer = await http.get(urls["userinfo"], headers=auth)
            answer.raise_for_status()
            info = answer.json()
            extra = None
            if row["kind"] == "github":
                mails = await http.get("https://api.github.com/user/emails", headers=auth)
                extra = mails.json() if mails.status_code == 200 else []
    except SsoError:
        raise
    except (httpx.HTTPError, ValueError, AttributeError) as exc:
        raise SsoError(t("sso.no_server", name=row["name"], error=type(exc).__name__)) from exc
    return _identity(row, info, extra)


def _identity(row: dict[str, Any], info: Any, github_emails: Any = None) -> Identity:
    if not isinstance(info, dict):
        raise SsoError(t("sso.refused", name=row["name"], error="userinfo"))
    subject = str(info.get("sub" if row["kind"] in ("google", "oidc") else "id") or "")
    if not subject:
        raise SsoError(t("sso.refused", name=row["name"], error="userinfo"))
    if row["kind"] == "github":
        found = [e for e in github_emails or [] if isinstance(e, dict) and e.get("verified") is True]
        emails = [str(e.get("email") or "") for e in sorted(found, key=lambda e: not e.get("primary"))]
    else:
        checked = info.get("verified" if row["kind"] == "discord" else "email_verified")
        emails = [str(info.get("email") or "")] if checked in (True, "true") or row.get("trust_email") else []
    name = info.get("name") or info.get("global_name") or info.get("login") or info.get("preferred_username") or info.get("username") or ""
    return Identity(subject, str(name)[:80], [e.strip().lower() for e in emails if EMAIL.match(e.strip())])


# --- konta panelu -----------------------------------------------------------------------------


def linked(panel: Any, user_id: int) -> dict[int, dict[str, Any]]:
    """Połączone konta: dostawca → wpis."""
    return {r["provider_id"]: r for r in panel.db.fetchall("SELECT * FROM sso_identities WHERE user_id = ?", [user_id])}


def _known(panel: Any, row: dict[str, Any], identity: Identity) -> dict[str, Any] | None:
    return panel.db.fetchone("SELECT * FROM sso_identities WHERE provider_id = ? AND subject = ?", [row["id"], _digest(identity.subject)])


def _digest(subject: str) -> str:
    """W bazie leży skrót identyfikatora: MySQL porównuje teksty bez wielkości liter, więc „Ab1” i „aB1” byłyby tą samą osobą."""
    return hashlib.sha256(subject.encode()).hexdigest()


def link(panel: Any, row: dict[str, Any], identity: Identity, user_id: int) -> None:
    taken = _known(panel, row, identity)
    if taken and taken["user_id"] != user_id:
        raise SsoError(t("sso.taken", name=row["name"]))
    panel.db.execute("DELETE FROM sso_identities WHERE provider_id = ? AND user_id = ?", [row["id"], user_id])
    panel.db.insert("sso_identities", provider_id=row["id"], subject=_digest(identity.subject), user_id=user_id,
                    label=(identity.emails[0] if identity.emails else identity.name or identity.subject)[:180], created_at=now(), last_used_at=time.time())  # fmt: skip


def unlink(panel: Any, provider_id: int, user_id: int) -> None:
    panel.db.execute("DELETE FROM sso_identities WHERE provider_id = ? AND user_id = ?", [provider_id, user_id])


def user_for(panel: Any, row: dict[str, Any], identity: Identity) -> dict[str, Any]:
    """Konto panelu tej osoby: już połączone albo (gdy administrator na to pozwolił) o tym samym, potwierdzonym adresie e-mail."""
    if not row["allow_panel"]:
        raise SsoError(t("sso.no_account", name=row["name"]))
    known = _known(panel, row, identity)
    if known and (user := panel.db.get("users", known["user_id"])):
        panel.db.update("sso_identities", known["id"], last_used_at=time.time())
        return user
    for email in identity.emails if row["match_email"] else []:
        user = panel.db.fetchone("SELECT * FROM users WHERE email = ?", [email])
        # adres, który ktoś wpisał sobie sam, niczego nie dowodzi; konto połączone już z kimś innym też zostaje jego.
        # MySQL uznaje „ä” i „a” za ten sam znak, a to różne domeny, stąd dokładne porównanie
        if user and user["email"].lower() == email and not user.get("email_self") and row["id"] not in linked(panel, user["id"]):
            link(panel, row, identity, user["id"])
            return user
    raise SsoError(t("sso.no_account", name=row["name"]))


# --- strony za logowaniem Deployra --------------------------------------------------------------


def parse_allow(text: str) -> list[str]:
    """Kto może wejść: adresy e-mail albo całe domeny (`@firma.pl`), po jednym w linii."""
    out: list[str] = []
    for raw in re.split(r"[\s,;]+", text.lower()):
        if not raw:
            continue
        entry = raw.replace("*@", "@", 1) if raw.startswith("*@") else raw
        if not (DOMAIN.match(entry) or (EMAIL.match(entry) and not entry.startswith("@"))):
            raise ValueError(t("sso.bad_allow", value=raw[:80]))
        if entry not in out:
            out.append(entry)
    return out[:500]


def allowed_email(allow: list[str], emails: list[str]) -> str | None:
    """Pierwszy adres, który lista wpuszcza. Pusta lista nie wpuszcza nikogo."""
    entries = set(allow or [])
    return next((e for e in emails if e in entries or "@" + e.rpartition("@")[2] in entries), None)


def of_list(panel: Any, acl: dict[str, Any]) -> list[dict[str, Any]]:
    """Dostawcy, przez których można wejść na strony tej listy."""
    conf = acl.get("sso") or {}
    wanted = set(conf.get("providers") or [])
    return [p for p in providers(panel) if p["enabled"] and p["id"] in wanted] if conf.get("allow") else []


def still_allowed(panel: Any, acl: dict[str, Any], provider_id: int, email: str) -> bool:
    return any(p["id"] == provider_id for p in of_list(panel, acl)) and bool(allowed_email((acl.get("sso") or {}).get("allow") or [], [email]))
