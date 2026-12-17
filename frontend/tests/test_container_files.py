import json
import pytest
from fastapi.testclient import TestClient

from deployra_panel.context import Panel
from deployra_panel.permissions import Permission
from deployra_panel.security import SESSION_COOKIE


class MockFilesNodeClient:
    def __init__(self):
        self.written = []
        self.deleted = []

    async def get(self, path, params=None, **_):
        if "/files/read" in path:
            return {"path": (params or {}).get("path", "/app/test.txt"), "content": "echo 'hello'", "is_binary": False, "size": 12}
        if "/files" in path:
            return {
                "path": (params or {}).get("path", "/"),
                "items": [
                    {"name": "app", "path": "/app", "is_dir": True, "size": 0},
                    {"name": "test.txt", "path": "/test.txt", "is_dir": False, "size": 12},
                ],
            }
        # container inspect
        return {"Id": "cid123456789", "Name": "/test-app", "State": {"Status": "running", "Running": True}}

    async def post(self, path, json=None, data=None, files=None, **_):
        self.written.append((path, json or data))
        return {"ok": True}

    async def delete(self, path, params=None, **_):
        self.deleted.append((path, params))
        return {"ok": True}


@pytest.fixture
def node_id(panel: Panel):
    return panel.db.insert("nodes", name="node1", transport="direct", api_url="http://127.0.0.1:1", status="paired")


def test_container_files_view_and_read(panel: Panel, client: TestClient, node_id: int, monkeypatch):
    mock_node = MockFilesNodeClient()
    monkeypatch.setattr(panel, "node_client", lambda n: mock_node)

    # Logowanie jako admin (permissions="0" -> FULL_ACCESS)
    admin_id = panel.db.insert("users", email="admin@deployra.local", password_hash="hash", name="Admin", permissions="0")
    sid, csrf = panel.sessions.create(admin_id, "127.0.0.1", "pytest")
    client.cookies.set(SESSION_COOKIE, sid)

    # 1. Wejście na stronę przeglądarki plików
    res = client.get(f"/nodes/{node_id}/containers/cid123/files")
    assert res.status_code == 200
    assert "Pliki" in res.text or "Files" in res.text
    assert "test-app" in res.text
    assert "test.txt" in res.text
    assert "app" in res.text

    # 2. HTMX żądanie do partiala
    res_partial = client.get(f"/nodes/{node_id}/containers/cid123/files?path=/app", headers={"HX-Request": "true", "HX-Target": "files-browser"})
    assert res_partial.status_code == 200
    assert 'id="files-browser"' in res_partial.text and "<html" not in res_partial.text
    # Wstecz w przeglądarce (przywracanie historii) dostaje pełną stronę, nie sam fragment
    restored = client.get(f"/nodes/{node_id}/containers/cid123/files?path=/app", headers={"HX-Request": "true", "HX-History-Restore-Request": "true"})
    assert "<html" in restored.text

    # 3. Odczyt zawartości pliku
    res_read = client.get(f"/nodes/{node_id}/containers/cid123/files/read?path=/app/test.txt")
    assert res_read.status_code == 200
    data = res_read.json()
    assert data["content"] == "echo 'hello'"
    assert data["is_binary"] is False

    # 4. Zapis pliku
    res_write = client.post(
        f"/nodes/{node_id}/containers/cid123/files/write",
        data={"path": "/app/test.txt", "content": "echo 'updated'"},
        headers={"X-CSRF-Token": csrf},
    )
    assert res_write.status_code == 200
    assert any("/files/write" in call[0] for call in mock_node.written)

    # 5. Utworzenie katalogu (mkdir)
    res_mkdir = client.post(
        f"/nodes/{node_id}/containers/cid123/files/mkdir",
        data={"name": "newdir", "dir_path": "/app"},
        headers={"X-CSRF-Token": csrf},
        follow_redirects=False,
    )
    assert res_mkdir.status_code == 303
    assert any("/files/mkdir" in call[0] for call in mock_node.written)

    # 6. Usunięcie pliku
    res_del = client.post(
        f"/nodes/{node_id}/containers/cid123/files/delete",
        data={"path": "/app/test.txt", "dir_path": "/app"},
        headers={"X-CSRF-Token": csrf},
        follow_redirects=False,
    )
    assert res_del.status_code == 303
    assert any("/files" in call[0] for call in mock_node.deleted)


def test_container_files_permissions(panel: Panel, client: TestClient, node_id: int, monkeypatch):
    mock_node = MockFilesNodeClient()
    monkeypatch.setattr(panel, "node_client", lambda n: mock_node)

    # 1. Użytkownik bez żadnych uprawnień
    no_perm_user = panel.db.insert("users", email="noperms@deployra.local", password_hash="hash", name="NoPerm", permissions="")
    sid1, csrf1 = panel.sessions.create(no_perm_user, "127.0.0.1", "pytest")
    client.cookies.set(SESSION_COOKIE, sid1)

    res_no = client.get(f"/nodes/{node_id}/containers/cid123/files")
    assert res_no.status_code == 403

    # 2. Użytkownik TYLKO z uprawnieniem do odczytu (ALLOW_CONTAINER_FILES = 'P')
    panel.db.update("users", no_perm_user, permissions=Permission.ALLOW_CONTAINER_FILES.value)
    res_ro = client.get(f"/nodes/{node_id}/containers/cid123/files")
    assert res_ro.status_code == 200

    # Próba zapisu pliku bez uprawnienia ALLOW_CONTAINER_FILES_WRITE ('Q') -> 403
    res_ro_write = client.post(
        f"/nodes/{node_id}/containers/cid123/files/write",
        data={"path": "/app/test.txt", "content": "forbidden"},
        headers={"X-CSRF-Token": csrf1},
    )
    assert res_ro_write.status_code == 403

    # Nadanie uprawnienia ALLOW_CONTAINER_FILES_WRITE ('Q')
    panel.db.update(
        "users",
        no_perm_user,
        permissions=Permission.ALLOW_CONTAINER_FILES.value + Permission.ALLOW_CONTAINER_FILES_WRITE.value,
    )
    res_rw_write = client.post(
        f"/nodes/{node_id}/containers/cid123/files/write",
        data={"path": "/app/test.txt", "content": "allowed now"},
        headers={"X-CSRF-Token": csrf1},
    )
    assert res_rw_write.status_code == 200


class MountsNodeClient(MockFilesNodeClient):
    async def get(self, path, params=None, **_):
        if "/files" in path:
            return {"path": "/", "mode": "mounts", "running": False,
                    "mounts": [{"type": "bind", "name": "", "source": "/home/mc/data", "destination": "/data", "rw": True}],
                    "items": [{"name": "/data", "path": "/data", "type": "mount", "is_dir": True, "size": 0,
                               "mount": {"source": "/home/mc/data", "destination": "/data"}},
                              {"name": "a&b #1.txt", "path": "/a&b #1.txt", "type": "file", "is_dir": False, "size": 3}]}
        return {"Id": "cid123456789", "Name": "/mc", "State": {"Status": "exited", "Running": False}}


def test_container_files_stopped_shows_mounts_and_encodes_paths(panel: Panel, client: TestClient, node_id: int, monkeypatch):
    monkeypatch.setattr(panel, "node_client", lambda n: MountsNodeClient())
    admin_id = panel.db.insert("users", email="admin@deployra.local", password_hash="hash", name="Admin", permissions="0")
    sid, _ = panel.sessions.create(admin_id, "127.0.0.1", "pytest")
    client.cookies.set(SESSION_COOKIE, sid)

    page = client.get(f"/nodes/{node_id}/containers/cid123/files?ep=ct-101").text
    assert "/home/mc/data" in page and "mount-bar" in page
    assert "files?path=%2Fdata&amp;ep=ct-101" in page  # ep scalony z path, ścieżka zakodowana
    assert "path=%2Fa%26b+%231.txt&amp;ep=ct-101" in page  # znaki specjalne w nazwie nie psują linku
    assert "openFile('" not in page  # ścieżka nie trafia do kodu JS (XSS)


def test_start_path_prefers_app_folder():
    from deployra_panel.routes.docker import start_path

    def info(workdir="", *mounts):
        return {"Config": {"WorkingDir": workdir}, "Mounts": [{"Destination": m} for m in mounts]}

    assert start_path(info("/data", "/data")) == "/data"  # itzg/minecraft-server
    assert start_path(info("/var/lib/ghost", "/var/lib/ghost/content")) == "/var/lib/ghost"
    assert start_path(info("", "/var/run/docker.sock", "/etc/localtime", "/srv/app/config.yml", "/config")) == "/config"
    assert start_path(info("/app")) == "/app"
    assert start_path(info("", "/data", "/backups/daily")) == "/data"
    assert start_path(info()) == "/"


def test_files_open_in_app_folder_without_path(panel: Panel, client: TestClient, node_id: int, monkeypatch):
    asked = []

    class Node(MockFilesNodeClient):
        async def get(self, path, params=None, **_):
            if "/files" in path:
                asked.append((params or {}).get("path"))
                return {"path": params["path"], "items": [], "mounts": []}
            return {"Id": "cid123456789", "Name": "/mc", "State": {"Running": True}, "Config": {"WorkingDir": "/data"},
                    "Mounts": [{"Type": "volume", "Destination": "/data"}]}

    monkeypatch.setattr(panel, "node_client", lambda n: Node())
    admin_id = panel.db.insert("users", email="admin@deployra.local", password_hash="hash", name="Admin", permissions="0")
    sid, _ = panel.sessions.create(admin_id, "127.0.0.1", "pytest")
    client.cookies.set(SESSION_COOKIE, sid)
    client.get(f"/nodes/{node_id}/containers/cid123/files")
    client.get(f"/nodes/{node_id}/containers/cid123/files?path=/")
    assert asked == ["/data", "/"]  # bez ?path= — folder aplikacji; jawne „/” nadal działa


def test_crashed_container_files_are_editable(panel: Panel, client: TestClient, node_id: int, monkeypatch):
    """Kontener nie działa: pliki da się edytować i wgrywać, a usuwanie jest tylko tam, gdzie węzeł je umie."""
    answer = {"path": "/app", "mode": "offline", "running": False, "can_modify": False, "partial": True, "mounts": [],
              "items": [{"name": "index.js", "path": "/app/index.js", "type": "file", "is_dir": False, "size": 3}]}

    class Node(MockFilesNodeClient):
        async def get(self, path, params=None, **_):
            return answer if "/files" in path else {"Id": "cid123456789", "Name": "/bot", "State": {"Running": True, "Restarting": True}}

    monkeypatch.setattr(panel, "node_client", lambda n: Node())
    admin_id = panel.db.insert("users", email="admin@deployra.local", password_hash="hash", name="Admin", permissions="0")
    sid, _ = panel.sessions.create(admin_id, "127.0.0.1", "pytest")
    client.cookies.set(SESSION_COOKIE, sid)
    url = f"/nodes/{node_id}/containers/cid123/files?path=/app"
    page = client.get(url).text
    assert "openFile(" in page and "files-upload" in page
    assert "/files/delete" not in page and "askRename($el" not in page
    assert "Kontener teraz nie działa" in page and "lista jest niepełna" in page

    answer.update(can_modify=True, partial=False)
    page = client.get(url).text
    assert "/files/delete" in page and "askRename($el" in page and "lista jest niepełna" not in page
