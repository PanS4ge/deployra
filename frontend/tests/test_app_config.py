"""Szybkie ustawienia aplikacji: podpięcie pliku, zmiana wartości w działającym kontenerze, restart i ochrona przed nadpisaniem."""

import json

import pytest

from deployra_common.schemas import AppSpec
from deployra_panel.services import config_values, deploy


class Node:
    def __init__(self, files, containers=("app-web",)):
        self.files, self.restarts = files, []
        self.containers = [{"id": f"id-{n}", "name": n, "app": "web", "state": "running"} for n in containers]

    async def get(self, path, params=None, **_):
        path = path.split("?")[0]
        if path == "/api/containers":
            return self.containers
        if path.endswith("/files/read"):
            return {"content": self.files[params["path"]]}
        if path.endswith("/files"):
            return {"items": [{"name": p.rpartition("/")[2], "path": p, "is_dir": False} for p in self.files if p.rpartition("/")[0] == params["path"]]}
        return {"Config": {"WorkingDir": "/app"}, "Mounts": [{"Destination": "/app/data"}]}

    async def post(self, path, json=None, **_):
        if "/action/restart" in path:
            self.restarts.append(path)
        else:
            self.files[json["path"]] = json["content"]
        return {"ok": True}


@pytest.fixture
def setup(admin, panel, monkeypatch):
    node_id = panel.db.insert("nodes", name="n", transport="direct", api_url="http://127.0.0.1:1", status="paired", secret="x")
    spec = AppSpec(slug="web", source={"kind": "image", "image": "nginx"}, container_port=80)
    app_id = deploy.create_app_row(panel, "Web", node_id, spec, {})
    node = Node({"/app/config.json": '{"debug": false, "port": 80, "api_key": "tajne"}', "/app/notes.txt": "x"})
    monkeypatch.setattr(type(panel), "node_client", lambda self, n: node)
    return admin, panel, node, app_id


def key(*path):
    return config_values.field_id(path)


def test_attach_change_and_restart(setup):
    admin, panel, node, app_id = setup
    assert f'hx-get="/apps/{app_id}/config"' in admin.get(f"/apps/{app_id}").text
    form = admin.get(f"/apps/{app_id}/config/attach").text
    assert "/app/config.json" in form and "notes.txt" not in form
    card = admin.post(f"/apps/{app_id}/config/attach", data={"path": "/app/config.json"})
    assert card.status_code == 200 and "debug" in card.text and "text-security" in card.text and "cfg." not in card.text
    fid = panel.db.fetchone("SELECT id FROM app_config_files")["id"]
    url = f"/apps/{app_id}/config/{fid}"

    res = admin.post(f"{url}/set", data={"key": key("debug"), "old": "false", "value": "true"})
    assert res.status_code == 200 and json.loads(node.files["/app/config.json"])["debug"] is True and node.restarts == []
    assert "debug" in json.loads(res.headers["HX-Trigger"])["toast"]["message"]
    admin.post(f"{url}/restart-mode", data={"restart": "1"})
    changed = admin.post(f"{url}/set", data={"key": key("port"), "old": "80", "value": "81"})
    assert 'data-previous="80"' in changed.text  # szybkie cofnięcie
    assert json.loads(node.files["/app/config.json"])["port"] == 81 and len(node.restarts) == 1
    assert admin.post(f"{url}/set", data={"key": key("port"), "old": "81", "value": "x"}).status_code == 400

    node.files["/app/config.json"] = '{"debug": true, "port": 90, "api_key": "tajne"}'  # aplikacja sama zmieniła plik
    stale = admin.post(f"{url}/set", data={"key": key("port"), "old": "81", "value": "82"})
    assert 'value="90"' in stale.text and json.loads(node.files["/app/config.json"])["port"] == 90

    assert "tajne" not in str(panel.db.fetchall("SELECT * FROM app_config_files"))  # wartości zostają tylko w pliku
    assert admin.post(f"{url}/detach").status_code == 200 and not panel.db.fetchall("SELECT * FROM app_config_files")


def test_big_file_asks_which_keys(setup):
    admin, panel, node, app_id = setup
    node.files["/app/big.yml"] = "".join(f"k{i}: {i}\n" for i in range(40))
    picker = admin.post(f"/apps/{app_id}/config/attach", data={"path": "/app/big.yml"}).text
    assert picker.count('name="key"') == 40
    fid = panel.db.fetchone("SELECT id FROM app_config_files")["id"]
    card = admin.post(f"/apps/{app_id}/config/{fid}/keys", data={"key": [key("k3"), key("k7")]}).text
    assert card.count('name="value"') == 2 and "k7" in card
    node.files["/app/big.yml"] = "k3: 3\n"
    assert "k7" in admin.get(f"/apps/{app_id}/config").text  # zniknął z pliku — karta mówi o tym, zamiast się wywrócić


def test_bad_files_and_foreign_rows(setup):
    admin, panel, node, app_id = setup
    node.files["/app/broken.json"] = '{"a": '
    for path in ("/app/broken.json", "/app/notes.txt"):
        assert admin.post(f"/apps/{app_id}/config/attach", data={"path": path}).status_code == 400
    other = panel.db.insert("app_config_files", app_id=999, path="/app/config.json", pinned=[], restart=0)
    assert admin.post(f"/apps/{app_id}/config/{other}/detach").status_code == 404
