"""Lista stron, których cel nie odpowiada: przyczyna zamiast gołego 502 i hurtowe wyłączanie."""

import time

from deployra_panel.services import proxy_health, proxy_state, resources, wireguard
from test_wireguard import A_PUB, make_server

HTML = {"HX-Request": ""}


class Gateway:
    """Odpowiada tylko 10.8.0.11; klient A tunelu jest offline."""

    online = False
    silent = False

    async def post(self, path, json=None, **_):
        if self.silent:
            import httpx

            raise httpx.ConnectError("brak")
        return {"results": {i["id"]: ({"status": 200, "ok": True, "ms": 5} if "//10.8.0.11:" in i["url"] else {"status": None, "error": "timeout"})
                            for i in json["items"]}}  # fmt: skip

    async def get(self, path, **_):
        return {"tunnels": []} if path == "/api/external-wg" else {
            "up": True, "peers": [{"public_key": A_PUB, "online": self.online, "latest_handshake": time.time() - 7200}]}  # fmt: skip

    async def put(self, path, json=None, **_):
        return {"ok": True}


async def _ok(panel):
    return {"ok": True, "status": "ok", "message": ""}


def site(panel, domain, host, port=80, **extra):
    return panel.db.insert("sites", kind="proxy", domains=[domain], target={"type": "address", "host": host, "port": port}, **extra)


def setup(admin, monkeypatch):
    panel, gateway = admin.app.state.panel, Gateway()
    proxy_health._cache.clear()
    monkeypatch.setattr(panel, "gateway_client", lambda: gateway)
    monkeypatch.setattr(wireguard, "_gateway_client", lambda p, s: gateway)
    monkeypatch.setattr(proxy_state, "push", _ok)
    sid = make_server(panel, "active")
    client = next(c for c in wireguard.clients(panel, sid) if c["public_key"] == A_PUB)
    return panel, gateway, client


def test_grouped_by_reason(admin, monkeypatch):
    panel, gateway, client = setup(admin, monkeypatch)
    node = panel.db.insert("nodes", name="oracle1", api_url="https://203.0.113.9:9100", transport="direct", status="paired")
    site(panel, "ok.example.com", "10.8.0.11")
    site(panel, "a.example.com", client["ipv4"])
    site(panel, "b.example.com", client["ipv4"], 81)
    site(panel, "obcy.example.com", "10.8.0.250")
    site(panel, "dom.example.com", "192.168.1.5")
    panel.db.insert("sites", kind="proxy", domains=["node.example.com"], target={"type": "node", "node_id": node, "port": 20001})
    site(panel, "off.example.com", "10.8.0.250", enabled=0)
    resources.LATEST.pop(node, None)

    assert "/proxy/down/list" in admin.get("/proxy/down", headers=HTML).text
    page = admin.get("/proxy/down/list").text
    assert f"{client['name']} jest offline w VPN" in page and page.index("offline w VPN") < page.index("10.8.0.250")  # największa grupa pierwsza
    assert "Adres 10.8.0.250 nie należy do żadnego klienta VPN" in page and "192.168.1.5 nie odpowiada" in page
    assert "Węzeł oracle1 nie odpowiada" in page
    assert "ok.example.com" not in page and "off.example.com" not in page

    proxy_health._cache.clear()
    gateway.online = True
    resources.LATEST[node] = {"ts": time.time(), "docker": {"ok": True}}
    page = admin.get("/proxy/down/list").text
    assert f"{client['name']} jest w VPN, ale usługa nie odpowiada" in page and "Węzeł oracle1 działa, ale aplikacja" in page
    resources.LATEST.pop(node, None)

    proxy_health._cache.clear()
    gateway.silent = True
    assert "Bramka nie odpowiada" in admin.get("/proxy/down/list").text  # nie „wszystko działa”


def test_bulk_actions_touch_only_selected(admin, monkeypatch):
    panel, _, client = setup(admin, monkeypatch)
    one, two, other = (site(panel, f"{n}.example.com", client["ipv4"]) for n in "abc")
    state = lambda i: panel.db.get("sites", i)  # noqa: E731
    assert admin.post("/proxy/down/disable", data={"ids": [one, two]}).status_code == 204
    assert not state(one)["enabled"] and not state(two)["enabled"] and not state(one)["archived"] and state(other)["enabled"]
    admin.post("/proxy/down/archive", data={"ids": [two]})
    assert state(two)["archived"] and not state(two)["enabled"]
    app_id = panel.db.insert("apps", name="x", slug="x", kind="image", spec={}, status="running", node_id=panel.db.insert("nodes", name="n", transport="direct", status="paired"), created_at="2026-01-01")
    panel.db.update("sites", other, app_id=app_id)
    admin.post("/proxy/down/delete", data={"ids": [one, other]})
    assert state(one) is None and state(other)  # strona aplikacji zostaje
    assert "Nic nie zaznaczono" in admin.post("/proxy/down/disable", data={}).headers["HX-Trigger"].encode().decode("unicode_escape")
    assert admin.post("/proxy/down/bzdura", data={"ids": [other]}).status_code == 404
