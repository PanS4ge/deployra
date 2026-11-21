import pytest
from unittest.mock import AsyncMock


def test_proxy_hosts_new_prefills_from_query_params(admin):
    panel = admin.app.state.panel
    node = panel.db.insert("nodes", name="worker-1", transport="wireguard", status="paired", tunnel_ip="10.66.0.2")

    # Call /proxy/hosts/new with query params from a container
    res = admin.get(f"/proxy/hosts/new?node_id={node}&port=8096&hint=jellyfin-app&domain=media.example.com")
    assert res.status_code == 200
    html = res.text
    # Port is prefilled
    assert "8096" in html
    # Suggested template is detected from hint
    assert "jellyfin" in html
    # Domain is prefilled
    assert "media.example.com" in html


def test_proxy_node_containers_endpoint(admin, monkeypatch):
    panel = admin.app.state.panel
    node_id = panel.db.insert("nodes", name="worker-1", transport="wireguard", status="paired", tunnel_ip="10.66.0.2")
    node = panel.db.get("nodes", node_id)

    class MockNodeClient:
        async def get(self, path):
            if path == "/api/containers":
                return [
                    {
                        "id": "c123456789012345",
                        "name": "nextcloud",
                        "image": "nextcloud:latest",
                        "state": "running",
                        "ports": [{"host": 8080, "container": 80, "proto": "tcp"}],
                    },
                    {
                        "id": "c999999999999999",
                        "name": "api-service",
                        "image": "my-api:1.0",
                        "state": "running",
                        "ports": [{"host": 3000, "container": 3000, "proto": "tcp"}],
                    },
                ]
            return []

    monkeypatch.setattr(panel, "node_client", lambda n: MockNodeClient())

    res = admin.get(f"/proxy/api/node-containers?node_id={node_id}")
    assert res.status_code == 200
    html = res.text
    assert "nextcloud" in html
    assert ":8080" in html
    assert "api-service" in html
    assert ":3000" in html
    assert "nextcloud:latest" in html


def test_container_detail_shows_connected_proxy(admin, monkeypatch):
    panel = admin.app.state.panel
    node_id = panel.db.insert("nodes", name="worker-1", transport="wireguard", status="paired", tunnel_ip="10.66.0.2")
    node = panel.db.get("nodes", node_id)

    # Insert a proxy site pointing to node_id on port 8080
    panel.db.insert("sites", kind="proxy", domains=["cloud.example.com"], enabled=1,
                    target={"type": "node", "node_id": node_id, "port": 8080, "scheme": "http"})

    class MockNodeClient:
        async def get(self, path, params=None):
            if "/api/containers/c123" in path:
                return {
                    "Id": "c123456789012345",
                    "Name": "/nextcloud",
                    "State": {"Running": True, "Status": "running", "StartedAt": "2026-01-01T00:00:00Z"},
                    "Config": {"Image": "nextcloud:latest"},
                    "HostConfig": {"RestartPolicy": {"Name": "always"}},
                    "RestartCount": 0,
                    "NetworkSettings": {
                        "Ports": {"80/tcp": [{"HostIp": "0.0.0.0", "HostPort": "8080"}]}
                    },
                    "Mounts": [],
                }
            return {}

    monkeypatch.setattr(panel, "node_client", lambda n: MockNodeClient())
    monkeypatch.setattr("deployra_panel.routes.docker._client", lambda p, n: MockNodeClient())

    res = admin.get(f"/nodes/{node_id}/containers/c123")
    assert res.status_code == 200
    html = res.text
    assert "cloud.example.com" in html
    assert "Podłącz domenę" in html
