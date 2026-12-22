"""Szybkie szukanie, publiczna strona statusu, przegląd zabezpieczeń i nazwy urządzeń w sesjach."""

from __future__ import annotations

import time

import httpx
import pytest
from fastapi.testclient import TestClient

from deployra_common.schemas import AppSource, AppSpec, VolumeMount
from deployra_panel.permissions import Permission, encode
from deployra_panel.services import checkup, deploy, devices, resources, search, status_page
from test_hardening import _as, _user
from test_resources import nodes  # noqa: F401 — fixture


def _app(panel, name, slug, **extra):
    return panel.db.insert("apps", slug=slug, name=name, node_id=extra.pop("node_id", 1), kind="image", spec=extra.pop("spec", {}), status="running",
                           domains=extra.pop("domains", []), **extra)  # fmt: skip


def _titles(groups, key):
    return [i["title"] for g in groups if g["key"] == key for i in g["items"]]


# --- szukanie -----------------------------------------------------------------------------------------


def test_search_finds_apps_domains_and_pages_without_accents(admin, panel, nodes):  # noqa: F811
    _app(panel, "Sklep żółty", "sklep", domains=["sklep.example.com"])
    _app(panel, "Blog", "blog")
    site = panel.db.insert("sites", kind="proxy", domains=["sklep.example.com"], target={})
    user = panel.db.get("users", 1)
    assert _titles(search.find(panel, user, "zolty"), "apps") == ["Sklep żółty"]
    found = search.find(panel, user, "sklep.example")
    assert _titles(found, "apps") == ["Sklep żółty"] and _titles(found, "domains") == ["sklep.example.com"]
    assert [i["href"] for g in found if g["key"] == "domains" for i in g["items"]] == [f"/proxy/hosts/{site}"]
    assert "Węzły" in _titles(search.find(panel, user, "wezly"), "pages")
    page = admin.get("/search", params={"q": "<b>nic"}).text
    assert "&lt;b&gt;nic" in page and "<b>nic" not in page


def test_search_hides_what_the_account_cannot_open(admin, panel, nodes, monkeypatch):  # noqa: F811
    monkeypatch.setattr(resources, "LATEST", {panel.db.fetchone("SELECT id FROM nodes ORDER BY id")["id"]: {"containers": [{"name": "stary-bot", "app": None}]}})
    weak = {"id": 2, "permissions": encode({Permission.ALLOW_DEPLOYMENT})}
    assert not _titles(search.find(panel, weak, "stary"), "containers")
    assert not [i for g in search.find(panel, weak, "") for i in g["items"] if i["href"].startswith("/settings/backup")]
    assert _titles(search.find(panel, panel.db.get("users", 1), "stary"), "containers") == ["stary-bot"]


def test_search_is_closed_for_scoped_and_anonymous(admin, panel, client):
    guest = _as(admin, _user(panel, "gosc@example.com", scoped=1))
    assert guest.get("/search", params={"q": "a"}).headers.get("location", "/servers") == "/servers"
    assert TestClient(client.app, follow_redirects=False).get("/search").status_code in (302, 303, 307)


# --- strona statusu --------------------------------------------------------------------------------------


@pytest.fixture
def monitors(admin, panel):
    make = lambda name, status: panel.db.insert("monitors", name=name, kind="url", target={"url": "https://tajny.example.com"}, interval_s=60, enabled=1,  # noqa: E731
                                                status=status, last_message="connect 10.0.0.5:8080 refused", created_at="2026-01-01 00:00:00")  # fmt: skip
    ids = make("Sklep @ wezel-tajny", "up"), make("Panel wewnętrzny", "down")
    hour = int(time.time() // 3600)
    panel.db.insert("monitor_hourly", monitor_id=ids[0], hour=hour, checks=60, ups=60, latency_sum=1, latency_n=1)
    return ids


def test_status_page_is_public_and_shows_only_what_was_chosen(admin, panel, client, monitors):
    shop, inner = monitors
    saved = admin.post("/uptime/status-page", data={"title": "Moje usługi", "monitors": [str(shop)], f"name_{shop}": "Sklep", "action": "save"})
    assert saved.headers["HX-Redirect"] == "/uptime"
    token = status_page.config(panel)["token"]
    anonymous = TestClient(client.app, follow_redirects=False)
    page = anonymous.get(f"/status/{token}", headers={"accept-language": "pl"})
    assert page.status_code == 200 and "Moje usługi" in page.text and "Wszystko działa" in page.text
    for secret in ("tajny", "10.0.0.5", "Panel wewnętrzny", "admin@example.com", "csrf"):
        assert secret not in page.text
    assert "noindex" in page.headers["X-Robots-Tag"] and page.headers["Referrer-Policy"] == "no-referrer"

    admin.post("/uptime/status-page", data={"monitors": [str(shop), str(inner)], "action": "save"})
    assert status_page.config(panel)["token"] == token
    assert "Część usług nie działa" in anonymous.get(f"/status/{token}", headers={"accept-language": "pl"}).text


def test_status_page_link_can_be_changed_and_turned_off(admin, panel, client, monitors):
    anonymous = TestClient(client.app, follow_redirects=False)
    assert anonymous.get("/status/").status_code == 404 and anonymous.get("/status/x").status_code == 404
    data = {"monitors": [str(monitors[0])]}
    admin.post("/uptime/status-page", data={**data, "action": "save"})
    first = status_page.config(panel)["token"]
    admin.post("/uptime/status-page", data={**data, "action": "new_link"})
    second = status_page.config(panel)["token"]
    assert first != second and anonymous.get(f"/status/{first}").status_code == 404 and anonymous.get(f"/status/{second}").status_code == 200
    admin.post("/uptime/status-page", data={"action": "off"})
    assert anonymous.get(f"/status/{second}").status_code == 404
    assert admin.post("/uptime/status-page", data={"action": "save"}).status_code == 400
    panel.db.delete("monitors", monitors[0])
    assert admin.get("/uptime", headers={"HX-Request": ""}).status_code == 200


def test_status_page_needs_settings_permission_to_change(admin, panel, client, monitors):
    assert _as(admin, _user(panel, "slaby@example.com", Permission.ALLOW_DEPLOYMENT)).post("/uptime/status-page", data={"monitors": [str(monitors[0])]}).status_code == 403
    assert not status_page.config(panel)["token"]


# --- przegląd zabezpieczeń ----------------------------------------------------------------------------------


def _level(result, key):
    return next(c for c in result["checks"] if c["key"] == key)


@pytest.mark.anyio
async def test_checkup_finds_open_databases_and_missing_basics(admin, panel, nodes, monkeypatch):  # noqa: F811
    rows = panel.db.fetchall("SELECT * FROM nodes ORDER BY id")
    port = lambda host, ip="0.0.0.0": [{"container": 5432, "host": host, "host_ip": ip, "proto": "tcp"}]  # noqa: E731
    boxes = [{"name": "baza", "image": "postgres:16", "state": "running", "ports": port(5432)},
             {"name": "lokalna", "image": "mariadb:11", "state": "running", "ports": port(3306, "127.0.0.1")},
             {"name": "express", "image": "mongo-express:1", "state": "running", "ports": port(8081)},
             {"name": "zatrzymana", "image": "redis:7", "state": "exited", "ports": port(6379)}]  # fmt: skip

    class Node:
        def __init__(self, node):
            self.first = node["id"] == rows[0]["id"]

        async def get(self, path, **_):
            if self.first:
                return boxes
            raise httpx.ConnectError("wyłączony")

    monkeypatch.setattr(panel, "node_client", Node)
    for slug, volumes in (("z-danymi", [VolumeMount(source="dane", target="/data")]), ("bez-danych", [])):
        spec = AppSpec(slug=slug, source=AppSource(kind="image", image="nginx"), container_port=80, volumes=volumes)
        deploy.create_app_row(panel, slug, rows[0]["id"], spec, {})
    panel.db.insert("api_tokens", name="Stary token", token_hash="h", prefix="p", user_id=1, permissions="", last_used_at=time.time() - 100 * 86400)
    result = await checkup.run(panel, https=False)
    assert _level(result, "databases")["items"] == [f"baza ({rows[0]['name']}): 5432"] and _level(result, "databases")["level"] == "err"
    assert result["silent"] == [r["name"] for r in rows[1:] if r["status"] == "paired"]
    assert _level(result, "volumes")["items"] == ["z-danymi"] and _level(result, "tokens")["items"] == ["Stary token"] == _level(result, "unused_tokens")["items"]
    assert {_level(result, k)["level"] for k in ("https", "twofa", "backup", "alerts")} == {"err", "warn"}
    assert [c["level"] for c in result["checks"]] == sorted((c["level"] for c in result["checks"]), key=["err", "warn", "ok"].index)

    panel.db.update("nodes", rows[0]["id"], open_ports="20101")  # dostawca przepuszcza tylko ten port
    assert _level(await checkup.run(panel, https=True), "databases")["level"] == "ok"


def test_checkup_page_needs_settings_permission(admin, panel, client):
    assert admin.get("/security/checkup", headers={"HX-Request": ""}).status_code == 200
    assert _as(admin, _user(panel, "slaby@example.com", Permission.ALLOW_DEPLOYMENT)).get("/security/checkup").status_code == 403


# --- telefon ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("agent, expected", [
    ("Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Mobile Safari/537.36", ("Chrome · Android", "phone")),
    ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1", ("Safari · iPhone", "phone")),
    ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36 Edg/130.0", ("Edge · Windows", "laptop")),
    ("", ("—", "question-circle")),
])  # fmt: skip
def test_session_device_names(agent, expected):
    assert devices.describe(agent) == expected


def test_phone_bar_and_app_manifest(admin, panel, client):
    page = admin.get("/", headers={"HX-Request": ""}).text
    assert 'class="tabbar"' in page and "viewport-fit=cover" in page
    manifest = client.get("/static/manifest.json")
    assert manifest.status_code == 200
    assert all(client.get(icon["src"]).headers["content-type"] == "image/png" for icon in manifest.json()["icons"])
