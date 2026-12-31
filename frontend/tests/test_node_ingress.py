"""Wejście węzła: jeden port na węźle, nginx rozprowadza ruch po domenie do kontenerów aplikacji."""

from __future__ import annotations

import pytest

from deployra_common.client import RemoteError
from deployra_common.schemas import AppSpec
from deployra_panel.context import Panel
from deployra_panel.services import deploy, node_ingress, proxy_state


class FakeNode:
    def __init__(self, fail: Exception | None = None):
        self.fail, self.puts, self.deletes = fail, [], 0

    async def put(self, path, json=None, **kw):
        if self.fail:
            raise self.fail
        self.puts.append((path, json))
        return {"ok": True, "port": json["port"], "routes": len(json["routes"])}

    async def delete(self, path, **kw):
        self.deletes += 1
        return {"ok": True}


@pytest.fixture
def world(panel: Panel, monkeypatch):
    node_id = panel.db.insert("nodes", name="neptun", transport="direct", status="paired", api_url="http://neptun.example.com:40123",
                              proxy_address="135.181.211.5", secret=panel.sealer.seal(b"n" * 32))  # fmt: skip
    web = AppSpec(slug="whytpy", source={"kind": "runtime", "runtime": "php"}, container_port=80, domains=["whytpy.pl"])
    app_id = deploy.create_app_row(panel, "whytpy", node_id, web, {})
    bot = AppSpec(slug="bot", source={"kind": "runtime", "runtime": "python-script"})
    deploy.create_app_row(panel, "bot", node_id, bot, {})  # bez domeny — nie przez wejście
    site_id = panel.db.insert("sites", kind="proxy", app_id=app_id, source="app", domains=["whytpy.pl"], enabled=1, ssl_forced=0,
                              http2=1, hsts=0, hsts_subdomains=0, block_exploits=1, websockets=1, caching=0, trust_forwarded_proto=1,
                              target={"type": "node", "node_id": node_id, "port": 20001, "scheme": "http", "path": ""})  # fmt: skip
    node = FakeNode()
    monkeypatch.setattr(Panel, "node_client", lambda self, n: node)

    async def push(p):
        return {"ok": True, "status": "applied", "message": "ok"}

    monkeypatch.setattr(proxy_state, "push", push)
    return panel, node_id, site_id, node


@pytest.mark.anyio
async def test_enable_routes_apps_through_one_port(world):
    panel, node_id, site_id, node = world
    res = await node_ingress.enable(panel, panel.node(node_id), 20200)
    assert res["port"] == 20200 and res["routes"] == 1
    path, body = node.puts[0]
    assert path == "/api/ingress" and body["routes"] == [{"domains": ["whytpy.pl"], "upstream": "app-whytpy:80"}]
    secret = body["secret"]

    nodes = {n["id"]: n for n in panel.db.all("nodes")}
    site = proxy_state.site_model(panel, panel.db.get("sites", site_id), nodes)
    assert (site.upstream.host, site.upstream.port) == ("135.181.211.5", 20200)  # bramka → jeden port węzła
    assert site.locations[0].path == "/" and secret in site.locations[0].advanced  # z tajnym nagłówkiem

    await node_ingress.enable(panel, panel.node(node_id), 20300)
    assert node.puts[-1][1]["secret"] == secret  # zmiana portu nie zmienia sekretu

    await node_ingress.disable(panel, panel.node(node_id))
    plain = proxy_state.site_model(panel, panel.db.get("sites", site_id), {n["id"]: n for n in panel.db.all("nodes")})
    assert plain.upstream.port == 20001 and not plain.locations and node.deletes == 1  # z powrotem na port aplikacji


@pytest.mark.anyio
async def test_enable_rolls_back_when_node_refuses(world):
    panel, node_id, site_id, node = world
    node.fail = RemoteError(404, "Not Found")
    with pytest.raises(ValueError, match="3.1"):
        await node_ingress.enable(panel, panel.node(node_id), 20200)
    assert not panel.node(node_id)["ingress_port"]  # stary węzeł — nic nie przepięte


def test_settings_card(admin, world):
    panel, node_id, site_id, node = world
    page = admin.get(f"/nodes/{node_id}/settings").text
    assert f"/nodes/{node_id}/ingress" in page and "nodes.ingress" not in page
