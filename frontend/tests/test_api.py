"""API /api/v1: token robi tylko to, co mu pozwolono, tylko w swoich aplikacjach i nigdy więcej niż jego właściciel."""

import re
import time

import pytest
from fastapi.testclient import TestClient
from test_databases import add_app, add_node

from deployra_panel.permissions import Permission
from deployra_panel.services import deploy, tokens


@pytest.fixture
def world(admin, panel, monkeypatch):
    node = add_node(panel)
    apps = {slug: add_app(panel, node, slug=slug) for slug in ("blog", "sklep")}
    ran = []

    async def run(panel, job, app_id):
        ran.append(app_id)
        job.log("sekretna-linia-z-logu")
        if panel.db.setting("zepsute"):
            raise RuntimeError("nie wyszło")

    monkeypatch.setattr(deploy, "run", run)
    script = TestClient(admin.app, follow_redirects=False)

    def token(user_id=1, **kwargs):
        raw, _ = tokens.create_token(panel, "CI", user_id, **{"scopes": ["deploy"], "app_ids": [apps["blog"]], **kwargs})
        return {"Authorization": f"Bearer {raw}"}

    return script, token, apps, ran


def test_deploy_only_chosen_app(world, panel):
    script, token, apps, ran = world
    auth = token()
    done = script.post("/api/v1/apps/blog/deploy?wait=10", headers=auth)
    assert done.status_code == 200 and done.json()["status"] == "ok" and ran == [apps["blog"]]
    job = script.get(done.json()["url"], headers=auth).json()
    assert job["done"] and "log" not in job  # log dopiero z prawem do logów
    for method, path, status in (("post", "/apps/sklep/deploy", 404), ("post", f"/apps/{apps['sklep']}/deploy", 404), ("post", "/apps/blog/stop", 403),
                                 ("get", "/apps", 403), ("get", "/apps/blog", 403), ("get", "/apps/blog/logs", 403), ("get", "/nodes", 403), ("get", "/jobs/nie-ma", 404)):  # fmt: skip
        response = getattr(script, method)("/api/v1" + path, headers=auth)
        assert response.status_code == status and set(response.json()) == {"error"}, path
    assert ran == [apps["blog"]] and script.get("/api/v1", headers=auth).json() == {"token": "CI", "scopes": ["deploy"], "apps": ["blog"], "project": None}
    other = script.post("/api/v1/apps/sklep/deploy?wait=10", headers=token(app_ids=None)).json()["job"]
    assert script.get(f"/api/v1/jobs/{other}", headers=auth).status_code == 404  # cudze zadanie
    assert "sekretna" in str(script.get(f"/api/v1/jobs/{other}", headers=token(app_ids=None, scopes=["read", "logs"])).json()["log"])
    assert panel.db.fetchone("SELECT * FROM audit_log WHERE path = '/api/v1/apps/blog/deploy'")["action"] == "token"


def test_failed_deploy_is_reported(world, panel):
    script, token, *_ = world
    panel.db.set_setting("zepsute", True)
    result = script.post("/api/v1/apps/blog/deploy?wait=10", headers=token()).json()
    assert result["status"] == "error" and "nie wyszło" in result["error"]


def test_read_scope(world):
    script, token, *_ = world
    assert [a["slug"] for a in script.get("/api/v1/apps", headers=token(scopes=["read"])).json()["apps"]] == ["blog"]
    everything = token(scopes=["read"], app_ids=None)
    assert len(script.get("/api/v1/apps", headers=everything).json()["apps"]) == 2 and script.get("/api/v1/nodes", headers=everything).json()["nodes"]
    assert script.get("/api/v1/apps", headers=token(scopes=["read"], app_ids=[])).json()["apps"] == []


def test_bad_tokens_and_sessions(world, admin, panel):
    script, token, *_ = world
    good = token()
    raw = good["Authorization"].split()[1]
    mcp = tokens.create_token(panel, "AI", 1)[0]
    for headers in ({}, {"Authorization": "Bearer x"}, {"Authorization": raw}, {"Authorization": f"Basic {raw}"}, {"Authorization": f"Bearer {mcp}"}):
        response = script.post("/api/v1/apps/blog/deploy", headers=headers)
        assert response.status_code == 401 and response.headers["www-authenticate"] == "Bearer", headers
    assert admin.post("/api/v1/apps/blog/deploy").status_code == 401  # zalogowana przeglądarka nic tędy nie zrobi
    assert script.post(f"/api/v1/apps/blog/deploy?token={raw}").status_code == 401
    assert script.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers=good).status_code in (303, 401, 403)
    assert script.get("/apps", headers=good).status_code == 303
    panel.db.execute("UPDATE api_tokens SET expires_at = ?", [time.time() - 1])
    assert script.get("/api/v1", headers=good).status_code == 401


def test_token_never_exceeds_its_owner(world, panel):
    script, token, *_ = world
    perms = Permission.ALLOW_MCP.value + Permission.ALLOW_DEPLOYMENT.value
    user_id = panel.db.insert("users", email="ci@example.com", password_hash="x", permissions=perms, created_at="x")
    auth = token(user_id, scopes=["deploy", "logs", "power"])
    assert script.post("/api/v1/apps/blog/deploy?wait=10", headers=auth).status_code == 200
    assert script.get("/api/v1/apps/blog/logs", headers=auth).status_code == 403 and script.post("/api/v1/apps/blog/stop", headers=auth).status_code == 403
    panel.db.update("users", user_id, permissions=Permission.ALLOW_MCP.value)
    assert script.post("/api/v1/apps/blog/deploy", headers=auth).status_code == 403
    panel.db.update("users", user_id, permissions=perms, scoped=1)
    assert script.post("/api/v1/apps/blog/deploy", headers=auth).status_code == 401


def test_settings_page(world, admin, panel):
    apps = world[2]
    form = {"name": "Akcje", "days": "30", "which": "some", "scopes": ["deploy", "zmyślone"], "app_ids": [str(apps["blog"]), "999"]}
    assert admin.post("/settings/api/tokens", data={**form, "scopes": []}).status_code == 400
    assert admin.post("/settings/api/tokens", data={**form, "app_ids": []}).status_code == 400
    assert admin.post("/settings/api/tokens", data=form).status_code == 204
    row = panel.db.fetchone("SELECT * FROM api_tokens")
    assert row["scopes"] == "deploy" and row["app_ids"] == [apps["blog"]] and row["expires_at"]
    page = admin.get("/settings/api", headers={"HX-Request": ""}).text
    raw = re.search(r"dpl_api_[\w-]{30,}", page).group(0)
    assert raw not in admin.get("/settings/api", headers={"HX-Request": ""}).text and raw not in str(row)  # widać go raz
    assert "Akcje" in page and "Akcje" not in admin.get("/settings/mcp", headers={"HX-Request": ""}).text
    assert admin.post(f"/settings/mcp/tokens/{row['id']}/delete").status_code == 204 and not panel.db.fetchall("SELECT id FROM api_tokens")
