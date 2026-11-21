import json
import pytest
from fastapi.testclient import TestClient

from deployra_common.schemas import AppSpec
from deployra_panel.context import Panel
from deployra_panel.permissions import Permission
from deployra_panel.security import SESSION_COOKIE
from deployra_panel.services import deploy
from deployra_panel.services.web_detector import detect_web_file


class MockVisualEditorNodeClient:
    def __init__(self, files_map=None, mounts=None, dir_items=None):
        self.files_map = files_map or {}
        self.mounts = mounts or []
        self.dir_items = dir_items or {}
        self.written = []

    async def get(self, path, params=None, **_):
        params = params or {}
        p = params.get("path", "")
        clean_path = path.split("?")[0]

        # Odczyt pliku
        if "/files/read" in clean_path:
            if p in self.files_map:
                content = self.files_map[p]
                return {"path": p, "content": content, "is_binary": False, "size": len(content)}
            raise Exception("File not found: " + p)

        # Lista plików
        if "/files" in clean_path:
            items = self.dir_items.get(p, [])
            return {"path": p, "items": items, "mounts": self.mounts, "running": True}

        # Lista kontenerów
        if clean_path == "/api/containers":
            return [
                {
                    "id": "cid_web_test_123456",
                    "name": "app-web",
                    "app": "web",
                    "State": {"Status": "running", "Running": True},
                }
            ]

        # Inspect kontenera
        if clean_path.startswith("/api/containers/"):
            return {
                "Id": "cid_web_test_123456",
                "Name": "/web-app",
                "State": {"Status": "running", "Running": True},
                "Mounts": self.mounts,
                "NetworkSettings": {
                    "Ports": {"80/tcp": [{"HostIp": "0.0.0.0", "HostPort": "8080"}]}
                },
            }
        return {}

    async def post(self, path, json=None, data=None, **_):
        payload = json or data
        self.written.append((path, payload))
        return {"ok": True}


@pytest.fixture
def node_id(panel: Panel):
    return panel.db.insert("nodes", name="web-node-1", transport="direct", api_url="http://127.0.0.1:1", status="paired")


@pytest.fixture
def admin_user(panel: Panel, client: TestClient):
    user_id = panel.db.insert("users", email="admin@deployra.local", password_hash="hash", name="Admin", permissions="0")
    sid, csrf = panel.sessions.create(user_id, "127.0.0.1", "pytest")
    client.cookies.set(SESSION_COOKIE, sid)
    return {"id": user_id, "sid": sid, "csrf": csrf}


@pytest.fixture
def readonly_user(panel: Panel, client: TestClient):
    perms = str(Permission.ALLOW_CONTAINER_FILES.value)
    user_id = panel.db.insert("users", email="viewer@deployra.local", password_hash="hash", name="Viewer", permissions=perms)
    sid, csrf = panel.sessions.create(user_id, "127.0.0.1", "pytest")
    return {"id": user_id, "sid": sid, "csrf": csrf}


# ==============================================================================
# TESTY MODUŁU DETEKCJI (web_detector)
# ==============================================================================

@pytest.mark.anyio
async def test_detect_web_file_nginx_path():
    files = {"/usr/share/nginx/html/index.html": "<h1>Nginx Welcome</h1>"}
    client = MockVisualEditorNodeClient(files_map=files)
    detected = await detect_web_file(client, "cid1")
    assert detected == "/usr/share/nginx/html/index.html"


@pytest.mark.anyio
async def test_detect_web_file_apache_path():
    files = {"/var/www/html/index.html": "<h1>Apache Page</h1>"}
    client = MockVisualEditorNodeClient(files_map=files)
    detected = await detect_web_file(client, "cid1")
    assert detected == "/var/www/html/index.html"


@pytest.mark.anyio
async def test_detect_web_file_node_dist_path():
    files = {"/app/dist/index.html": "<div id='root'>Node App</div>"}
    client = MockVisualEditorNodeClient(files_map=files)
    detected = await detect_web_file(client, "cid1")
    assert detected == "/app/dist/index.html"


@pytest.mark.anyio
async def test_detect_web_file_from_mounts():
    mounts = [{"Destination": "/custom/www"}]
    files = {"/custom/www/index.html": "<h1>Mounted Custom Web</h1>"}
    client = MockVisualEditorNodeClient(files_map=files, mounts=mounts)
    detected = await detect_web_file(client, "cid1")
    assert detected == "/custom/www/index.html"


@pytest.mark.anyio
async def test_detect_web_file_from_directory_listing():
    dir_items = {
        "/public": [{"name": "index.html", "path": "/public/index.html", "is_dir": False}]
    }
    client = MockVisualEditorNodeClient(dir_items=dir_items)
    detected = await detect_web_file(client, "cid1")
    assert detected == "/public/index.html"


@pytest.mark.anyio
async def test_detect_web_file_returns_none_when_missing():
    files = {"/app/server.py": "print('api')"}
    client = MockVisualEditorNodeClient(files_map=files)
    detected = await detect_web_file(client, "cid1")
    assert detected is None


# ==============================================================================
# TESTY WIDOKU EDYTORA WIZUALNEGO (docker.py)
# ==============================================================================

def test_visual_editor_requires_auth(panel: Panel, client: TestClient, node_id: int):
    panel.db.insert("users", email="admin@deployra.local", password_hash="hash", name="Admin", permissions="0")
    client.cookies.clear()
    res = client.get(f"/nodes/{node_id}/containers/cid1/editor", follow_redirects=False)
    assert res.status_code in (302, 303, 307)
    assert "/login" in res.headers["location"]


def test_visual_editor_forbidden_without_permission(panel: Panel, client: TestClient, node_id: int):
    no_perm_id = panel.db.insert("users", email="noperm@deployra.local", password_hash="h", name="NoPerm", permissions="1")
    sid, _ = panel.sessions.create(no_perm_id, "127.0.0.1", "pytest")
    client.cookies.set(SESSION_COOKIE, sid)

    res = client.get(f"/nodes/{node_id}/containers/cid1/editor")
    assert res.status_code == 403


def test_visual_editor_auto_detects_and_renders(panel: Panel, client: TestClient, node_id: int, admin_user: dict, monkeypatch):
    files = {"/usr/share/nginx/html/index.html": "<h1>Moja Strona</h1>"}
    mock_node = MockVisualEditorNodeClient(files_map=files)
    monkeypatch.setattr(panel, "node_client", lambda n: mock_node)

    res = client.get(f"/nodes/{node_id}/containers/cid_web/editor")
    assert res.status_code == 200
    html = res.text
    assert "Edytor wizualny" in html or "Visual editor" in html
    assert "/usr/share/nginx/html/index.html" in html
    assert "visualEditor" in html
    assert "editor.css" in html
    assert "visual_editor.js" in html


def test_visual_editor_explicit_file_path(panel: Panel, client: TestClient, node_id: int, admin_user: dict, monkeypatch):
    files = {"/app/style.css": "body { color: red; }"}
    mock_node = MockVisualEditorNodeClient(files_map=files)
    monkeypatch.setattr(panel, "node_client", lambda n: mock_node)

    res = client.get(f"/nodes/{node_id}/containers/cid_web/editor?path=/app/style.css")
    assert res.status_code == 200
    assert "/app/style.css" in res.text
    assert "body { color: red; }" in res.text


def test_visual_editor_shows_file_picker_when_not_detected(panel: Panel, client: TestClient, node_id: int, admin_user: dict, monkeypatch):
    dir_items = {
        "/": [
            {"name": "readme.txt", "path": "/readme.txt", "is_dir": False, "size": 100},
            {"name": "app", "path": "/app", "is_dir": True, "size": 0},
        ]
    }
    mock_node = MockVisualEditorNodeClient(files_map={}, dir_items=dir_items)
    monkeypatch.setattr(panel, "node_client", lambda n: mock_node)

    res = client.get(f"/nodes/{node_id}/containers/cid_web/editor")
    assert res.status_code == 200
    assert "Wskaż plik" in res.text or "Select file" in res.text
    assert "readme.txt" in res.text


def test_visual_editor_detect_api_endpoint(panel: Panel, client: TestClient, node_id: int, admin_user: dict, monkeypatch):
    files = {"/app/dist/index.html": "<div>bundle</div>"}
    mock_node = MockVisualEditorNodeClient(files_map=files)
    monkeypatch.setattr(panel, "node_client", lambda n: mock_node)

    res = client.get(f"/nodes/{node_id}/containers/cid_web/editor/detect")
    assert res.status_code == 200
    data = res.json()
    assert data["path"] == "/app/dist/index.html"


def test_visual_editor_save_file_json_api(panel: Panel, client: TestClient, node_id: int, admin_user: dict, monkeypatch):
    mock_node = MockVisualEditorNodeClient()
    monkeypatch.setattr(panel, "node_client", lambda n: mock_node)

    res = client.post(
        f"/nodes/{node_id}/containers/cid_web/files/write",
        json={"path": "/usr/share/nginx/html/index.html", "content": "<h1>Zaktualizowano</h1>"},
        headers={"X-CSRF-Token": admin_user["csrf"]},
    )
    assert res.status_code == 200
    data = res.json()
    assert data.get("ok") is True
    assert len(mock_node.written) == 1
    assert mock_node.written[0][1]["path"] == "/usr/share/nginx/html/index.html"
    assert mock_node.written[0][1]["content"] == "<h1>Zaktualizowano</h1>"


def test_visual_editor_save_forbidden_for_readonly_user(panel: Panel, client: TestClient, node_id: int, readonly_user: dict, monkeypatch):
    mock_node = MockVisualEditorNodeClient()
    monkeypatch.setattr(panel, "node_client", lambda n: mock_node)

    client.cookies.set(SESSION_COOKIE, readonly_user["sid"])
    res = client.post(
        f"/nodes/{node_id}/containers/cid_web/files/write",
        json={"path": "/app/index.html", "content": "attack"},
        headers={"X-CSRF-Token": readonly_user["csrf"]},
    )
    assert res.status_code == 403


# ==============================================================================
# TESTY TRASY APLIKACJI (apps.py)
# ==============================================================================

def test_app_editor_redirects_to_container(panel: Panel, client: TestClient, node_id: int, admin_user: dict, monkeypatch):
    spec = AppSpec.model_validate({"slug": "web", "source": {"kind": "image", "image": "nginx"}, "container_port": 80})
    app_id = deploy.create_app_row(panel, "Web", node_id, spec, {})

    mock_node = MockVisualEditorNodeClient()
    monkeypatch.setattr(panel, "node_client", lambda n: mock_node)

    res = client.get(f"/apps/{app_id}/editor", follow_redirects=False)
    assert res.status_code in (302, 303, 307)
    loc = res.headers["location"]
    assert f"/nodes/{node_id}/containers/cid_web_test_123456/editor" in loc


def test_visual_editor_i18n_keys_integrity():
    from pathlib import Path
    locales_dir = Path(__file__).parents[1] / "deployra_panel" / "locales"
    with open(locales_dir / "pl.json", "r", encoding="utf-8") as f:
        pl = json.load(f)
    with open(locales_dir / "en.json", "r", encoding="utf-8") as f:
        en = json.load(f)

    assert "editor" in pl and "editor" in en
    pl_editor = pl["editor"]
    en_editor = en["editor"]

    for k in pl_editor:
        assert k in en_editor, f"Brak klucza '{k}' w en.json"
        assert len(str(pl_editor[k]).strip()) > 0
        assert len(str(en_editor[k]).strip()) > 0

    assert pl["apps"]["visual_editor"] == "Tryb edycji"
    assert en["apps"]["visual_editor"] == "Edit mode"
    assert pl["containers"]["visual_editor"] == "Tryb edycji"
    assert en["containers"]["visual_editor"] == "Edit mode"


@pytest.mark.anyio
async def test_detect_web_file_html_fallback():
    # Gdy nie ma index.html, ale w folderze webowym jest home.html
    dir_items = {
        "/app/dist": [{"name": "home.html", "path": "/app/dist/home.html", "is_dir": False}]
    }
    client = MockVisualEditorNodeClient(dir_items=dir_items)
    detected = await detect_web_file(client, "cid1")
    assert detected == "/app/dist/home.html"


def test_visual_editor_binary_file_handling(panel: Panel, client: TestClient, node_id: int, admin_user: dict, monkeypatch):
    class MockBinaryNodeClient(MockVisualEditorNodeClient):
        async def get(self, path, params=None, **_):
            if "/files/read" in path:
                return {"path": (params or {}).get("path"), "content": "", "is_binary": True, "size": 512}
            return await super().get(path, params=params)

    mock_node = MockBinaryNodeClient()
    monkeypatch.setattr(panel, "node_client", lambda n: mock_node)

    res = client.get(f"/nodes/{node_id}/containers/cid_web/editor?path=/app/logo.png")
    assert res.status_code == 200
    assert "visualEditor" in res.text
    assert "logo.png" in res.text


def test_visual_editor_save_missing_path_validation(panel: Panel, client: TestClient, node_id: int, admin_user: dict, monkeypatch):
    mock_node = MockVisualEditorNodeClient()
    monkeypatch.setattr(panel, "node_client", lambda n: mock_node)

    res = client.post(
        f"/nodes/{node_id}/containers/cid_web/files/write",
        json={"path": "", "content": "empty path"},
        headers={"X-CSRF-Token": admin_user["csrf"]},
    )
    assert res.status_code == 400


def test_visual_editor_container_404_handling(panel: Panel, client: TestClient, node_id: int, admin_user: dict, monkeypatch):
    from deployra_common.client import RemoteError

    class Mock404NodeClient(MockVisualEditorNodeClient):
        async def get(self, path, params=None, **_):
            if "/api/containers/" in path:
                raise RemoteError(404, "Container not found")
            return await super().get(path, params=params)

    mock_node = Mock404NodeClient()
    monkeypatch.setattr(panel, "node_client", lambda n: mock_node)

    res = client.get(f"/nodes/{node_id}/containers/non_existent_cid/editor")
    assert res.status_code == 404
    assert "Nie znaleziono" in res.text or "not found" in res.text.lower()

