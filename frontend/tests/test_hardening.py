"""Obrona kont i sesji: limity kodów 2FA, terminale i MCP po odebraniu dostępu, menedżer użytkowników, sprzątanie po koncie."""

from __future__ import annotations

import asyncio
import re

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from deployra_common import totp
from deployra_common.passwords import hash_password
from deployra_common.schemas import AppSource, AppSpec
from deployra_panel.permissions import Permission, encode
from deployra_panel.security import SESSION_COOKIE
from deployra_panel.services import access, deploy, guest, tokens

PASSWORD = "bob-haslo-123"


def _enable(client) -> list[str]:
    secret = re.search(r"secret=([A-Z2-7]+)", client.post("/account/2fa/start").text).group(1)
    done = client.post("/account/2fa/enable", data={"code": totp.code_at(secret, totp.now_step())})
    return sorted(set(re.findall(r"[A-Z2-9]{4}-[A-Z2-9]{4}", done.text)))


def _user(panel, email, *perms, **extra) -> int:
    return panel.db.insert("users", email=email, password_hash=hash_password(PASSWORD), name=email[:3], permissions=encode(set(perms)),
                           created_at="x", undeletable=0, **extra)  # fmt: skip


def _as(admin, user_id) -> TestClient:
    panel = admin.app.state.panel
    sid, csrf = panel.sessions.create(user_id, "127.0.0.1", "pytest")
    return TestClient(admin.app, follow_redirects=False, cookies={SESSION_COOKIE: sid}, headers={"HX-Request": "true", "X-CSRF-Token": csrf})


# --- 2FA: hasło nie zeruje licznika kodów, a granica jest też na konto ---------------------------------------------


def _password_step(admin, ip) -> tuple[TestClient, int]:
    admin.app.state.panel.config.trusted_proxies = "*"
    client = TestClient(admin.app, follow_redirects=False, headers={"HX-Request": "true"}, client=(ip, 5000))
    return client, client.post("/login", data={"email": "admin@example.com", "password": "bardzo-tajne"}).status_code


def test_correct_password_does_not_reset_the_code_counter(admin):
    _enable(admin)
    limit = admin.app.state.panel.limiter.limit
    statuses = []
    for _ in range(limit + 2):  # napastnik zna hasło i przed każdym kodem loguje się od nowa
        client, status = _password_step(admin, "203.0.113.5")
        statuses.append(client.post("/login/2fa", data={"code": "000000"}).status_code if status == 204 else status)
    assert statuses[0] == 401 and statuses[-1] == 429


def test_codes_are_limited_per_account_from_many_addresses(admin):
    codes = _enable(admin)
    limit = admin.app.state.panel.limiter.limit
    statuses = []
    for n in range(limit + 1):
        client, _ = _password_step(admin, f"203.0.113.{n + 10}")
        statuses.append(client.post("/login/2fa", data={"code": "000000"}).status_code)
    assert statuses[:limit] == [401] * limit and statuses[-1] == 429
    client, _ = _password_step(admin, "198.51.100.7")
    assert client.post("/login/2fa", data={"code": codes[0]}).status_code == 429  # dobry kod też czeka do końca blokady


@pytest.mark.parametrize("path", ["/account/2fa/backup", "/account/2fa/disable"])
def test_stolen_session_cannot_guess_codes(admin, path):
    _enable(admin)
    limit = admin.app.state.panel.limiter.limit
    statuses = [admin.post(path, data={"code": "000000", "password": "bardzo-tajne"}).status_code for _ in range(limit + 1)]
    assert 429 not in statuses[: limit - 1] and statuses[-1] == 429
    assert admin.app.state.panel.db.fetchone("SELECT totp_secret FROM users WHERE email = 'admin@example.com'")["totp_secret"]


# --- terminale i MCP po odebraniu dostępu ------------------------------------------------------------------------


def test_terminal_websocket_respects_forced_2fa(admin):
    panel = admin.app.state.panel
    node = panel.db.insert("nodes", name="n", transport="direct", api_url="http://127.0.0.1:1", status="paired")
    bob = _as(admin, _user(panel, "bob@example.com", Permission.ALLOW_CONTAINER_TERMINAL))
    panel.db.set_setting("require_2fa", True)
    with pytest.raises(WebSocketDisconnect) as closed, bob.websocket_connect(f"/nodes/{node}/containers/abc/terminal/ws"):
        pass
    assert closed.value.code in (1008, 4401, 4403)


def test_open_terminal_ends_when_the_account_loses_access(admin, monkeypatch):
    from deployra_panel import deps

    panel = admin.app.state.panel
    monkeypatch.setattr(deps, "WS_CHECK_SECONDS", 0.01)
    sid, _ = panel.sessions.create(_user(panel, "bob@example.com", Permission.ALLOW_CONTAINER_TERMINAL), "127.0.0.1", "pytest")
    socket = type("Socket", (), {"cookies": {SESSION_COOKIE: sid}})()

    async def run():
        watch = asyncio.ensure_future(deps.ws_still_allowed(socket, panel, lambda user: True))
        await asyncio.sleep(0.1)
        assert not watch.done()
        panel.sessions.destroy(sid)
        await asyncio.wait_for(watch, 3)

    asyncio.run(run())


def test_revoked_token_stops_an_open_mcp_session(admin):
    from deployra_panel.routes import mcp

    panel = admin.app.state.panel
    me = panel.db.fetchone("SELECT id FROM users WHERE email = 'admin@example.com'")["id"]
    raw, row = tokens.create_token(panel, "Klient", me)
    request = type("Request", (), {"headers": {"Authorization": f"Bearer {raw}"}, "query_params": {}})()
    current = mcp._recheck(request, panel, {})
    assert current()
    mcp._sse_sessions["test"] = (asyncio.Queue(), current)
    tokens.delete_token(panel, row["id"])
    client = TestClient(admin.app)
    assert client.post("/mcp/messages?session_id=test", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}).status_code == 401
    assert "test" not in mcp._sse_sessions


# --- menedżer użytkowników nie zdobędzie cudzych uprawnień ----------------------------------------------------------


def test_user_manager_cannot_take_over_a_stronger_account(admin):
    panel = admin.app.state.panel
    boss = _as(admin, _user(panel, "szef@example.com", Permission.ALLOW_MODIFYING_USERS, Permission.ALLOW_DELETING_USERS))
    strong = _user(panel, "tech@example.com", Permission.ALLOW_CONTAINER_TERMINAL)
    weak = _user(panel, "ola@example.com")
    before = panel.db.get("users", strong)["password_hash"]
    change = {"email": "tech@example.com", "name": "x", "password": "nowe-haslo-99", "password_repeat": "nowe-haslo-99"}
    assert boss.post("/settings/users/save", data={"id": strong, **change}).status_code == 403
    assert boss.post(f"/settings/users/{strong}/delete").status_code == 403
    assert panel.db.get("users", strong)["password_hash"] == before
    assert boss.post("/settings/users/save", data={"id": weak, **change, "email": "ola@example.com"}).status_code == 204
    assert boss.post(f"/settings/users/{weak}/delete").status_code == 204


def test_user_manager_cannot_grant_what_he_lacks(admin):
    panel = admin.app.state.panel
    node = panel.db.insert("nodes", name="n", transport="direct", api_url="http://127.0.0.1:1", status="paired")
    boss_id = _user(panel, "szef@example.com", Permission.ALLOW_MODIFYING_USERS, Permission.ALLOW_SEEKING_CONTAINER)
    boss, ola = _as(admin, boss_id), _user(panel, "ola@example.com", scoped=1)
    form = {"kind": "container", "node_id": node, "container": "baza"}
    for target in (ola, boss_id):  # konsola to dostęp do kontenera, także gdy nadaje ją sobie
        assert boss.post(f"/settings/users/{target}/servers", data={**form, "perm_C": "1"}).status_code == 400
    assert boss.post(f"/settings/users/{ola}/servers", data={**form, "perm_L": "1"}).status_code == 204
    grant = panel.db.fetchone("SELECT * FROM grants WHERE user_id = ?", [ola])
    assert boss.post(f"/settings/users/{ola}/servers/{grant['id']}", data={"perm_L": "1", "perm_C": "1"}).status_code == 400
    assert panel.db.get("grants", grant["id"])["perms"] == access.LOGS
    assert admin.post(f"/settings/users/{ola}/servers/{grant['id']}", data={"perm_L": "1", "perm_C": "1"}).status_code == 200
    # przypisanie z konsolą też czyni konto silniejszym: zmiana jego hasła dałaby dostęp do tej konsoli
    change = {"id": ola, "email": "ola@example.com", "name": "x", "password": "nowe-haslo-99", "password_repeat": "nowe-haslo-99"}
    assert boss.post("/settings/users/save", data=change).status_code == 403


def test_deleted_account_and_factory_reset_leave_nothing(admin):
    panel = admin.app.state.panel
    ola = _user(panel, "ola@example.com", Permission.ALLOW_MCP)
    tokens.create_token(panel, "Klient", ola)
    panel.db.insert("grants", user_id=ola, kind="app", app_id=1, perms="L", created_at="x")
    panel.db.insert("forward_sessions", id="s", acl_id=1, user_id=ola, host="a.example.com", created_at=1, expires_at=9e9)
    assert admin.post(f"/settings/users/{ola}/delete").status_code == 204
    for table in ("api_tokens", "grants", "forward_sessions"):
        assert panel.db.scalar(f"SELECT COUNT(*) FROM {table} WHERE user_id = ?", [ola]) == 0, table
    tokens.create_token(panel, "Drugi", 1)
    version = panel.db.scalar("SELECT MAX(version) FROM schema_version")
    assert admin.post("/settings/risky/reset").status_code in (200, 204)
    left = {t: n for t in panel.db.tables() if (n := panel.db.scalar(f"SELECT COUNT(*) FROM {t}"))}
    assert left == {"audit_log": 1}  # sam wpis o resecie
    assert panel.db.scalar("SELECT MAX(version) FROM schema_version") == version


# --- compose: zmienne nie omijają kontroli dostępu do hosta --------------------------------------------------------


def test_scoped_user_cannot_point_a_mount_at_the_host_with_a_variable(admin):
    panel = admin.app.state.panel
    node = panel.db.insert("nodes", name="n", transport="direct", api_url="http://127.0.0.1:1", status="paired")
    spec = AppSpec(slug="blog", container_port=80, source=AppSource(kind="compose", compose="services:\n  web:\n    image: x\n    volumes: ['${KATALOG:-./dane}:/dane']\n"))
    app = deploy.create_app_row(panel, "Blog", node, spec, {})
    ola = _user(panel, "ola@example.com", scoped=1)
    grant = access.add(panel, ola, "app", access.ENV + access.LOGS, app_id=app)
    client = _as(admin, ola)
    assert client.post(f"/servers/{grant}/env", data={"env": "KATALOG=/"}).status_code == 400
    assert client.post(f"/servers/{grant}/env", data={"env": "KATALOG=./inne"}).status_code == 204
    assert deploy.load(panel, panel.db.get("apps", app))[0].env == {"KATALOG": "./inne"}


def test_guest_compose_cannot_hide_node_variables():
    text = 'services:\n  a:\n    image: x\n    ports: ["80:80"]\n    environment: ["X=${\\x44EPLOYRA_TOKEN}"]\n'
    with pytest.raises(ValueError, match="DEPLOYRA_"):
        guest.build(text, {}, 80, None, set(), trusted=False)


# --- wartości z kontenera i z adresu nie są kodem na stronie panelu -------------------------------------------------


def test_container_name_from_the_address_is_checked(admin):
    panel = admin.app.state.panel
    node = panel.db.insert("nodes", name="n", transport="direct", api_url="http://127.0.0.1:1", status="paired")
    assert admin.get(f"/nodes/{node}/containers/$%7Balert(1)%7D/terminal").status_code == 404
    page = admin.get(f"/nodes/{node}/containers/app-blog.1/terminal", headers={"HX-Request": ""})
    assert page.status_code == 200 and f'+ "/nodes/{node}/containers/app-blog.1/terminal/ws" +' in page.text


def test_backup_file_from_somewhere_else_is_refused(admin):
    panel = admin.app.state.panel
    site = panel.db.insert("sites", kind="proxy", domains=["a.example.com"], enabled=1, target={}, created_at="x")
    for body in (b"[]", b'{"deployra": 1}', b'{"deployra": 1, "tables": {"sites": [{"nie_ma_takiej": 1}]}}'):
        assert admin.post("/settings/backup/import", files={"file": ("k.json", body)}).status_code == 400
    assert panel.db.get("sites", site)  # transakcja cofnięta
