"""Automatyczne sprzątanie węzłów i limit dysku kont z przydziałem."""

import time

import pytest
from test_guest import friend  # noqa: F401
from test_resources import nodes  # noqa: F401

from deployra_common.schemas import AppSpec
from deployra_panel.services import alerts, deploy, disk_care, resources

GB = 1024**3


@pytest.fixture
def world(admin, nodes, monkeypatch):  # noqa: F811
    panel, sent, disks = admin.app.state.panel, [], {"apps": {}, "busy": False}
    for node_id, fake in nodes.items():
        panel.db.update("nodes", node_id, info={"version": "5.2.0"})
        original = fake.get

        async def post(path, json=None, _id=node_id, **_):
            sent.append((_id, path, json))
            return {"busy": disks["busy"], "freed": 3 * GB, "images": ["stary:1"], "errors": []} if path == "/api/disk/cleanup" else {}

        async def get(path, _original=original, **kwargs):
            if path.startswith("/api/disk/apps"):
                return {"at": time.time(), "apps": disks["apps"]}
            return [] if path.startswith(("/api/containers", "/api/images")) else await _original(path, **kwargs)

        fake.post, fake.get = post, get
    return admin, panel, list(nodes), sent, disks


def fill(node_id, percent):
    resources.LATEST[node_id] = {"ts": time.time(), "host": {"disk": percent}}


@pytest.mark.anyio
async def test_nodes_are_cleaned_once_a_day_and_deeper_when_full(world):
    _, panel, (dom, vps), sent, disks = world
    panel.db.update("nodes", vps, cleanup={"auto": False})
    fill(dom, 40)
    await disk_care.nodes(panel)
    assert sent == [(dom, "/api/disk/cleanup", {"deep": False, "days": 7})]
    await disk_care.nodes(panel)
    assert len(sent) == 1  # dopiero jutro
    fill(dom, 85)
    await disk_care.nodes(panel)
    assert sent[-1][2]["deep"] and len(sent) == 2
    await disk_care.nodes(panel)
    assert len(sent) == 2  # nadal pełny, ale przed chwilą sprzątany
    last = panel.db.get("nodes", dom)["cleanup_last"]
    assert last["freed"] == 3 * GB and last["images"] == ["stary:1"]
    panel.db.update("nodes", dom, cleanup_last=None)
    disks["busy"] = True  # trwa wdrożenie: spróbuje przy następnej kontroli
    await disk_care.nodes(panel)
    assert len(sent) == 3 and not panel.db.get("nodes", dom)["cleanup_last"]


@pytest.mark.anyio
async def test_old_node_is_left_alone(world):
    _, panel, (dom, vps), sent, _ = world
    for node_id in (dom, vps):
        panel.db.update("nodes", node_id, info={"version": "5.1.0"})
    await disk_care.nodes(panel)
    assert not sent
    with pytest.raises(ValueError, match="5.2.0"):
        await disk_care.clean(panel, panel.db.get("nodes", dom), True)


def test_node_page(world, monkeypatch):
    admin, panel, (dom, _), sent, disks = world
    page = admin.get(f"/nodes/{dom}/images", headers={"HX-Request": ""})
    assert page.status_code == 200 and f"/nodes/{dom}/cleanup" in page.text
    assert admin.post(f"/nodes/{dom}/cleanup", data={"threshold": "20", "days": "7"}).status_code == 400
    assert admin.post(f"/nodes/{dom}/cleanup", data={"threshold": "70", "days": "14"}).status_code == 204
    assert panel.db.get("nodes", dom)["cleanup"] == {"auto": False, "threshold": 70, "days": 14}
    assert admin.post(f"/nodes/{dom}/cleanup/now", data={"deep": "1"}).status_code == 204 and sent[-1][2] == {"deep": True, "days": 14}
    disks["busy"] = True
    assert admin.post(f"/nodes/{dom}/cleanup/now", data={"deep": "1"}).status_code == 409


@pytest.fixture
def account(world, friend):  # noqa: F811
    admin, panel, (dom, _), sent, disks = world
    client, user = friend
    fake = panel.node_client(panel.db.get("nodes", dom))
    base = fake.get

    async def get(path, **kwargs):  # konto testowe podmienia odpowiedzi węzła po swojemu
        return {"apps": disks["apps"]} if path.startswith("/api/disk/apps") else await base(path, **kwargs)

    fake.get = get
    panel.db.update("users", user["id"], quota={**user["quota"], "servers": 5, "disk_mb": 1024, "disk_stop": True})
    spec = AppSpec.model_validate({"slug": "bot", "source": {"kind": "image", "image": "python:3"}, "container_port": 80})
    app_id = deploy.create_app_row(panel, "Bot", dom, spec, {})
    panel.db.update("apps", app_id, owner_id=user["id"], status="running")
    return client, panel.db.get("users", user["id"]), app_id


@pytest.mark.anyio
async def test_account_limit(world, account):
    _, panel, _, sent, disks = world
    client, user, app_id = account
    disks["apps"] = {"bot": 0.5 * GB, "cudza": 50 * GB}
    await disk_care.accounts(panel)
    assert disk_care.state(panel, user)["percent"] == 50 and not alerts._active(panel)
    disk_care.check_room(panel, user)
    disks["apps"]["bot"] = 1.05 * GB
    await disk_care.accounts(panel)
    assert ("guest_disk", "user", user["id"]) in alerts._active(panel)
    with pytest.raises(ValueError, match="1024"):
        disk_care.check_room(panel, user)
    assert panel.db.get("apps", app_id)["status"] == "running"  # 105%: tylko blokada nowych plików
    disks["apps"]["bot"] = 1.3 * GB
    await disk_care.accounts(panel)
    assert panel.db.get("apps", app_id)["status"] == "stopped" and any("app-bot/action/stop" in path for _, path, _ in sent)
    disks["apps"]["bot"] = 0.1 * GB
    await disk_care.accounts(panel)
    assert not alerts._active(panel)


def test_account_sees_its_limit_and_cannot_add_more(world, account):
    _, panel, _, _, disks = world
    client, user, app_id = account
    disks["apps"] = {"bot": 1.1 * GB}
    assert client.post("/servers/disk").status_code == 204
    page = client.get("/servers", headers={"HX-Request": ""}).text
    assert 'id="disk-limit"' in page and "/servers/disk" in page
    refused = client.post("/servers/new", data={"name": "druga", "kind": "image", "image": "nginx:alpine", "port": "80", "label": "druga", "zone": "example.com"})
    assert refused.status_code == 400 and "1024" in refused.headers["HX-Trigger"]
    assert panel.db.scalar("SELECT COUNT(*) FROM apps") == 1


def test_quota_form(admin, friend):  # noqa: F811
    _, user = friend
    form = {"id": str(user["id"]), "email": user["email"], "scoped": "2", "quota_servers": "1", "quota_memory": "1024", "quota_domain": "example.com"}
    panel = admin.app.state.panel
    assert admin.post("/settings/users/save", data={**form, "quota_disk": "2,5", "quota_disk_stop": "1"}).status_code == 204
    assert panel.db.get("users", user["id"])["quota"]["disk_mb"] == 2560 and panel.db.get("users", user["id"])["quota"]["disk_stop"]
    assert 'name="quota_disk"' in admin.get("/settings/users").text
    assert admin.post("/settings/users/save", data=form).status_code == 204
    assert panel.db.get("users", user["id"])["quota"]["disk_mb"] is None
