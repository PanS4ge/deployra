"""Zmiany przez `/api/v1`: aplikacje, zmienne, wersje, godziny, kopie, projekty, stacki, proxy i granice tokenu."""

import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from test_databases import add_app, add_node

from deployra_common.client import RemoteError
from deployra_panel.permissions import Permission, encode
from deployra_panel.services import deploy, mcp_hosting, projects, proxy_state, relay, stack_rows, tokens, volume_backups

ALL = list(tokens.SCOPES)
COMPOSE = "services:\n  web:\n    image: nginx:1\n    ports: ['20080:80']\n"


class Node:
    """Węzeł z jednym stackiem; zapisuje, co mu zlecono."""

    def __init__(self):
        self.calls = []
        self.stacks = {"monitoring": {"name": "monitoring", "compose": COMPOSE, "env": {"HASLO": "tajne"}}}

    async def get(self, path, **_):
        name = path.split("?")[0].removeprefix("/api/stacks/")
        if path.startswith("/api/stacks?"):
            return list(self.stacks.values())
        if path.startswith("/api/stacks/"):
            if name not in self.stacks:
                raise RemoteError(404, "nie ma")
            return self.stacks[name]
        if path.startswith("/api/containers/"):
            return {"lines": ["2026-12-30T18:04:11.1Z linia"]}
        if path.startswith("/api/containers"):
            return [{"id": "c1", "name": "monitoring-web-1", "stack": "monitoring", "service": "web", "state": "running"}]
        return {"ports": []}

    async def _job(self, method, path, body=None):
        self.calls.append((method, path, body))
        return {"job": {"id": "zdalne"}}

    async def post(self, path, json=None, **_):
        return await self._job("POST", path, json)

    async def put(self, path, json=None, **_):
        return await self._job("PUT", path, json)

    async def delete(self, path, **_):
        return await self._job("DELETE", path)


@pytest.fixture
def api(admin, panel, monkeypatch):
    node_id = add_node(panel, "dom")
    panel.db.update("nodes", node_id, info={"version": "6.0.0", "port_pool": [20000, 20100]})
    apps = {slug: add_app(panel, node_id, {"TAJNE": "wartosc"}, slug) for slug in ("blog", "sklep")}
    for app_id in apps.values():
        panel.db.update("apps", app_id, status="running")
    node, ran, script = Node(), [], TestClient(admin.app, follow_redirects=False)

    async def run(_panel, job, app_id, **_):
        ran.append(app_id)

    async def follow(client, job_id, job, prefix=""):
        return {"result": {}}

    monkeypatch.setattr(deploy, "run", run)
    monkeypatch.setattr(relay, "follow_remote_job", follow)
    monkeypatch.setattr(panel, "node_client", lambda _node: node)

    def call(method, path, body=None, scopes=ALL, user=1, status=200, **limits):
        raw, row = tokens.create_token(panel, "CI", user, scopes=scopes, **limits)
        response = script.request(method, f"/api/v1{path}", json=body, headers={"Authorization": f"Bearer {raw}"})
        assert response.status_code == status, (method, path, response.status_code, response.text)
        return response.json()

    return SimpleNamespace(call=call, panel=panel, apps=apps, node=node, ran=ran, script=script)


def spec_of(api, slug):
    return deploy.load(api.panel, api.panel.db.get("apps", slug, key="slug"))[0]


# --- aplikacje i zmienne ---------------------------------------------------------------------------------


def test_create_check_change_and_delete(api, monkeypatch):
    new = {"name": "Nowa", "kind": "image", "node": "dom", "image": "nginx:1.27", "container_port": 80, "env": {"A": "1"}, "volumes": ["nowa-dane:/data"], "memory_mb": 256}
    plan = api.call("POST", "/apps?dry_run=true", new)
    assert plan["valid"] and plan["slug"] == "nowa" and not api.panel.db.get("apps", "nowa", key="slug")
    made = api.call("POST", "/apps?wait=5", new)
    assert made["app"]["slug"] == "nowa" and made["status"] == "ok" and api.ran == [made["app"]["id"]]
    shown = api.call("GET", "/apps/nowa")["config"]
    assert shown["image"] == "nginx:1.27" and shown["volumes"] == ["nowa-dane:/data"] and shown["env_keys"] == ["A"] and shown["memory_mb"] == 256
    api.call("PATCH", "/apps/nowa?wait=5", {"image": "nginx:1.28", "memory_mb": 512})
    spec = spec_of(api, "nowa")
    assert spec.source.image == "nginx:1.28" and spec.memory_mb == 512 and spec.env == {"A": "1"} and len(api.ran) == 2
    assert api.call("PATCH", "/apps/nowa", {"name": "Inna", "deploy": True})["job"] is None and len(api.ran) == 2  # sama nazwa: bez restartu

    removed = []

    async def remove(_panel, job, app_id, delete_data):
        removed.append((app_id, delete_data))

    monkeypatch.setattr(deploy, "remove", remove)
    assert api.call("DELETE", "/apps/nowa?wait=5")["status"] == "ok" and removed == [(made["app"]["id"], False)]


@pytest.mark.parametrize("body,status", [
    ({"name": "X", "kind": "image", "node": "dom", "obraz": "nginx"}, 422), ({"kind": "image", "node": "dom"}, 422), ({"name": "X", "kind": "vm", "node": "dom"}, 422),
    ({"name": "X", "kind": "image", "node": "nie-ma", "image": "nginx"}, 404), ({"name": "X", "kind": "runtime", "node": "dom", "runtime": "cobol"}, 400),
    ({"name": "X", "kind": "image", "node": "dom"}, 400), ({"name": "blog", "kind": "image", "node": "dom", "image": "nginx"}, 400),
    ({"name": "X", "kind": "image", "node": "dom", "image": "nginx", "env": {"zła nazwa": "1"}}, 400),
])  # fmt: skip
def test_bad_app_is_refused_with_a_reason(api, body, status):
    before = api.panel.db.scalar("SELECT COUNT(*) FROM apps")
    assert api.call("POST", "/apps", body, status=status)["error"]
    assert api.panel.db.scalar("SELECT COUNT(*) FROM apps") == before and not api.ran


def test_variables(api):
    assert api.call("GET", "/apps/blog/env")["env"] == {"TAJNE": "wartosc"}
    assert "wartosc" not in json.dumps(api.call("GET", "/apps/blog", scopes=["read"]))
    api.call("GET", "/apps/blog/env", scopes=["read", "manage"], status=403)
    api.call("PATCH", "/apps/blog/env?wait=5", {"set": {"B": "2"}, "unset": ["TAJNE"]})
    assert spec_of(api, "blog").env == {"B": "2"} and api.ran == [api.apps["blog"]]
    assert api.call("PATCH", "/apps/blog/env", {"set": {"B": "2"}})["job"] is None and len(api.ran) == 1  # nic nowego
    api.call("PUT", "/apps/blog/env", {"env": {"C": "3"}, "deploy": False})
    assert spec_of(api, "blog").env == {"C": "3"} and len(api.ran) == 1
    api.call("PATCH", "/apps/blog/env", {"set": {"1zle": "x"}}, status=400)


def test_running_job_and_silent_node_block_changes(api, monkeypatch):
    busy = SimpleNamespace(id="abc", kind="deploy", done=False)
    monkeypatch.setattr(api.panel.jobs, "get", lambda job_id: busy)
    api.panel.db.update("apps", api.apps["blog"], last_job="abc")
    for method, path, body in (("POST", "/apps/blog/deploy", None), ("PATCH", "/apps/blog", {"image": "x"}), ("DELETE", "/apps/blog", None)):
        assert api.call(method, path, body, status=409)["job"] == "abc"
    monkeypatch.undo()
    api.panel.db.execute("UPDATE nodes SET status = 'pending'")
    api.panel.db.update("apps", api.apps["blog"], last_job=None)
    api.call("PATCH", "/apps/blog", {"image": "nginx:9"}, status=409)
    assert spec_of(api, "blog").source.image == "wordpress:6"  # nic nie zapisane


# --- granice tokenu ------------------------------------------------------------------------------------------


def test_limited_token_stays_inside(api):
    only = {"app_ids": [api.apps["blog"]]}
    for method, path, body, status in (
        ("GET", "/apps/sklep", None, 404), ("GET", "/apps/sklep/env", None, 404), ("PATCH", "/apps/sklep", {"image": "x"}, 404), ("DELETE", "/apps/sklep", None, 404),
        ("POST", "/apps", {"name": "Y", "kind": "image", "node": "dom", "image": "nginx"}, 403), ("GET", "/nodes/dom", None, 403), ("GET", "/proxy-hosts", None, 403),
        ("POST", "/projects", {"name": "P"}, 403), ("GET", "/stacks/dom/monitoring", None, 404), ("PUT", "/stacks/dom/nowy", {"compose": COMPOSE}, 404),
        ("PATCH", "/apps/blog", {"project": None}, 403), ("PATCH", "/apps/blog", {"volumes": ["/:/host"]}, 403), ("PATCH", "/apps/blog", {"volumes": ["/var/run/docker.sock:/s"]}, 403),
        ("PATCH", "/apps/blog", {"volumes": ["sklep-dane:/x"]}, 403),
    ):  # fmt: skip
        assert api.call(method, path, body, status=status, **only)["error"]
    assert api.call("GET", "/stacks", **only)["stacks"] == [] and api.call("GET", "/projects", **only)["projects"] == [] and not api.ran and not api.node.calls
    api.call("PATCH", "/apps/blog", {"volumes": ["blog-dane:/x"], "deploy": False}, **only)
    assert spec_of(api, "blog").volumes[0].source == "blog-dane"


def test_limited_token_cannot_reach_out_through_compose(api):
    outside = "services: {web: {image: nginx, volumes: ['dane:/x']}}\nvolumes: {dane: {external: true, name: sklep-dane}}\n"
    shop = projects.save(api.panel, None, "Sklep")
    api.call("POST", "/apps", {"name": "Zly", "kind": "compose", "node": "dom", "compose": outside, "container_port": 80, "expose_service": "web"}, project_id=shop, status=403)
    host = "services: {web: {image: nginx, volumes: ['/:/host']}}\n"
    api.call("POST", "/apps", {"name": "Zly", "kind": "compose", "node": "dom", "compose": host, "container_port": 80, "expose_service": "web"}, project_id=shop, status=400)
    assert not api.panel.db.get("apps", "zly", key="slug")


def test_domain_of_another_app_is_not_taken_over(api):
    site = api.panel.db.insert("sites", kind="proxy", domains=["sklep.example.com"], target={}, enabled=1, app_id=api.apps["sklep"], created_at="x")
    for body in ({"domains": ["Sklep.example.com"]},):
        assert str(site) in api.call("PATCH", "/apps/blog", body, status=409)["error"]
    api.call("POST", "/apps", {"name": "Y", "kind": "image", "node": "dom", "image": "nginx", "container_port": 80, "domains": ["sklep.example.com"]}, status=409)
    api.call("PATCH", "/apps/sklep", {"domains": ["sklep.example.com"], "deploy": False})  # własna


def test_project_token_follows_the_project(api):
    shop = projects.save(api.panel, None, "Sklep")
    projects.assign(api.panel, "app", api.apps["blog"], shop)
    mine = {"project_id": shop}
    assert api.call("GET", "", **mine)["project"] == "Sklep" and [a["slug"] for a in api.call("GET", "/apps", **mine)["apps"]] == ["blog"]
    projects.assign(api.panel, "app", api.apps["sklep"], shop)
    assert len(api.call("GET", "/apps", **mine)["apps"]) == 2
    made = api.call("POST", "/apps?wait=5", {"name": "Trzecia", "kind": "image", "node": "dom", "image": "nginx", "container_port": 80}, **mine)
    assert made["app"]["project"] == "Sklep"
    other = projects.save(api.panel, None, "Inny")
    api.call("POST", "/apps", {"name": "Z", "kind": "image", "node": "dom", "image": "nginx", "project": other}, status=404, **mine)
    api.call("GET", f"/projects/{other}", status=404, **mine)
    api.call("DELETE", "/projects/Sklep", status=403, **mine)
    api.call("GET", "/stacks/dom/monitoring", status=404, **mine)
    projects.assign(api.panel, "stack", stack_rows.ensure(api.panel, 1, "local", "monitoring")["id"], shop)
    assert api.call("GET", "/stacks/dom/monitoring", **mine)["services"][0]["running"] == 1
    projects.delete(api.panel, shop)
    assert api.call("GET", "/apps", **mine)["apps"] == [] and api.call("GET", "/projects", **mine)["projects"] == []


def test_job_is_visible_to_the_token_that_started_it(api):
    made = api.call("POST", "/apps/blog/deploy?wait=5")
    api.call("GET", f"/jobs/{made['job']}", app_ids=[api.apps["sklep"]], status=404)
    assert api.call("GET", f"/jobs/{made['job']}", app_ids=[api.apps["blog"]])["done"]
    assert [j["id"] for j in api.call("GET", "/jobs")["jobs"]] == [made["job"]] and api.call("GET", "/jobs", app_ids=[api.apps["sklep"]])["jobs"] == []


def test_owner_permissions_are_checked(api):
    perms = encode({Permission.ALLOW_MCP, Permission.ALLOW_DEPLOYMENT})
    user = api.panel.db.insert("users", email="ci@example.com", password_hash="x", permissions=perms, created_at="x")
    for method, path, body in (("POST", "/apps", {"name": "Y", "kind": "image", "node": "dom", "image": "nginx"}), ("GET", "/apps/blog/env", None), ("DELETE", "/apps/blog", None),
                               ("POST", "/proxy-hosts", {"domains": ["a.example.com"], "target": "http://10.0.0.1"}), ("GET", "/apps/blog/backups", None),
                               ("POST", "/apps/blog/versions/latest", None), ("POST", "/projects", {"name": "P"}), ("POST", "/stacks/dom/monitoring/stop", None)):  # fmt: skip
        api.call(method, path, body, user=user, status=403)


# --- reszta ----------------------------------------------------------------------------------------------------


def test_unknown_address_is_json(api):
    for method in ("GET", "POST", "DELETE"):
        assert api.call(method, "/apps/blog/wybuchnij", status=404)["error"]


def test_versions(api, monkeypatch):
    spec, _ = deploy.load(api.panel, api.panel.db.get("apps", api.apps["blog"]))
    from deployra_panel.services import app_versions

    for image, digest in (("wordpress:5", "a"), ("wordpress:6", "b")):
        source = spec.source.model_copy(update={"image": image})
        stored = deploy.store(api.panel, spec.model_copy(update={"source": source}), {})
        app_versions.record(api.panel, api.apps["blog"], stored, {"image": image, "digest": f"{image.split(':')[0]}@sha256:{digest * 64}"}, "j")
    found = api.call("GET", "/apps/blog/versions")["versions"]
    assert [v["current"] for v in found] == [True, False]
    api.call("POST", f"/apps/blog/versions/{found[1]['id']}/restore", {"with_settings": True}, scopes=["deploy"], status=403)
    api.call("POST", "/apps/blog/versions/9999/restore", status=404)
    assert api.call("POST", f"/apps/blog/versions/{found[1]['id']}/restore?wait=5")["status"] == "ok" and "wordpress" in spec_of(api, "blog").source.image


def test_hours(api):
    windows = [{"days": [0, 1], "from": "08:00", "to": "18:00"}]
    saved = api.call("PUT", "/apps/blog/hours", {"zone": "Europe/Warsaw", "windows": windows})
    assert saved["hours"] == {"on": True, "zone": "Europe/Warsaw", "windows": windows} and saved["next"]
    for bad in ({"zone": "Mars/Baza", "windows": windows}, {"windows": []}, {"windows": [{"days": [9], "from": "08:00", "to": "09:00"}]}):
        api.call("PUT", "/apps/blog/hours", bad, status=400)
    assert api.call("DELETE", "/apps/blog/hours")["hours"] is None


def test_backups(api, monkeypatch):
    assert api.call("GET", "/apps/blog/backups") == {"app": "blog", "schedule": None, "backups": [], "error": None}
    api.call("POST", "/apps/blog/backups", status=409)
    volume_backups.save(api.panel, api.apps["blog"], "0 3 * * *", 7, False, True)
    ran = []

    async def run(_panel, job, sid):
        ran.append(sid)

    monkeypatch.setattr(volume_backups, "run", run)
    assert api.call("POST", "/apps/blog/backups?wait=5")["status"] == "ok" and len(ran) == 1
    api.call("POST", "/apps/blog/backups/restore", {"name": "../../etc/passwd"}, status=404)
    api.call("GET", "/apps/blog/backups", scopes=["read"], status=403)


def test_projects(api):
    made = api.call("POST", "/projects", {"name": "Sklep", "color": "blue"}, status=201)
    api.call("POST", "/projects", {"name": "Sklep"}, status=400)
    api.call("PATCH", "/apps/blog", {"project": "Sklep"})
    changed = api.call("PATCH", f"/projects/{made['id']}", {"note": "opis"})
    assert changed["note"] == "opis" and changed["name"] == "Sklep" and changed["apps"] == ["blog"]
    api.call("PATCH", "/apps/blog", {"project": None})
    assert api.call("GET", "/projects/Sklep")["apps"] == [] and api.call("POST", "/projects/Sklep/stop?wait=5")["status"] == "ok"
    assert api.call("DELETE", "/projects/Sklep") == {"deleted": "Sklep"} and api.panel.db.get("apps", api.apps["blog"])


def test_stacks(api):
    assert api.call("GET", "/stacks")["stacks"] == [{"node": "dom", "ep": "local", "name": "monitoring", "project": None}]
    assert "tajne" not in json.dumps(api.call("GET", "/stacks/dom/monitoring", scopes=["read"])) and api.call("GET", "/stacks/dom/monitoring")["env"] == {"HASLO": "tajne"}
    assert api.call("PUT", "/stacks/dom/monitoring?wait=5", {"compose": COMPOSE})["status"] == "ok"
    method, path, body = api.node.calls[-1]
    assert (method, path) == ("PUT", "/api/stacks/monitoring?pull=false&ep=local") and body["env"] == {"HASLO": "tajne"}  # bez `env` zostają stare
    api.call("PUT", "/stacks/dom/nowy?wait=5", {"compose": COMPOSE.replace("20080", "20081"), "env": {}})
    api.call("PUT", "/stacks/dom/nowy", {"compose": "services: ["}, status=400)
    api.call("PUT", "/stacks/dom/..%2Fzly", {"compose": COMPOSE}, status=404)
    for verb in ("start", "stop", "restart"):
        api.call("POST", f"/stacks/dom/monitoring/{verb}?wait=5")
        assert api.node.calls[-1][:2] == ("POST", f"/api/stacks/monitoring/{verb}?ep=local")
    assert api.call("GET", "/stacks/dom/monitoring/logs")["lines"] == [{"at": "2026-12-30T18:04:11.1Z", "service": "web", "line": "linia"}]
    api.call("DELETE", "/stacks/dom/monitoring?wait=5")
    assert api.node.calls[-1][:2] == ("DELETE", "/api/stacks/monitoring?volumes=false&ep=local")


def test_proxy_hosts(api, monkeypatch):
    async def push(*_, **__):
        return {}

    async def save_proxy(panel, site_id, args):
        saved.append((site_id, args))
        site_id = site_id or panel.db.insert("sites", kind="proxy", domains=args["domains"], target={"type": "node", "node_id": 1, "port": args["port"], "scheme": "http"}, enabled=1, created_at="x")
        return {"site_id": site_id, "gateway": "OK"}

    saved = []
    monkeypatch.setattr(mcp_hosting, "save_proxy", save_proxy)
    monkeypatch.setattr(proxy_state, "push", push)
    monkeypatch.setattr(proxy_state, "push_message", lambda _result: ("OK", "ok"))
    api.call("POST", "/proxy-hosts", {"domains": ["a.example.com"]}, status=400)
    host = api.call("POST", "/proxy-hosts", {"domains": ["a.example.com"], "node": "dom", "port": 20005})["host"]
    assert host["node"] == "dom" and host["port"] == 20005 and host["target"] is None and saved[0][1]["node_id"] == 1
    api.call("POST", "/proxy-hosts", {"domains": ["A.example.com"], "node": "dom", "port": 1}, status=409)
    api.call("PATCH", f"/proxy-hosts/{host['id']}", {"port": 20006})
    assert saved[-1] == (host["id"], {"port": 20006})
    owned = api.panel.db.insert("sites", kind="proxy", domains=["b.example.com"], target={}, enabled=1, app_id=api.apps["blog"], created_at="x")
    for method, body in (("PATCH", {"port": 1}), ("DELETE", None)):
        api.call(method, f"/proxy-hosts/{owned}", body, status=409)
    assert {h["app"] for h in api.call("GET", "/proxy-hosts")["hosts"]} == {None, "blog"}
    assert api.call("DELETE", f"/proxy-hosts/{host['id']}")["deleted"] == ["a.example.com"] and not api.panel.db.get("sites", host["id"])
