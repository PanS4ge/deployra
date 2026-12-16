"""Dodawanie węzła jednym poleceniem: kod parowania w skrypcie, węzły za WireGuardem z internetem przez bramkę."""

import asyncio
import functools
import json

import httpx
import pytest

from deployra_common import pairing, wg
from deployra_common.client import RemoteError
from deployra_panel.services import external_wg, node_join, sync, wireguard


def sync_test(fn):
    @functools.wraps(fn)
    def run(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return run


def make_server(panel, **over):
    gw = panel.db.insert("gateway", name="cezary", role="proxy", status="paired", public_host="203.0.113.9", wg_enabled=0, api_url="http://x:1",
                         bootstrap_url="http://203.0.113.9:51821", secret=panel.sealer.seal(b"g" * 32))  # fmt: skip
    private, public = wg.genkey()
    row = {"name": "dom", "gateway_id": gw, "iface": "wgsrv0", "host": "203.0.113.9", "port": 51830, "private_key": panel.sealer.seal(private), "public_key": public,
           "ipv4_cidr": "10.9.0.0/24", "nat": 1, "status": "active", **over}  # fmt: skip
    return wireguard.server(panel, panel.db.insert("wg_servers", **row))


@pytest.fixture
def no_push(monkeypatch):
    async def nothing(panel, srv):
        return None

    monkeypatch.setattr(wireguard, "sync_if_active", nothing)


def test_direct_server_gets_one_command_with_the_code(admin, panel):
    res = admin.post("/nodes/join/direct", data={"name": "vps 2; rm -rf /", "address": "203.0.113.5:20001"})
    assert res.status_code == 204
    url = res.headers["HX-Redirect"]
    node = panel.node(int(url.split("/")[2]))
    assert node["api_url"] == "http://203.0.113.5:20001" and node["proxy_address"] == "203.0.113.5"
    page = admin.get(url).text
    code = panel.sealer.unseal(node["pair_secret"])
    assert pairing.normalize_code(code) == code and f"DEPLOYRA_PAIR_CODE={code}" in page and "DEPLOYRA_API_PORT=20001" in page
    assert "join." not in page.replace("/join/", "") and "wg-quick" not in page
    assert admin.get(f"/nodes/{node['id']}").headers.get("HX-Redirect", "").endswith("/join")  # węzeł w trakcie dodawania prowadzi do polecenia


@sync_test
async def test_shell_quotes_the_name(panel):
    node = panel.node(node_join.create_direct(panel, "a'; reboot; '", "203.0.113.5"))
    assert "-e 'DEPLOYRA_NAME=a'\"'\"'; reboot; '\"'\"''" in await node_join.script(panel, node)


@sync_test
async def test_server_behind_wireguard_gets_vpn_and_internet(panel):
    srv = make_server(panel)
    node = panel.node(node_join.create_behind_wg(panel, srv, "nas"))
    client = panel.db.get("wg_clients", node["external_wg"]["client"])
    assert node["api_url"] == f"http://{client['ipv4']}:2750" and node["proxy_address"] == client["ipv4"]
    script = await node_join.script(panel, node)
    assert "AllowedIPs = 0.0.0.0/0" in script and "Endpoint = 203.0.113.9:51830" in script and "PersistentKeepalive = 25" in script
    assert "ip -4 rule add from $S lookup main" in script  # sesja SSH, w której to wklejono, zostaje żywa
    assert "DNS =" not in script and "nameserver 1.1.1.1" in script  # wg-quick nie wymaga resolvconf
    assert f"DEPLOYRA_API_BIND={client['ipv4']}" in script  # API węzła tylko w tunelu
    assert script.index("wg-quick") < script.index("get.docker.com") < script.index("docker run")  # najpierw internet, potem pobieranie


@sync_test
async def test_without_internet_option_only_vpn_subnet_goes_through_tunnel(panel):
    srv = make_server(panel)
    script = await node_join.script(panel, panel.node(node_join.create_behind_wg(panel, srv, "nas", internet=False)))
    assert "AllowedIPs = 10.9.0.0/24" in script and "0.0.0.0/0" not in script and "resolv.conf" not in script
    no_nat = make_server(panel, nat=0, ipv4_cidr="10.10.0.0/24")  # serwer bez NAT-u nie wypuści nikogo do internetu
    assert panel.node(node_join.create_behind_wg(panel, no_nat, "x"))["external_wg"]["internet"] is False


def test_wg_page_needs_running_server_and_cleans_up_client(admin, panel, no_push):
    assert 'href="/wireguard"' in admin.get("/nodes/add?mode=wg").text
    srv = make_server(panel)
    assert "/nodes/join/wg" in admin.get("/nodes/add?mode=wg").text
    res = admin.post("/nodes/join/wg", data={"name": "nas", "server_id": srv["id"], "internet": "1"})
    node_id = int(res.headers["HX-Redirect"].split("/")[2])
    page = admin.get(f"/nodes/{node_id}/join")
    assert page.status_code == 200 and "/etc/wireguard/wgdeployra.conf" in page.text and page.text.count("PrivateKey = ") >= 2  # w poleceniu i osobno
    assert len(wireguard.clients(panel, srv["id"])) == 1
    admin.post(f"/nodes/{node_id}/delete")
    assert panel.node(node_id) is None and wireguard.clients(panel, srv["id"]) == []


@sync_test
async def test_pairing_waits_finishes_or_asks_for_code(panel, monkeypatch):
    node = panel.node(node_join.create_direct(panel, "vps", "203.0.113.5"))
    answers = [httpx.ConnectError("nic"), RemoteError(502, "start"), RemoteError(403, "zły kod")]

    async def pair(panel, node, code=None):
        raise answers.pop(0)

    monkeypatch.setattr(sync, "pair_node", pair)
    assert await node_join.try_pair(panel, node) == "waiting"
    assert await node_join.try_pair(panel, node) == "waiting"
    assert await node_join.try_pair(panel, node) == "rejected"
    node = panel.node(node["id"])
    assert node["pair_secret"] is None  # kolejne próby tylko zablokowałyby parowanie na węźle
    assert await node_join.try_pair(panel, node) == "rejected" and not answers


def test_status_shows_vpn_state_and_offers_to_connect_gateway(admin, panel, no_push, monkeypatch):
    srv = make_server(panel)
    other = panel.db.insert("gateway", name="oracle1", role="proxy", status="paired", public_host="1.2.3.4", wg_enabled=0, api_url="http://y:1",
                            bootstrap_url="http://1.2.3.4:51821", secret=panel.sealer.seal(b"o" * 32))  # fmt: skip
    node_id = node_join.create_behind_wg(panel, srv, "nas")
    panel.db.update("nodes", node_id, gateway_id=other)
    key = panel.db.get("wg_clients", panel.node(node_id)["external_wg"]["client"])["public_key"]
    live = {"peers": []}

    async def status(panel, srv):
        return live

    async def check(panel, node):
        return {"panel": False, "gateway": {"name": "oracle1", "ok": False}}

    async def waiting(panel, node):
        return "waiting"

    monkeypatch.setattr(wireguard, "live_status", status)
    monkeypatch.setattr(external_wg, "check", check)
    monkeypatch.setattr(node_join, "try_pair", waiting)
    assert "join/connect" not in admin.get(f"/nodes/{node_id}/join/status").text
    live["peers"] = [{"public_key": key, "online": True}]
    page = admin.get(f"/nodes/{node_id}/join/status").text
    assert f"/nodes/{node_id}/join/connect" in page and "oracle1" in page and "join." not in page

    sent = []

    class Gateway:
        async def put(self, path, json=None, **kwargs):
            sent.append((path, json))
            return {"error": None, "routes": json["routes"]}

    monkeypatch.setattr(type(panel), "client_for_gateway", lambda self, gw: Gateway())
    assert admin.post(f"/nodes/{node_id}/join/connect").status_code == 200
    assert admin.post(f"/nodes/{node_id}/join/connect").status_code == 200
    path, body = sent[0]
    assert path == f"/api/external-wg/wgsrv-{srv['id']}" and body["routes"] == ["10.9.0.0/24"] and "AllowedIPs = 10.9.0.0/24" in body["config"]
    assert len(wireguard.clients(panel, srv["id"])) == 2  # węzeł i bramka; drugie kliknięcie nie tworzy kolejnego klienta
    assert "PrivateKey" not in json.dumps(panel.node(node_id), default=str)


@pytest.mark.parametrize(("address", "ports", "api", "entry"), [
    ("203.0.113.5", "", 2750, None),
    ("203.0.113.5", "20101, 30101, 40101", 20101, 30101),
    ("203.0.113.5:30101", "20101 30101", 30101, 20101),  # port węzła wskazany w adresie
    ("203.0.113.5:20101", "30101", 20101, 30101),
    ("203.0.113.5", "40000-40009", 40000, 40001),
    ("203.0.113.5:40000", "40000-40009", 40000, 40001),
])  # fmt: skip
def test_listed_open_ports(panel, address, ports, api, entry):
    node = panel.node(node_join.create_direct(panel, "frog", address, ports=ports))
    assert node["api_url"] == f"http://203.0.113.5:{api}" and node["ingress_port"] == entry and node["proxy_address"] == "203.0.113.5"


def test_one_port_points_to_wireguard(admin, panel):
    base = {"name": "x", "address": "203.0.113.5"}
    for bad in ({"ports": "20101"}, {"address": "203.0.113.5:20101", "ports": "20101"}, {"ports": "99999, 1"}, {"ports": "brak"}):
        assert admin.post("/nodes/join/direct", data={**base, **bad}).status_code == 400, bad
    assert panel.db.all("nodes") == []
    page = admin.get(admin.post("/nodes/join/direct", data={**base, "ports": "20101,30101"}).headers["HX-Redirect"]).text
    assert "DEPLOYRA_API_PORT=20101" in page and "port 30101" in page


@sync_test
async def test_shared_port_opens_after_pairing(panel, monkeypatch):
    from deployra_panel.services import node_ingress

    calls, error = [], []

    async def enable(panel, node, port):
        calls.append((node["id"], port))
        if error:
            raise ValueError(error[0])
        panel.db.update("nodes", node["id"], ingress_secret="x")
        return {"port": port}

    monkeypatch.setattr(node_ingress, "enable", enable)
    node = panel.node(node_join.create_direct(panel, "frog", "203.0.113.5", ports="20101, 30101"))
    assert not node_ingress.enabled(node)  # przed włączeniem nic nie idzie tym portem
    job = node_join.open_entry(panel, node)
    async for _ in job.follow():
        pass
    assert job.status == "ok" and calls == [(node["id"], 30101)]
    assert node_join.open_entry(panel, panel.node(node["id"])) is None  # ponowne parowanie nic nie zmienia
    assert node_join.open_entry(panel, panel.node(node_join.create_direct(panel, "b", "203.0.113.6"))) is None

    error.append("port zajęty")
    other = panel.node(node_join.create_direct(panel, "c", "203.0.113.7", ports="1001, 1002"))
    job = node_join.open_entry(panel, other)
    async for _ in job.follow():
        pass
    assert job.status == "error" and panel.node(other["id"])["ingress_port"] is None
