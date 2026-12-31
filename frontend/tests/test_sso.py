"""Logowanie zewnętrznym kontem: panel (połączone konta, e-mail, 2FA) i strony za logowaniem Deployra. Dostawcę udaje transport httpx."""

from __future__ import annotations

import hashlib
import json
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from deployra_common.passwords import hash_password
from deployra_panel.services import sso

BASE = "https://deploy.example.com"


class Provider:
    """Udawany dostawca: pamięta zapytania i odpowiada ustawioną osobą."""

    def __init__(self) -> None:
        self.person = {"sub": "123", "email": "admin@example.com", "email_verified": True, "name": "Ada"}
        self.emails = [{"email": "ada@example.org", "verified": True, "primary": True}]
        self.issuer, self.calls, self.error = "https://auth.example.net", [], None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        path = request.url.path
        if path.endswith("/.well-known/openid-configuration"):
            root = f"{request.url.scheme}://{request.url.host}"
            return httpx.Response(200, json={"issuer": self.issuer or root, "authorization_endpoint": f"{root}/authorize", "token_endpoint": f"{root}/token",
                                             "userinfo_endpoint": f"{root}/userinfo"})  # fmt: skip
        if path.endswith(("/token", "/access_token")):
            return httpx.Response(400, json={"error": self.error}) if self.error else httpx.Response(200, json={"access_token": "tajny-token"})
        assert request.headers["authorization"] == "Bearer tajny-token"
        return httpx.Response(200, json=self.emails if path == "/user/emails" else self.person)


@pytest.fixture
def outside(monkeypatch):
    provider = Provider()
    monkeypatch.setattr(sso, "transport", httpx.MockTransport(provider))
    monkeypatch.setattr(sso, "_discovered", {})
    return provider


def _provider(admin, **more) -> int:
    data = {"kind": "oidc", "name": "Firma", "client_id": "panel", "client_secret": "sekret-dostawcy", "issuer": "https://auth.example.net", "allow_panel": "1", **more}
    response = admin.post("/settings/signin/save", data=data)
    assert response.status_code == 204, response.headers.get("HX-Trigger")
    return admin.app.state.panel.db.scalar("SELECT MAX(id) AS id FROM sso_providers")


def _browser(admin) -> TestClient:
    return TestClient(admin.app, base_url=BASE, follow_redirects=False)


def _walk(client: TestClient, start: str) -> httpx.Response:
    """Wejście do dostawcy i powrót z kodem."""
    went = client.get(start)
    assert went.status_code == 303, went.text
    query = parse_qs(urlsplit(went.headers["location"]).query)
    assert query["redirect_uri"] == [f"{BASE}/login/sso/callback"] and query["code_challenge_method"] == ["S256"]
    return client.get("/login/sso/callback", params={"code": "kod", "state": query["state"][0]})


def _link(admin, provider: int) -> httpx.Response:
    client = _browser(admin)
    client.cookies.set("dpl_session", admin.cookies["dpl_session"], domain="deploy.example.com")
    client.headers["X-CSRF-Token"] = admin.headers["X-CSRF-Token"]
    went = client.post(f"/account/sso/{provider}/link", data={"password": "bardzo-tajne"})
    assert went.status_code == 303, went.text
    state = parse_qs(urlsplit(went.headers["location"]).query)["state"][0]
    return client.get("/login/sso/callback", params={"code": "kod", "state": state})


def test_unknown_person_gets_no_account(admin, outside):
    provider = _provider(admin)
    panel = admin.app.state.panel
    assert panel.db.get("sso_providers", provider)["client_secret"].startswith("v1:")
    client = _browser(admin)
    assert f"/login/sso/{provider}" in client.get("/login").text
    refused = _walk(client, f"/login/sso/{provider}")
    assert refused.status_code == 401 and "dpl_session" not in client.cookies
    assert len(panel.db.all("users")) == 1 and panel.db.fetchall("SELECT * FROM sso_identities") == []


def test_linked_account_signs_in(admin, outside):
    provider = _provider(admin)
    assert _link(admin, provider).headers["location"] == "/account#sso"
    client = _browser(admin)
    done = _walk(client, f"/login/sso/{provider}?next=/apps")
    assert done.status_code == 303 and done.headers["location"] == "/apps" and "dpl_session" in client.cookies
    token_call = next(c for c in outside.calls if c.url.path == "/token")
    assert token_call.headers["authorization"].startswith("Basic ") and b"code_verifier=" in token_call.content and b"sekret-dostawcy" not in token_call.content
    outside.person = {**outside.person, "sub": "999"}  # inna osoba u tego samego dostawcy, nawet z tym samym adresem
    assert _walk(_browser(admin), f"/login/sso/{provider}").status_code == 401
    assert admin.post(f"/account/sso/{provider}/unlink").status_code == 204
    outside.person = {**outside.person, "sub": "123"}
    assert _walk(_browser(admin), f"/login/sso/{provider}").status_code == 401


def test_link_needs_password(admin, outside):
    provider = _provider(admin)
    assert admin.post(f"/account/sso/{provider}/link", data={"password": "zle"}).status_code == 403


def test_email_match_is_opt_in_and_needs_verified_address(admin, outside):
    provider = _provider(admin, match_email="1")
    outside.person["email_verified"] = False
    assert _walk(_browser(admin), f"/login/sso/{provider}").status_code == 401
    panel = admin.app.state.panel
    panel.db.update("users", 1, email_self=1)  # adres wpisany samemu niczego nie dowodzi
    outside.person["email_verified"] = True
    assert _walk(_browser(admin), f"/login/sso/{provider}").status_code == 401
    panel.db.update("users", 1, email_self=0)
    assert _walk(_browser(admin), f"/login/sso/{provider}").headers["location"] == "/"
    assert panel.db.fetchone("SELECT * FROM sso_identities")["subject"] == hashlib.sha256(b"123").hexdigest()


def test_lookalike_identity_is_someone_else(admin, outside, monkeypatch):
    """MySQL porównuje bez wielkości liter i znaków diakrytycznych, a „Ab1” i „aB1” albo „ä” i „a” to dwie różne osoby."""
    provider, panel = _provider(admin, match_email="1"), admin.app.state.panel
    row = panel.db.get("sso_providers", provider)
    sso.link(panel, row, sso.Identity("Ab1", "Ada"), 1)
    assert sso.user_for(panel, row, sso.Identity("Ab1", "Ada"))["id"] == 1
    assert len({r["subject"] for r in panel.db.fetchall("SELECT * FROM sso_identities")} | {hashlib.sha256(b"aB1").hexdigest()}) == 2
    sso.unlink(panel, provider, 1)
    real = panel.db.fetchone
    monkeypatch.setattr(panel.db, "fetchone", lambda sql, args=(): panel.db.get("users", 1) if "FROM users WHERE email" in sql else real(sql, args))
    with pytest.raises(sso.SsoError):
        sso.user_for(panel, row, sso.Identity("x", "Obcy", ["admin@exämple.com"]))
    assert sso.user_for(panel, row, sso.Identity("x", "Ada", ["admin@example.com"]))["id"] == 1


def test_second_factor_still_required(admin, outside):
    provider = _provider(admin)
    _link(admin, provider)
    panel = admin.app.state.panel
    panel.db.update("users", 1, totp_secret=panel.sealer.seal("JBSWY3DPEHPK3PXP"))
    client = _browser(admin)
    halfway = _walk(client, f"/login/sso/{provider}")
    assert halfway.headers["location"].startswith("/login/2fa") and "dpl_session" not in client.cookies
    assert "dpl_login2fa" in client.cookies and "samesite=lax" in halfway.headers["set-cookie"].lower()


def test_state_is_bound_to_browser_and_single_flow(admin, outside):
    provider = _provider(admin)
    _link(admin, provider)
    victim, attacker = _browser(admin), _browser(admin)
    state = parse_qs(urlsplit(attacker.get(f"/login/sso/{provider}").headers["location"]).query)["state"][0]
    assert victim.get("/login/sso/callback", params={"code": "kod", "state": state}).status_code == 401  # cudzy powrót w naszej przeglądarce
    assert attacker.get("/login/sso/callback", params={"code": "kod", "state": "inny"}).status_code == 401
    assert "dpl_session" not in victim.cookies and "dpl_session" not in attacker.cookies


def test_provider_errors_are_shown_without_secrets(admin, outside):
    provider = _provider(admin)
    outside.error = "invalid_client"
    refused = _walk(_browser(admin), f"/login/sso/{provider}")
    assert refused.status_code == 401 and "invalid_client" in refused.text and "sekret-dostawcy" not in refused.text
    sso._discovered.clear()
    outside.issuer = "https://podstawiony.example"
    assert _browser(admin).get(f"/login/sso/{provider}").status_code == 502


def test_other_host_goes_to_panel_domain_first(admin, outside):
    provider = _provider(admin)
    client = TestClient(admin.app, base_url="https://inny.example.com", follow_redirects=False)
    assert client.get(f"/login/sso/{provider}?next=/apps").headers["location"] == f"{BASE}/login/sso/{provider}?next=/apps"


def test_settings_only_for_full_access(admin, outside):
    panel = admin.app.state.panel
    from deployra_panel.permissions import Permission

    panel.db.insert("users", email="bob@example.com", password_hash=hash_password("bob-haslo-1"), permissions=Permission.ALLOW_SETTINGS.value, created_at="x", undeletable=0)
    client = TestClient(admin.app, follow_redirects=False)
    client.post("/login", data={"email": "bob@example.com", "password": "bob-haslo-1"})
    assert client.get("/settings/signin").status_code == 403 and client.get("/settings/mail").status_code == 403
    assert "/settings/signin" not in client.get("/settings").text


def test_bad_provider_data(admin, outside):
    for bad in ({"kind": "x"}, {"client_id": ""}, {"client_secret": ""}, {"issuer": "http://auth.example.net"}, {"issuer": "https://a:b@auth.example.net"}):
        data = {"kind": "oidc", "client_id": "a", "client_secret": "b", "issuer": "https://auth.example.net", **bad}
        assert admin.post("/settings/signin/save", data=data).status_code == 400, bad


def test_github_uses_only_verified_emails(admin, outside):
    provider = _provider(admin, kind="github", issuer="", match_email="1")
    outside.person = {"id": 77, "login": "ada", "email": "admin@example.com"}  # publiczny adres z profilu nie jest dowodem
    outside.emails = [{"email": "admin@example.com", "verified": False, "primary": True}, {"email": "ada@example.org", "verified": True}]
    assert _walk(_browser(admin), f"/login/sso/{provider}").status_code == 401
    outside.emails[0]["verified"] = True
    assert _walk(_browser(admin), f"/login/sso/{provider}").status_code == 303


# --- strony za logowaniem Deployra ----------------------------------------------------------------


@pytest.fixture
def site(admin, outside):
    panel = admin.app.state.panel
    provider = _provider(admin, allow_panel="")
    acl = panel.db.insert("access_lists", name="film", login_mode="deployra", deployra_login=1, allow_panel=0,
                          sso={"providers": [provider], "allow": ["jan@example.net", "@firma.example"]})  # fmt: skip
    panel.db.insert("sites", kind="proxy", domains=["film.example.com"], enabled=1, access_list_id=acl, created_at="x")
    return provider, acl


def _enter(admin, provider: int, rd: str = "https://film.example.com/a?b=1") -> httpx.Response:
    client = _browser(admin)
    return _walk(client, f"/login/sso/{provider}?" + httpx.QueryParams({"rd": rd}).__str__())


def _gateway(admin):
    from deployra_panel.services import access_accounts

    panel = admin.app.state.panel
    headers = {"X-Deployra-Gw": access_accounts.gw_token(panel), "X-Deployra-Host": "film.example.com", "X-Forwarded-Proto": "https", "host": "film.example.com"}
    return TestClient(admin.app, base_url="https://film.example.com", follow_redirects=False, headers=headers)


def test_invited_person_enters_site(admin, outside, site):
    provider, acl = site
    panel, app = admin.app.state.panel, _gateway(admin)
    assert f"{BASE}/login/sso/{provider}?rd=" in app.get("/auth/forward/login?rd=/a").text
    outside.person = {"sub": "5", "email": "Ola@Firma.example", "email_verified": True}
    back = urlsplit(_enter(admin, provider).headers["location"])
    assert back.netloc == "film.example.com" and back.path == "/__deployra_auth/callback"
    entered = app.get("/auth/forward/callback?" + back.query)
    assert entered.status_code == 302 and entered.headers["location"] == "https://film.example.com/a"
    checked = app.get("/auth/forward")
    assert checked.status_code == 204 and checked.headers["X-Deployra-User"] == "ola@firma.example"
    assert app.get("/auth/forward/callback?" + back.query).status_code == 401  # token jest jednorazowy
    panel.db.update("access_lists", acl, sso={"providers": [provider], "allow": ["jan@example.net"]})
    assert app.get("/auth/forward").status_code == 401  # zdjęcie z listy działa od razu


def test_uninvited_or_foreign_host(admin, outside, site):
    provider, _ = site
    outside.person = {"sub": "5", "email": "obcy@example.org", "email_verified": True}
    assert _enter(admin, provider).status_code == 401
    outside.person["email"] = "jan@example.net"
    assert _enter(admin, provider, "https://inna.example.com/").status_code == 401
    assert _enter(admin, provider).status_code == 302
    assert _browser(admin).get(f"/login/sso/{provider}").status_code == 404  # ten dostawca nie loguje do panelu


def test_token_works_only_on_its_host(admin, outside, site):
    provider, acl = site
    panel = admin.app.state.panel
    panel.db.insert("sites", kind="proxy", domains=["drugi.example.com"], enabled=1, access_list_id=acl, created_at="x")
    outside.person = {"sub": "5", "email": "jan@example.net", "email_verified": True}
    query = urlsplit(_enter(admin, provider).headers["location"]).query
    other = _gateway(admin)
    assert other.get("/auth/forward/callback?" + query, headers={"host": "drugi.example.com"}).status_code == 401


def test_shared_password_change_keeps_external_sessions(admin, outside, site):
    from deployra_panel.services import access_accounts

    provider, acl = site
    panel = admin.app.state.panel
    row = panel.db.get("access_lists", acl)
    access_accounts.create_session(panel, row, "film.example.com", "192.0.2.1", "", sso=(provider, "jan@example.net"))
    access_accounts.create_session(panel, row, "film.example.com", "192.0.2.1", "")
    access_accounts.revoke_shared(panel, acl)
    assert [s["sso_email"] for s in panel.db.fetchall("SELECT * FROM forward_sessions")] == ["jan@example.net"]
    sso.delete(panel, provider)
    assert panel.db.fetchall("SELECT * FROM forward_sessions") == []


def test_access_list_form(admin, outside, site):
    provider, acl = site
    page = admin.get(f"/proxy/access/{acl}").text
    assert "jan@example.net" in page and 'name="sso_providers"' in page
    form = {"id": acl, "name": "film", "login_mode": "deployra", "sso_providers": str(provider)}
    assert admin.post("/proxy/access/save", data={**form, "sso_allow": ""}).status_code == 400
    assert admin.post("/proxy/access/save", data={**form, "sso_allow": "nie adres"}).status_code == 400
    assert admin.post("/proxy/access/save", data={**form, "sso_allow": "@firma.example", "require_totp": "1"}).status_code == 400
    assert admin.post("/proxy/access/save", data={**form, "sso_allow": "*@Firma.example\nola@example.net"}).status_code == 204
    saved = admin.app.state.panel.db.get("access_lists", acl)["sso"]
    assert saved == {"providers": [provider], "allow": ["@firma.example", "ola@example.net"]}, json.dumps(saved)


@pytest.mark.parametrize("email, ok", [("a@firma.pl", True), ("a@x.firma.pl", False), ("a@firma.pl.evil.test", False), ("jan@example.net", True), ("xjan@example.net", False)])
def test_allow_rules(email, ok):
    assert bool(sso.allowed_email(sso.parse_allow("@firma.pl, jan@example.net"), [email])) is ok
