"""Hasło tymczasowe: konto z losowym hasłem musi ustawić własne przy pierwszym logowaniu."""

from __future__ import annotations

import asyncio
import re
from types import SimpleNamespace

from fastapi.testclient import TestClient

from deployra_common import totp
from deployra_common.passwords import verify_password
from deployra_panel.deps import ws_session

TEMP, OWN = "Losowe-Haslo-123", "moje-wlasne-haslo"


def _create(admin, **extra) -> dict:
    data = {"email": "kolega@example.com", "password": TEMP, "must_change_password": "1", **extra}
    response = admin.post("/settings/users/save", data=data)
    assert response.status_code == 204, response.headers
    return admin.app.state.panel.db.fetchone("SELECT * FROM users WHERE email = 'kolega@example.com'")


def _login(admin, password=TEMP, **data):
    client = TestClient(admin.app, follow_redirects=False, headers={"HX-Request": "true"})
    return client, client.post("/login", data={"email": "kolega@example.com", "password": password, **data})


def _csrf(client) -> None:
    page = client.get("/login/password").text
    client.headers["X-CSRF-Token"] = re.search(r'name="csrf-token" content="([^"]+)"', page).group(1)


def test_first_login_requires_own_password(admin):
    panel = admin.app.state.panel
    user = _create(admin, perm_ALLOW_MODIFY_DOCKERS="1")
    assert user["must_change_password"] == 1
    client, response = _login(admin, next="/apps?x=1")
    assert response.headers["HX-Redirect"] == "/login/password?next=%2Fapps%3Fx%3D1"
    _csrf(client)
    for path in ("/", "/apps", "/account", "/settings/users", "/auth/forward/start?rd=https://a.example.com/"):  # reszta panelu zamknięta
        assert client.get(path).headers["HX-Redirect"] == "/login/password", path
    assert client.post("/account/2fa/start").status_code == 403
    socket = SimpleNamespace(cookies=dict(client.cookies))
    assert asyncio.run(ws_session(socket, panel)) is None  # terminale omijają middleware
    for password, repeat in (("krotkie", "krotkie"), (OWN, "inne-haslo-1"), (TEMP, TEMP)):
        assert client.post("/login/password", data={"password": password, "password_repeat": repeat}).status_code == 400
    assert panel.db.get("users", user["id"])["must_change_password"] == 1
    other = panel.sessions.create(user["id"], "1.2.3.4", "inna przeglądarka")[0]
    done = client.post("/login/password", data={"password": OWN, "password_repeat": OWN, "next": "/apps?x=1"})
    assert done.status_code == 204 and done.headers["HX-Redirect"] == "/apps?x=1"
    after = panel.db.get("users", user["id"])
    assert after["must_change_password"] == 0 and verify_password(OWN, after["password_hash"])
    assert panel.sessions.load(other) is None and client.get("/apps").status_code == 200
    assert _login(admin)[1].status_code == 401  # tymczasowe już nie działa
    assert _login(admin, OWN)[1].headers["HX-Redirect"] == "/"


def test_page_is_only_for_temporary_passwords(admin):
    """Trasa nie pyta o obecne hasło, więc przy zwykłym koncie nie może niczego zmienić."""
    assert TestClient(admin.app, follow_redirects=False).get("/login/password").headers["location"].startswith("/login")
    assert admin.get("/login/password").headers["HX-Redirect"] == "/"
    assert admin.post("/login/password", data={"password": OWN, "password_repeat": OWN}).status_code == 403
    me = admin.app.state.panel.db.fetchone("SELECT * FROM users WHERE undeletable = 1")
    assert verify_password("bardzo-tajne", me["password_hash"])


def test_change_is_optional_and_admin_can_require_it_later(admin):
    panel = admin.app.state.panel
    user = _create(admin, must_change_password="")
    assert user["must_change_password"] == 0
    client, response = _login(admin)
    assert response.headers["HX-Redirect"] == "/"
    base = {"id": user["id"], "email": user["email"]}
    assert admin.post("/settings/users/save", data={**base, "must_change_password": "1"}).status_code == 204
    assert panel.sessions.of_user(user["id"]) == []  # wymuszenie wylogowuje, więc hasło ustawi tylko ktoś, kto zna obecne
    assert "must_change_password" in admin.get("/settings/users").text
    assert _login(admin)[1].headers["HX-Redirect"].startswith("/login/password")
    me = panel.db.fetchone("SELECT * FROM users WHERE undeletable = 1")  # sobie samemu się tego nie włączy
    assert admin.post("/settings/users/save", data={"id": me["id"], "email": me["email"], "must_change_password": "1"}).status_code == 204
    assert panel.db.get("users", me["id"])["must_change_password"] == 0


def test_works_with_scoped_accounts_and_2fa(admin):
    panel = admin.app.state.panel
    user = _create(admin, scoped="1")
    client, _ = _login(admin)
    assert client.get("/servers").headers["HX-Redirect"] == "/login/password"
    _csrf(client)
    assert client.post("/login/password", data={"password": OWN, "password_repeat": OWN}).status_code == 204
    assert client.get("/servers").status_code == 200
    secret = totp.new_secret()
    panel.db.update("users", user["id"], totp_secret=panel.sealer.seal(secret), must_change_password=1)
    client, first = _login(admin, OWN)
    assert first.headers["HX-Redirect"].startswith("/login/2fa")
    second = client.post("/login/2fa", data={"code": totp.code_at(secret, totp.now_step())})
    assert second.headers["HX-Redirect"].startswith("/login/password")
