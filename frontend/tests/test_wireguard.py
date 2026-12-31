"""Zakładka WireGuard: klienci, linki jednorazowe, uprawnienia bramki i przeniesienie jej z cudzej sieci."""

from __future__ import annotations

import time
from pathlib import Path

import httpx
import pytest

from deployra_common import wg
from deployra_common.jobs import Job, JobFailed
from deployra_panel.context import Panel
from deployra_panel.services import wireguard

SERVER_PRIV, SERVER_PUB = wg.genkey()
A_PRIV, A_PUB = wg.genkey()
PSK_A = wg.genpsk()

class FakeGateway:
    def __init__(self, comes_back: bool = True):
        self.comes_back, self.puts, self.enabled = comes_back, [], []
        self.version, self.unavailable = "3.2.2", None  # None = bramka może być serwerem

    async def put(self, path, json=None, **kw):
        self.puts.append(json)
        return {"configured": True, "up": json["enabled"], "error": None, "peers": []}

    async def post(self, path, json=None, **kw):
        self.enabled.append(json["enabled"])
        return {"configured": True, "up": json["enabled"], "error": None, "client_tunnels_suspended": ["hub"] if json["enabled"] else []}

    async def get(self, path, **kw):
        if path == "/api/update":
            return {"version": self.version}
        if self.version.startswith("1."):  # stara bramka: nie zna serwera WireGuard
            return {"detail": "Not Found"}
        on = bool(self.enabled and self.enabled[-1] and self.comes_back)
        return {"configured": True, "up": True, "peers": [{"public_key": A_PUB, "online": on}], "available": self.unavailable is None,
                "unavailable": self.unavailable}


@pytest.fixture
def world(panel: Panel, monkeypatch):
    node_id = panel.db.insert("nodes", name="Saturn", transport="direct", status="paired", api_url="http://saturn:2750",
                              proxy_address="1.2.3.4", secret=panel.sealer.seal(b"n" * 32))  # fmt: skip
    node, gateway = object(), FakeGateway()
    monkeypatch.setattr(Panel, "node_client", lambda self, n: node)
    monkeypatch.setattr(wireguard, "_gateway_client", lambda p, s: gateway)
    return panel, node_id, node, gateway


def make_server(panel, status="draft", **kw):
    sid = panel.db.insert("wg_servers", **{"name": "vpn", "gateway_id": 1, "iface": "wgsrv0", "private_key": panel.sealer.seal(SERVER_PRIV),
        "public_key": SERVER_PUB, "port": 30178, "host": "vpn.example.pl", "ipv4_cidr": "10.8.0.0/24", "ipv6_cidr": "fdcc:ad94:bacf:61a4::cafe:0/112",
        "nat": 1, "status": status, "origin": {"kind": "new"}, "created_at": "x", **kw})  # fmt: skip
    panel.db.insert("wg_clients", server_id=sid, name="telefon", ipv4="10.8.0.2", public_key=A_PUB, private_key=panel.sealer.seal(A_PRIV),
                    psk=panel.sealer.seal(PSK_A), enabled=1, created_at="x")  # fmt: skip
    return sid


@pytest.mark.anyio
async def test_clients_allocation_expiry_and_sync(world):
    panel, node_id, node, gateway = world
    sid = make_server(panel, status="active")
    srv = wireguard.server(panel, sid)
    cid = wireguard.create_client(panel, srv, "  nowy   laptop ", expires_at=time.time() - 1)
    c = panel.db.get("wg_clients", cid)
    assert (c["name"], c["ipv4"], c["ipv6"]) == ("nowy laptop", "10.8.0.3", "fdcc:ad94:bacf:61a4::cafe:3")
    assert A_PUB in {p["public_key"] for p in wireguard.payload(panel, srv)["peers"]}
    assert c["public_key"] not in {p["public_key"] for p in wireguard.payload(panel, srv)["peers"]}  # już wygasł

    await wireguard.expire_tick(panel)
    assert not panel.db.get("wg_clients", cid)["enabled"] and gateway.puts  # wygasły wyłączony i bramka zsynchronizowana


def test_one_time_link_works_once_without_login(client, panel):
    priv, pub = wg.genkey()
    sid = panel.db.insert("wg_servers", name="vpn", gateway_id=1, iface="wgsrv0", private_key=panel.sealer.seal(SERVER_PRIV), public_key=SERVER_PUB,
                          port=51820, host="vpn.example.pl", ipv4_cidr="10.8.0.0/24", nat=1, status="active", created_at="x")  # fmt: skip
    cid = panel.db.insert("wg_clients", server_id=sid, name="telefon", ipv4="10.8.0.2", public_key=pub, private_key=panel.sealer.seal(priv),
                          psk=panel.sealer.seal(PSK_A), enabled=1, created_at="x")  # fmt: skip
    token = wireguard.create_link(panel, panel.db.get("wg_clients", cid))
    first = client.get(f"/hooks/wg/{token}")
    assert first.status_code == 200 and f"PrivateKey = {priv}" in first.text and "telefon.conf" in first.headers["content-disposition"]
    assert client.get(f"/hooks/wg/{token}").status_code == 404
    assert client.get("/hooks/wg/nope").status_code == 404


def test_pages_render(admin, monkeypatch):
    panel = admin.app.state.panel
    monkeypatch.setattr(wireguard, "_gateway_client", lambda p, s: FakeGateway())
    assert admin.get("/wireguard").status_code == 200
    sid = panel.db.insert("wg_servers", name="vpn", gateway_id=1, iface="wgsrv0", private_key=panel.sealer.seal(SERVER_PRIV), public_key=SERVER_PUB,
                          port=51820, host="vpn.example.pl", ipv4_cidr="10.8.0.0/24", nat=1, status="draft", origin={"kind": "new"},
                          default_dns=["1.1.1.1"], created_at="x")  # fmt: skip
    assert admin.post(f"/wireguard/{sid}/clients", data={"name": "telefon", "expires": "2030-01-01"}).status_code == 204
    cid = wireguard.clients(panel, sid)[0]["id"]
    page = admin.get(f"/wireguard/{sid}")
    assert page.status_code == 200 and "telefon" in page.text and "2030-01-01" in page.text
    modal = admin.get(f"/wireguard/{sid}/clients/{cid}/show")
    assert modal.status_code == 200 and "<svg" in modal.text
    assert "/hooks/wg/" in admin.post(f"/wireguard/{sid}/clients/{cid}/link").text
    assert admin.post(f"/wireguard/{sid}/clients/{cid}/toggle").status_code == 204
    assert not panel.db.get("wg_clients", cid)["enabled"]


# --- czysta bramka bez NET_ADMIN: panel dopisuje uprawnienie w jej stacku ------------------------

PURE_STACK = (Path(__file__).resolve().parents[2] / "deploy" / "stacks" / "gateway-pure.yml").read_text(encoding="utf-8")
PINNED = """services:
  gateway:
    image: ghcr.io/pans4ge/deployra-wg:3.2.6   # przypięta
    container_name: deployra-saturn-gateway
    network_mode: host
    environment:
      DEPLOYRA_ROLE: "proxy"
    restart: unless-stopped
  nginx:
    image: nginx:stable-alpine
"""


def test_gateway_compose_adds_net_admin_and_keeps_comments():
    import yaml

    out = wireguard.gateway_compose(PURE_STACK, "deployra-gateway", "3.2.8")
    spec = yaml.safe_load(out)["services"]
    assert spec["deployra-gateway"]["cap_add"] == ["NET_ADMIN"] and "cap_add" not in spec["nginx"]
    assert spec["deployra-gateway"]["image"].endswith(":latest") and "czysta bramka" in out  # komentarze zostają
    pinned = yaml.safe_load(wireguard.gateway_compose(PINNED, "gateway", "3.2.8"))["services"]
    assert pinned["gateway"]["image"] == "ghcr.io/pans4ge/deployra-wg:3.2.8" and pinned["gateway"]["cap_add"] == ["NET_ADMIN"]
    assert pinned["nginx"]["image"] == "nginx:stable-alpine"
    merged = yaml.safe_load(wireguard.gateway_compose(PINNED.replace("    network_mode", "    cap_add: [NET_RAW]\n    network_mode"), "gateway", "3.2.8"))
    assert merged["services"]["gateway"]["cap_add"] == ["NET_RAW", "NET_ADMIN"]
    with pytest.raises(ValueError):
        wireguard.gateway_compose(PINNED, "brak", "3.2.8")


class FixNode:
    def __init__(self):
        self.stack = {"name": "deployra-gateway", "compose": PINNED, "env": {"A": "1"}}

    async def get(self, path, **kw):
        if path == "/api/containers":
            return [{"id": "ffff", "name": "inny"}, {"id": "abc123def456", "name": "deployra-saturn-gateway", "image": "ghcr.io/pans4ge/deployra-wg:3.2.6", "stack": "deployra-gateway",
                                                     "service": "gateway"}]  # fmt: skip
        assert path == "/api/stacks/deployra-gateway"
        return self.stack


class FixGateway(FakeGateway):
    def __init__(self, comes_back=True):
        super().__init__()
        self.unavailable, self.back = "no NET_ADMIN", comes_back

    async def get(self, path, **kw):
        if path == "/api/update":
            return {"version": "3.2.6", "container": "abc123def456"}
        return await super().get(path, **kw)


@pytest.mark.anyio
@pytest.mark.parametrize("comes_back", [True, False])
async def test_fix_gateway_rewrites_stack_and_waits(world, monkeypatch, comes_back):
    from deployra_panel.services import relay

    panel, node_id, _node, _gw = world
    node, gateway = FixNode(), FixGateway(comes_back)
    monkeypatch.setattr(Panel, "node_client", lambda self, n: node)
    monkeypatch.setattr(wireguard, "_gateway_client", lambda p, s: gateway)
    sent = []

    async def follow(client, path, body, job, prefix=""):
        sent.append((path, body))
        if comes_back:
            gateway.unavailable = None
        return {"status": "ok"}

    async def lost(p, s):
        return None if not comes_back else await FakeGateway.get(gateway, "/api/wg-server")

    monkeypatch.setattr(relay, "start_and_follow", follow)
    monkeypatch.setattr(wireguard, "live_status", lost)
    sid = panel.db.insert("wg_servers", name="vpn", gateway_id=1, iface="wgsrv0", private_key=panel.sealer.seal(SERVER_PRIV), public_key=SERVER_PUB,
                          port=51820, host="vpn.example.pl", ipv4_cidr="10.8.0.0/24", nat=1, status="draft", origin={"kind": "new"},
                          last_error="interfejs nie działa", created_at="x")  # fmt: skip
    job = Job("wireguard", "t")
    if comes_back:
        await wireguard.fix_gateway(panel, job, sid, wait=1)
        assert panel.db.get("wg_servers", sid)["last_error"] is None
        assert len(sent) == 1
    else:
        with pytest.raises(JobFailed):
            await wireguard.fix_gateway(panel, job, sid, wait=0.01)
        assert len(sent) == 2 and sent[1][1]["compose"] == PINNED  # przywrócony poprzedni stack
    path, body = sent[0]
    assert path == "/api/stacks/deployra-gateway?pull=true" and body["env"] == {"A": "1"}
    assert "cap_add: [NET_ADMIN]" in body["compose"] and "deployra-wg:" in body["compose"] and "deployra-wg:3.2.6" not in body["compose"]


def test_page_guides_through_missing_capability(admin, monkeypatch):
    panel = admin.app.state.panel
    gateway = FakeGateway()
    gateway.unavailable = "no NET_ADMIN"
    monkeypatch.setattr(wireguard, "_gateway_client", lambda p, s: gateway)
    sid = panel.db.insert("wg_servers", name="vpn", gateway_id=1, iface="wgsrv0", private_key=panel.sealer.seal(SERVER_PRIV), public_key=SERVER_PUB,
                          port=51820, host="vpn.example.pl", ipv4_cidr="10.8.0.0/24", nat=1, status="draft", origin={"kind": "new"},
                          last_error="Bramka nie uruchomiła serwera: interfejs nie działa", created_at="x")  # fmt: skip
    page = admin.get(f"/wireguard/{sid}").text
    assert f"/wireguard/{sid}/fix-gateway" in page and "cap_add: [NET_ADMIN]" in page
    assert "interfejs nie działa</div>" not in page  # jeden komunikat zamiast dwóch


@pytest.mark.anyio
async def test_fix_gateway_recreates_unmanaged_container(world, monkeypatch):
    panel, _node_id, _node, _gw = world
    gateway = FixGateway(comes_back=True)

    class UnmanagedNode:
        def __init__(self):
            self.posts = []
            self.peer_state = "running"

        async def get(self, path, **kw):
            if path == "/api/containers":
                return [{"id": "abc123def456", "name": "deployra-saturn-gateway", "image": "ghcr.io/pans4ge/deployra-wg:3.2.6", "stack": "headscale", "service": "gateway"}]
            if path.startswith("/api/stacks/"):
                raise RuntimeError("404: not managed by Deployra")
            if path == "/api/update/peers":
                return {"peers": [{"name": "deployra-saturn-gateway", "state": self.peer_state, "message": "pull failed"}]}
            raise AssertionError(path)

        async def post(self, path, json=None, **kw):
            self.posts.append((path, json))
            gateway.unavailable = None
            return {"name": "deployra-saturn-gateway", "component": "gateway", "target": json["version"]}

    node = UnmanagedNode()
    monkeypatch.setattr(Panel, "node_client", lambda self, n: node)
    monkeypatch.setattr(wireguard, "_gateway_client", lambda p, s: gateway)

    async def ready(p, s):
        return await FakeGateway.get(gateway, "/api/wg-server")

    monkeypatch.setattr(wireguard, "live_status", ready)
    sid = panel.db.insert("wg_servers", name="saturn", gateway_id=1, iface="wgsrv0", private_key=panel.sealer.seal(SERVER_PRIV),
                          public_key=SERVER_PUB, port=51820, host="saturn.example.pl", ipv4_cidr="10.8.0.0/24", nat=1,
                          status="draft", origin={"kind": "new"}, last_error="no NET_ADMIN", created_at="x")  # fmt: skip
    await wireguard.fix_gateway(panel, Job("wireguard", "t"), sid, wait=1)
    assert len(node.posts) == 1
    assert node.posts[0][0] == "/api/update/peer"
    assert node.posts[0][1]["container"] == "abc123def456"
    assert node.posts[0][1]["add_caps"] == ["NET_ADMIN"]
    assert panel.db.get("wg_servers", sid)["last_error"] is None

    # gdy pomocnik na węźle zgłosi błąd — przerywamy od razu z jego komunikatem
    node.peer_state = "error"
    gateway.unavailable = "no NET_ADMIN"
    with pytest.raises(JobFailed, match="pull failed"):
        await wireguard.fix_gateway(panel, Job("wireguard", "t"), sid, wait=1)


# --- bramka w sieci cudzego kontenera (na produkcji: wg-easy na saturnie) --------------------------

OWNER = "6c1b3bd6c193" + "0" * 52


class SharedNode:
    async def get(self, path, **kw):
        assert path == "/api/containers"
        return [{"id": OWNER, "name": "wg-easy", "image": "ghcr.io/wg-easy/wg-easy:15", "stack": "headscale", "network_mode": "headscale_wgnet"},
                {"id": "ecef57098d97", "name": "deployra-saturn-gateway", "image": "ghcr.io/pans4ge/deployra-wg:3.3.0", "stack": "deployra-gateway",
                 "network_mode": f"container:{OWNER}"},
                {"id": "6788f6c83fea", "name": "deployra-saturn-nginx", "image": "nginx:stable-alpine", "network_mode": f"container:{OWNER}"}]  # fmt: skip


class SharedGateway(FakeGateway):
    """Podaje o sobie ID właściciela sieci — tak widzi to kontener z `network_mode: container:…`."""

    def __init__(self, knows_defer=True):
        super().__init__()
        self.knows_defer, self.moved = knows_defer, False

    async def put(self, path, json=None, **kw):
        self.puts.append(json)
        return {"configured": True, "up": False, "error": None, "peers": [], **({"deferred": True} if self.knows_defer and json.get("defer") else {})}

    async def get(self, path, **kw):
        if path == "/api/update":
            return {"version": "3.3.0", "container": OWNER}
        return {"configured": True, "up": self.moved, "available": self.moved, "unavailable_code": None if self.moved else "no_net_admin", "peers": []}


@pytest.fixture
def shared(world, monkeypatch):
    from deployra_panel.services import relay

    panel, *_ = world
    gateway, calls = SharedGateway(), []
    monkeypatch.setattr(Panel, "node_client", lambda self, n: SharedNode())
    monkeypatch.setattr(wireguard, "_gateway_client", lambda p, s: gateway)
    outcome = {}

    async def follow(client, path, body, job, prefix=""):
        calls.append((path, body))
        gateway.moved = outcome.get("moved", True)
        if outcome.get("raises"):
            raise outcome["raises"]
        return {"status": "ok"}

    monkeypatch.setattr(relay, "start_and_follow", follow)
    return panel, gateway, calls, outcome


@pytest.mark.anyio
async def test_gateway_is_found_inside_a_foreign_network(shared):
    panel, *_ = shared
    found = await wireguard.shared_network(panel, wireguard.server(panel, make_server(panel)))
    assert (found["gateway"]["name"], found["owner"]["name"], found["node"]["name"]) == ("deployra-saturn-gateway", "wg-easy", "Saturn")


@pytest.mark.anyio
@pytest.mark.parametrize("lost", [False, True])
async def test_take_over_network_starts_the_server(shared, lost):
    """Także gdy panel w połowie stracił łączność z węzłem (łączył się przez ten VPN)."""
    panel, gateway, calls, outcome = shared
    if lost:
        outcome["raises"] = httpx.ConnectError("offline")
    sid = make_server(panel)
    await wireguard.take_over_network(panel, Job("wireguard", "t"), sid, wait=0.2)
    assert calls == [("/api/gateway/host-network", {"container": "ecef57098d97", "port": 30178, "iface": "wgsrv0"})]
    assert gateway.puts[0]["defer"] and gateway.puts[0]["enabled"] and gateway.puts[0]["peers"][0]["public_key"] == A_PUB
    assert wireguard.server(panel, sid)["status"] == "active"


@pytest.mark.anyio
async def test_take_over_network_reports_rollback(shared):
    from deployra_common.errors import CodedError

    panel, gateway, _calls, outcome = shared
    outcome.update(raises=CodedError("nikt nie wrócił", code="DPL-HOST-NETWORK"), moved=False)
    sid = make_server(panel)
    with pytest.raises(JobFailed, match="nikt nie wrócił"):
        await wireguard.take_over_network(panel, Job("wireguard", "t"), sid, wait=0.2)
    srv = wireguard.server(panel, sid)
    assert srv["status"] == "draft" and "nikt" in srv["last_error"] and gateway.puts[-1]["enabled"] is False  # nie wstanie sam później


@pytest.mark.anyio
async def test_take_over_network_needs_a_new_gateway(shared):
    panel, gateway, calls, _ = shared
    gateway.knows_defer = False
    with pytest.raises(JobFailed):
        await wireguard.take_over_network(panel, Job("wireguard", "t"), make_server(panel), wait=0.2)
    assert calls == [] and gateway.enabled == [False]


def test_page_offers_own_network_instead_of_start(admin, monkeypatch):
    panel = admin.app.state.panel
    panel.db.insert("nodes", name="Saturn", transport="direct", status="paired", api_url="http://saturn:2750", secret=panel.sealer.seal(b"n" * 32))
    monkeypatch.setattr(Panel, "node_client", lambda self, n: SharedNode())
    monkeypatch.setattr(wireguard, "_gateway_client", lambda p, s: SharedGateway())
    sid = make_server(panel)
    page = admin.get(f"/wireguard/{sid}").text
    assert f"/wireguard/{sid}/own-network" in page and f"/wireguard/{sid}/start" not in page and "/fix-gateway" not in page
    assert admin.post(f"/wireguard/{sid}/start").status_code == 400
    assert wireguard.server(panel, sid)["status"] == "draft"


def test_failed_start_does_not_stay_enabled(admin, monkeypatch):
    panel = admin.app.state.panel

    class Broken(FakeGateway):
        async def put(self, path, json=None, **kw):
            self.puts.append(json)
            return {"configured": True, "up": False, "error": "Address already in use"}

    gateway = Broken()
    monkeypatch.setattr(wireguard, "_gateway_client", lambda p, s: gateway)
    sid = make_server(panel)
    assert admin.post(f"/wireguard/{sid}/start").status_code == 400
    assert [p["enabled"] for p in gateway.puts] == [True, False]
    srv = wireguard.server(panel, sid)
    assert srv["status"] == "draft" and "Address already in use" in srv["last_error"]


def test_imported_never_expires(admin, monkeypatch):
    from datetime import datetime, timezone

    from deployra_panel.migrations import MIGRATIONS

    panel = admin.app.state.panel
    monkeypatch.setattr(wireguard, "_gateway_client", lambda p, s: FakeGateway())
    sid = make_server(panel, "active")
    cid = wireguard.clients(panel, sid)[0]["id"]
    far = datetime(9999, 12, 31, tzinfo=timezone.utc).timestamp()
    panel.db.update("wg_clients", cid, expires_at=far)
    page = admin.get(f"/wireguard/{sid}").text
    assert "9999" not in page and ">nigdy</button>" in page
    panel.db.execute(next(sql for sql in dict(MIGRATIONS)[43]("sqlite") if sql.startswith("UPDATE")))
    assert panel.db.get("wg_clients", cid)["expires_at"] is None
    admin.post(f"/wireguard/{sid}/clients/{cid}/expires", data={"expires": "9998-12-31"})
    assert panel.db.get("wg_clients", cid)["expires_at"] is None
    admin.post(f"/wireguard/{sid}/clients/{cid}/expires", data={"expires": "2090-01-02"})
    assert 'value="2090-01-02"' in admin.get(f"/wireguard/{sid}").text


class LiveGateway(FakeGateway):
    peer: dict = {}
    up = True

    async def get(self, path, **kw):
        return {"up": self.up, "peers": [{"public_key": A_PUB, **self.peer}]}


def test_client_alert_only_when_switched_on(admin, monkeypatch):
    import asyncio

    panel, gateway = admin.app.state.panel, LiveGateway()
    monkeypatch.setattr(wireguard, "_gateway_client", lambda p, s: gateway)
    sid = make_server(panel, "active")
    cid = wireguard.clients(panel, sid)[0]["id"]
    tick = lambda: asyncio.run(wireguard.watch_tick(panel))  # noqa: E731
    firing = lambda: panel.db.fetchall("SELECT message FROM alerts WHERE status = 'firing' AND rule = 'wg_client_offline'")  # noqa: E731

    gateway.peer = {"online": False, "latest_handshake": time.time() - 3600}
    tick()
    assert firing() == []  # bez dzwonka cisza
    assert admin.post(f"/wireguard/{sid}/clients/{cid}/watch").status_code == 204
    assert "60 min" in firing()[0]["message"] and "10.8.0.2" in firing()[0]["message"]
    tick()
    assert len(firing()) == 1
    gateway.up = False
    tick()
    assert len(firing()) == 1  # bramka milczy — nic nie wiadomo
    gateway.up, gateway.peer = True, {"online": True, "latest_handshake": time.time()}
    tick()
    assert firing() == []

    gateway.peer = {"online": False, "latest_handshake": None}  # po restarcie bramki handshake'i są wyzerowane
    tick()
    assert firing() == []
    wireguard._SINCE[cid] -= 700
    tick()
    assert len(firing()) == 1
    admin.post(f"/wireguard/{sid}/clients/{cid}/watch")  # wyłączenie dzwonka zamyka alert
    assert firing() == []


def test_mcp_lists_wireguard_without_keys(admin, monkeypatch):
    import asyncio
    import json

    from deployra_panel.services import mcp_server

    panel, gateway = admin.app.state.panel, LiveGateway()
    gateway.peer = {"online": True, "latest_handshake": time.time(), "endpoint": "1.1.1.1:5", "rx_bytes": 5, "tx_bytes": 7}
    monkeypatch.setattr(wireguard, "_gateway_client", lambda p, s: gateway)
    make_server(panel, "active")
    tool = mcp_server.registry._tools["deployra_list_wireguard"]
    out = asyncio.run(tool.handler(panel, {}, {}))
    assert out[0]["clients_online"] == 1 and out[0]["clients"][0]["ip"] == "10.8.0.2" and out[0]["endpoint"] == "vpn.example.pl:30178"
    text = json.dumps(out)
    for secret in (SERVER_PRIV, A_PRIV, PSK_A, "private", "psk"):
        assert secret not in text
    assert asyncio.run(tool.handler(panel, {}, {"online": False}))[0]["clients"] == []
    assert tool.permission is not None


class Keeper:
    """Bramka pamiętająca stan serwera; `fail` — interfejs nie wstaje."""

    def __init__(self, conf=None, up=False):
        self.conf, self.is_up, self.fail, self.calls = conf, up, None, []

    async def get(self, path, **_):
        if not self.conf:
            return {"configured": False, "available": True}
        return {"configured": True, "available": True, "enabled": self.conf["enabled"], "up": self.is_up,
                "public_key": wg.pubkey(self.conf["private_key"]), "peers": [{"public_key": p["public_key"]} for p in self.conf["peers"]]}  # fmt: skip

    async def put(self, path, json=None, **_):
        self.calls.append(json["enabled"])
        self.conf, self.is_up = json, json["enabled"] and not self.fail
        return {"error": self.fail, "up": self.is_up}

    async def delete(self, path, **_):
        self.calls.append("delete")
        self.conf, self.is_up = None, False


@pytest.fixture
def keeper(admin, monkeypatch):
    gateway = Keeper()

    async def alone(panel, srv):
        return None

    monkeypatch.setattr(wireguard, "_gateway_client", lambda p, s: gateway)
    monkeypatch.setattr(wireguard, "shared_network", alone)
    wireguard._RAISED.clear()
    return admin.app.state.panel, gateway


def minute(panel):
    import asyncio

    asyncio.run(wireguard.keep_up(panel))


def test_active_server_is_brought_back(keeper):
    panel, gateway = keeper
    sid = make_server(panel, "active")
    minute(panel)  # bramka zgubiła ustawienia
    assert gateway.calls == [True] and gateway.is_up
    minute(panel)
    assert gateway.calls == [True]
    gateway.is_up = False  # interfejs padł; kolejna próba dopiero po przerwie
    minute(panel)
    assert gateway.calls == [True]
    wireguard._RAISED.clear()
    minute(panel)
    assert gateway.calls == [True, True] and wireguard.server(panel, sid)["status"] == "active"


def test_running_draft_is_adopted_but_never_at_the_cost_of_clients(keeper):
    panel, gateway = keeper
    sid = make_server(panel, "draft")
    panel.db.update("wg_servers", sid, origin={"kind": "wg-easy"})
    srv = wireguard.server(panel, sid)
    minute(panel)
    assert gateway.calls == []  # import z wg-easy: tamten może jeszcze działać

    gateway.conf, gateway.is_up = wireguard.payload(panel, srv, enabled=True), True
    extra = {**gateway.conf["peers"][0], "public_key": wg.genkey()[1]}
    gateway.conf["peers"].append(extra)
    minute(panel)
    assert gateway.calls == []  # bramka ma klienta, którego panel nie zna
    gateway.conf["peers"].remove(extra)
    gateway.fail = "boom"
    minute(panel)
    assert gateway.calls == [True] and wireguard.server(panel, sid)["status"] == "draft"  # błąd nie wyłącza działającego
    gateway.fail, gateway.is_up = None, True
    wireguard._RAISED.clear()
    minute(panel)
    assert wireguard.server(panel, sid)["status"] == "active"


def test_foreign_server_and_duplicates_are_left_alone(keeper):
    panel, gateway = keeper
    make_server(panel, "stopped")
    gateway.conf, gateway.is_up = {"enabled": True, "private_key": wg.genkey()[0], "peers": []}, True
    minute(panel)
    assert gateway.calls == []
    gateway.conf = None
    make_server(panel, "draft")  # drugi import tego samego serwera
    minute(panel)
    assert gateway.calls == []


def test_no_stop_button_and_delete_cleans_the_gateway(admin, keeper):
    panel, gateway = keeper
    sid = make_server(panel, "stopped")
    minute(panel)  # zatrzymany w starszej wersji — teraz ma działać zawsze
    assert wireguard.server(panel, sid)["status"] == "active"
    page = admin.get(f"/wireguard/{sid}").text
    assert f"/wireguard/{sid}/stop" not in page and f"/wireguard/{sid}/start" not in page and "Zawsze włączony" in page
    assert admin.post(f"/wireguard/{sid}/stop").status_code in (404, 405)
    admin.post(f"/wireguard/{sid}/delete")
    assert gateway.calls[-1] == "delete" and wireguard.server(panel, sid) is None


def test_new_server_starts_at_once(admin, keeper):
    panel, gateway = keeper
    gw = panel.db.insert("gateway", name="g", role="proxy", status="paired", public_host="x", wg_enabled=0)
    form = {"name": "dom", "gateway_id": gw, "host": "vpn.example.pl"}
    sid = int(admin.post("/wireguard/new", data=form).headers["HX-Redirect"].split("/")[2])
    assert wireguard.server(panel, sid)["status"] == "active" and gateway.is_up
    gateway.conf, gateway.is_up, gateway.fail = None, False, "port zajęty"
    sid = int(admin.post("/wireguard/new", data={**form, "port": "51999"}).headers["HX-Redirect"].split("/")[2])
    assert wireguard.server(panel, sid)["status"] == "draft" and gateway.calls[-1] is False  # nie zostaje włączony
