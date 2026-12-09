import re

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from test_resources import job_of, make_app, nodes, wait_job  # noqa: F401 — fixture `nodes`

from deployra_panel.permissions import Permission, parse


@pytest.fixture
def scoped(admin, nodes):
    """Konto „tylko przypisane serwery” z aplikacją web (zasilanie + logi) i kontenerem minecraft (zasilanie)."""
    panel = admin.app.state.panel
    app = make_app(admin, nodes)
    containers = [{"id": "a1", "name": "app-web", "state": "running", "status": "Up"}, {"id": "b2", "name": "minecraft", "state": "exited"}]
    original_get = nodes[1].get

    async def get(path, **kwargs):
        if path.startswith("/api/containers") and "adopt" not in path:
            return containers
        return await original_get(path, **kwargs)

    nodes[1].get = get
    response = admin.post("/settings/users/save", data={"email": "gracz@example.com", "password": "haslo-gracza-1", "scoped": "1",
                                                        "perm_FULL_ACCESS": "1"})  # fmt: skip
    assert response.status_code == 204
    user = panel.db.fetchone("SELECT * FROM users WHERE email = 'gracz@example.com'")
    assert user["scoped"] == 1 and Permission.FULL_ACCESS not in parse(user["permissions"])
    assert admin.post(f"/settings/users/{user['id']}/servers", data={"kind": "app", "app_id": app["id"], "perm_P": "1", "perm_L": "1"}).status_code == 204
    assert admin.post(f"/settings/users/{user['id']}/servers", data={"kind": "container", "node_id": "1", "container": "minecraft",
                                                                      "perm_P": "1", "perm_F": "1"}).status_code == 204  # fmt: skip
    grants = panel.db.fetchall("SELECT * FROM grants WHERE user_id = ? ORDER BY id", [user["id"]])
    assert [g["perms"] for g in grants] == ["PL", "P"]  # pliki nie mają sensu dla gołego kontenera

    client = TestClient(admin.app, follow_redirects=False)
    login = client.post("/login", data={"email": "gracz@example.com", "password": "haslo-gracza-1"}, headers={"HX-Request": "true"})
    assert login.status_code == 204
    csrf = re.search(r'name="csrf-token" content="([^"]+)"', client.get("/servers").text).group(1)
    client.headers.update({"X-CSRF-Token": csrf, "HX-Request": "true"})
    return client, grants, app


def test_scoped_user_sees_only_assigned(scoped, nodes):
    client, grants, app = scoped
    for path in ("/", "/apps", f"/apps/{app['id']}", "/nodes/1/containers", "/settings", "/settings/users", "/proxy", "/jobs"):
        response = client.get(path, headers={"HX-Request": ""})
        assert response.status_code in (302, 303) and response.headers["location"] == "/servers", path
    assert client.post("/settings", data={"base_domain": "x.pl"}).status_code == 403
    assert client.post(f"/apps/{app['id']}/deploy").status_code == 403
    notifications = client.get("/notifications")  # htmx: przekierowanie nagłówkiem
    assert notifications.headers.get("HX-Redirect") == "/servers" or notifications.headers.get("location") == "/servers"

    page = client.get("/servers", headers={"HX-Request": ""}).text
    assert "Web" in page and "minecraft" in page and "/settings" not in page.split("<main")[0].split("sidebar")[1]
    detail = client.get(f"/servers/{grants[0]['id']}", headers={"HX-Request": ""}).text
    assert "power/stop" in detail and "logs/stream" in detail and "/console" not in detail and "/deploy" not in detail


def test_scoped_actions_follow_permissions(scoped, nodes, admin):
    client, grants, app = scoped
    web, minecraft = grants
    assert client.post(f"/servers/{web['id']}/power/stop").status_code == 200
    assert ("POST", "/api/containers/app-web/action/stop", None) in nodes[1].calls
    assert client.post(f"/servers/{minecraft['id']}/power/start").status_code == 200
    assert ("POST", "/api/containers/minecraft/action/start", None) in nodes[1].calls
    assert client.post(f"/servers/{web['id']}/power/rm -rf").status_code in (400, 404)
    assert client.post(f"/servers/{web['id']}/deploy").status_code == 403  # bez wdrażania
    assert client.post(f"/servers/{web['id']}/env", data={"env": "A=1"}).status_code == 403
    assert client.get(f"/servers/{minecraft['id']}/console").status_code == 403

    # cudze przypisanie = jak nieistniejące
    other = admin.app.state.panel.db.insert("grants", user_id=1, kind="container", node_id=1, container="tajny", perms="PLC")
    assert client.get(f"/servers/{other}", headers={"HX-Request": ""}).status_code == 404
    assert client.post(f"/servers/{other}/power/stop").status_code == 404

    # konsola przez WebSocket: bez uprawnienia odmowa, terminal węzła zamknięty dla takiego konta
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(f"/servers/{web['id']}/console/ws") as ws:
            ws.receive_text()
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/nodes/1/containers/app-web/terminal/ws") as ws:
            ws.receive_text()


def test_deploy_and_env_with_permissions(scoped, nodes, admin):
    client, grants, app = scoped
    panel = admin.app.state.panel
    panel.db.update("grants", grants[0]["id"], perms="PLDE")
    response = client.post(f"/servers/{grants[0]['id']}/env", data={"env": "TZ=Europe/Warsaw\nWORKERS=2", "deploy": "1"})
    assert response.status_code == 204
    job_id = panel.db.get("apps", app["id"])["last_job"]
    wait_job(panel, job_id)
    from deployra_panel.services import deploy

    assert deploy.load(panel, panel.db.get("apps", app["id"]))[0].env == {"TZ": "Europe/Warsaw", "WORKERS": "2"}
    deploys = [c for c in nodes[1].calls if c[0] == "JOB" and c[1] == "/api/apps/deploy"]
    assert deploys[-1][2]["env"] == {"TZ": "Europe/Warsaw", "WORKERS": "2"}
    assert client.post(f"/servers/{grants[0]['id']}/deploy").status_code == 204

    # usunięcie aplikacji kasuje przypisanie
    assert admin.post(f"/apps/{app['id']}/remove").status_code == 204
    wait_job(panel, panel.jobs.list()[0].id)
    assert not panel.db.fetchall("SELECT * FROM grants WHERE kind = 'app' AND app_id = ?", [app["id"]])


def test_scoped_file_manager_only_in_own_container(scoped, nodes, admin):
    client, grants, app = scoped
    web, minecraft = grants
    assert client.get(f"/servers/{web['id']}/files", headers={"HX-Request": ""}).status_code == 403  # bez uprawnienia „pliki”
    admin.app.state.panel.db.update("grants", web["id"], perms="PLF")
    seen = []
    previous = nodes[1].get

    async def get(path, **kwargs):
        bare = path.split("?")[0]
        seen.append((bare, kwargs.get("params")))
        if bare == "/api/containers/a1":
            return {"Name": "/app-web", "Config": {}}
        if bare == "/api/containers/a1/files":
            return {"path": kwargs["params"]["path"], "items": [{"name": "index.php", "path": "/app/index.php", "is_dir": False, "size": 12}]}
        if bare == "/api/containers/a1/files/read":
            return {"content": "<?php echo 1;", "size": 12}
        return await previous(path, **kwargs)

    nodes[1].get = get
    page = client.get(f"/servers/{web['id']}/files?path=/app", headers={"HX-Request": ""})
    assert page.status_code == 200, (seen, page.text[-300:])
    assert "index.php" in page.text and f"/servers/{web['id']}/files/" in page.text and "/nodes/1/containers" not in page.text
    assert ("/api/containers/a1/files", {"path": "/app"}) in seen  # kontener aplikacji (app-web), nie żaden inny
    assert client.get(f"/servers/{web['id']}/files/read?path=/app/index.php").json()["content"] == "<?php echo 1;"
    assert client.post(f"/servers/{web['id']}/files/mkdir", data={"name": "nowy", "dir_path": "/app"}).status_code in (200, 204)
    assert any(str(c[1]).split("?")[0] == "/api/containers/a1/files/mkdir" for c in nodes[1].calls), nodes[1].calls[-3:]
    assert client.post(f"/servers/{web['id']}/files/chmod", data={}).status_code == 404
    assert client.get(f"/servers/{minecraft['id']}/files", headers={"HX-Request": ""}).status_code == 403  # goły kontener: bez plików
    detail = client.get(f"/servers/{web['id']}", headers={"HX-Request": ""}).text
    assert f"/servers/{web['id']}/files" in detail


def test_panel_pages_are_never_cached_by_intermediaries(admin):
    """Strona zalogowanej osoby ani odpowiedź z ciasteczkiem sesji nie może trafić do cache pośrednika (CDN, proxy)."""
    for path in ("/", "/login", "/settings"):
        response = admin.get(path, headers={"HX-Request": ""})
        assert "no-store" in response.headers.get("cache-control", ""), path
        assert "cookie" in response.headers.get("vary", "").lower(), path
    static = admin.get("/static/css/cosmos.css")
    assert "no-store" not in static.headers.get("cache-control", "")


def test_other_peoples_credentials_are_not_offered_to_password_managers(admin):
    """Formularz cudzego konta i dane usług zewnętrznych nie mogą wyglądać jak login do panelu — inaczej przeglądarka
    zapisze je dla tej strony i później podstawi przy logowaniu (zalogowanie na cudze konto)."""
    page = admin.get("/settings/users", headers={"HX-Request": ""}).text
    new_form = page.split('name="id" value=""')[1].split("</form>")[0]
    assert 'autocomplete="username"' not in new_form and 'autocomplete="off"' in new_form
    for path in ("/settings/backup", "/settings/registries"):
        html = admin.get(path, headers={"HX-Request": ""}).text
        assert 'autocomplete="username"' not in html and 'autocomplete="current-password"' not in html, path


def test_stale_csrf_is_marked_and_fresh_token_is_available(admin):
    """Karta sprzed ponownego logowania: odrzucenie ma znacznik X-CSRF-Failed, a /session/token daje aktualny token."""
    bad = admin.post("/settings", data={"base_domain": "x.pl"}, headers={"X-CSRF-Token": "stary"})
    assert bad.status_code == 403 and bad.headers.get("X-CSRF-Failed") == "1"
    data = admin.get("/session/token").json()
    assert data["user"] and data["csrf"] and data["csrf"] in admin.get("/", headers={"HX-Request": ""}).text
    assert "no-store" in admin.get("/session/token").headers["cache-control"]


def test_login_does_not_wait_for_new_ip_alert(admin, monkeypatch):
    """Alert „logowanie z nowego adresu” idzie w tle — wolny kanał powiadomień nie trzyma logowania."""
    import asyncio
    import time

    from deployra_panel.services import alerts, audit

    async def slow(*_a, **_k):
        await asyncio.sleep(3)
        return True

    monkeypatch.setattr(alerts, "event", slow)
    monkeypatch.setattr(audit, "had_logins", lambda *a: True)
    monkeypatch.setattr(audit, "known_ip", lambda *a: False)
    started = time.time()
    fresh = TestClient(admin.app, follow_redirects=False)
    response = fresh.post("/login", data={"email": "admin@example.com", "password": "bardzo-tajne"}, headers={"HX-Request": "true"})
    assert response.status_code == 204, response.text
    assert time.time() - started < 2.5
