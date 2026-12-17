"""Proxmox po SSH w panelu: karta w ustawieniach węzła, podłączenie po akceptacji odcisku, terminal za uprawnieniem i hasłem."""

from __future__ import annotations

import pytest
from starlette.websockets import WebSocketDisconnect

from deployra_common.client import RemoteError
from deployra_common.passwords import hash_password
from deployra_panel.context import Panel

PRINT = "SHA256:abcdef"


class FakeNode:
    def __init__(self):
        self.connected, self.calls, self.fail = None, [], None

    def info(self):
        return {"version": "4.2.0", "proxmox": bool(self.connected), "proxmox_ssh": self.connected, "endpoints": []}

    async def get(self, path, **kw):
        if self.fail:
            raise RemoteError(409, self.fail)
        if path == "/api/info":
            return self.info()
        if path == "/api/proxmox/entities":
            return [{"kind": "lxc", "vmid": 101, "name": "pihole", "status": "running", "has_docker": False, "cores": 1, "memory_mb": 512,
                     "ip": "192.168.1.53", "ostype": "debian", "disk": ""}]  # fmt: skip
        return {"public_key": "ssh-ed25519 AAAAklucz deployra-node", "connected": self.connected}

    async def post(self, path, json=None, **kw):
        self.calls.append((path, json))
        if path.endswith("/hostkey"):
            return {"fingerprint": PRINT}
        self.connected = {"host": json["host"], "port": json["port"], "fingerprint": json["fingerprint"], "error": None}
        return {"lxc": 1, "qemu": 0, "docker": 0}

    async def delete(self, path, **kw):
        self.connected = None
        return {"ok": True}


@pytest.fixture
def world(admin, monkeypatch):
    panel, node = admin.app.state.panel, FakeNode()
    node_id = panel.db.insert("nodes", name="dom", transport="tunnel", api_url="http://10.66.0.2:2750", status="paired", secret="x",
                              info=node.info())  # fmt: skip
    monkeypatch.setattr(Panel, "node_client", lambda self, n: node)
    return panel, node_id, node


def test_connect_flow(admin, world):
    panel, node_id, node = world
    assert f'hx-get="/nodes/{node_id}/proxmox/ssh"' in admin.get(f"/nodes/{node_id}/settings", headers={"HX-Request": ""}).text
    card = admin.get(f"/nodes/{node_id}/proxmox/ssh").text
    assert "AAAAklucz" in card and "authorized_keys" in card
    shown = admin.post(f"/nodes/{node_id}/proxmox/ssh/hostkey", data={"host": " 192.168.1.10 ", "port": "22"}).text
    assert PRINT in shown and 'value="192.168.1.10"' in shown
    done = admin.post(f"/nodes/{node_id}/proxmox/ssh/connect", data={"host": "192.168.1.10", "port": "22", "fingerprint": PRINT})
    assert done.status_code == 204 and done.headers["HX-Redirect"] == f"/nodes/{node_id}/proxmox"
    assert node.calls[-1] == ("/api/proxmox/ssh/connect", {"host": "192.168.1.10", "port": 22, "fingerprint": PRINT})

    page = admin.get(f"/nodes/{node_id}/proxmox", headers={"HX-Request": ""}).text  # zakładka działa od razu po podłączeniu
    assert "pihole" in page and f"/nodes/{node_id}/proxmox/ssh/terminal" in page
    node.fail = "Brak połączenia SSH z 192.168.1.10"
    assert node.fail in admin.get(f"/nodes/{node_id}/proxmox", headers={"HX-Request": ""}).text  # błąd zamiast pustej listy
    node.fail = None
    assert "root@192.168.1.10" in admin.get(f"/nodes/{node_id}/proxmox/ssh").text
    admin.post(f"/nodes/{node_id}/proxmox/ssh/disconnect")
    assert not panel.node(node_id)["info"]["proxmox_ssh"]


def test_old_node_says_which_version(admin, world):
    panel, node_id, _ = world
    panel.db.update("nodes", node_id, info={"version": "4.1.0"})
    card = admin.get(f"/nodes/{node_id}/proxmox/ssh").text
    assert "4.2.0" in card and "authorized_keys" not in card


def test_terminal_needs_connection_and_fresh_password(admin, world):
    panel, node_id, node = world
    url = f"/nodes/{node_id}/proxmox/ssh"
    assert admin.get(f"{url}/terminal").headers["HX-Redirect"].endswith("#proxmox")
    admin.post(f"{url}/connect", data={"host": "192.168.1.10", "port": "22", "fingerprint": PRINT})
    assert 'name="to" value="proxmox"' in admin.get(f"{url}/terminal", headers={"HX-Request": ""}).text
    with pytest.raises(WebSocketDisconnect) as refused, admin.websocket_connect(f"{url}/ws"):
        pass
    assert refused.value.code == 4428
    back = admin.post(f"/nodes/{node_id}/ssh/reauth", data={"password": "bardzo-tajne", "to": "proxmox"})
    assert back.headers["HX-Redirect"] == f"{url}/terminal"
    assert f"{url}/ws" in admin.get(f"{url}/terminal", headers={"HX-Request": ""}).text
    with pytest.raises(WebSocketDisconnect) as foreign, admin.websocket_connect(f"{url}/ws", headers={"origin": "https://zly.example"}):
        pass
    assert foreign.value.code == 4403


def test_account_without_ssh_permission(client, admin, world):
    panel, node_id, node = world
    panel.db.insert("users", email="viewer@example.com", password_hash=hash_password("viewer-pass-1"), permissions="", created_at="x",
                    undeletable=0)  # fmt: skip
    client.post("/login", data={"email": "viewer@example.com", "password": "viewer-pass-1"})
    url = f"/nodes/{node_id}/proxmox/ssh"
    assert client.get(url).status_code == 403 and client.get(f"{url}/terminal").status_code == 403
    assert client.post(f"{url}/connect", data={"host": "h", "fingerprint": PRINT}).status_code == 403 and not node.calls
    with pytest.raises(WebSocketDisconnect) as refused, client.websocket_connect(f"{url}/ws"):
        pass
    assert refused.value.code == 4401
