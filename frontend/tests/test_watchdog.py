"""Panel daje bramkom znak życia, a one powiadamiają, gdy zamilknie."""

import base64
import json
import time

import httpx
import pytest

from deployra_common.client import RemoteError
from deployra_panel.services import notify, updates, watchdog, webpush


class Gateway:
    """Bramka od strony API: pamięta ustawienia i zapisuje wywołania."""

    def __init__(self):
        self.revision, self.config, self.calls, self.old, self.down, self.returned = "", None, [], False, False, None

    async def post(self, path, json=None, **_):
        self._check()
        self.calls.append((path, json))
        if path.endswith("/test"):
            return {"results": [{"id": r["id"], "name": r["name"], "error": "HTTP 404" if r["name"] == "zły" else None} for r in json["requests"]]}
        returned, self.returned = self.returned, None
        return {"revision": self.revision, "returned": returned, "errors": {}}

    async def put(self, path, json=None, **_):
        self._check()
        self.calls.append((path, json))
        self.revision, self.config = json["revision"], json
        return {"revision": self.revision}

    def _check(self):
        if self.old:
            raise RemoteError(404, "Not Found")
        if self.down:
            raise httpx.ConnectError("down")

    def puts(self):
        return [body for path, body in self.calls if path == "/api/watchdog"]


@pytest.fixture(autouse=True)
def no_background_loop(monkeypatch):
    """Pętla panelu wysłałaby znak życia sama, 10 s po starcie, czyli na wolnym komputerze w środku testu."""

    async def loop(_panel):
        return None

    monkeypatch.setattr(watchdog, "loop", loop)


@pytest.fixture
def world(admin, monkeypatch):
    panel = admin.app.state.panel
    watchdog.STATUS.clear()
    watchdog.HEARTBEAT.clear()
    gateways = {}
    for name, role in (("hub", "hub"), ("krawędź", "edge")):
        gw_id = panel.db.insert("gateway", name=name, role=role, status="paired", secret=panel.sealer.seal(b"s" * 32), api_url="http://10.66.0.1:2751")
        gateways[gw_id] = Gateway()
    monkeypatch.setattr(panel, "client_for_gateway", lambda gw: gateways[gw["id"]])

    async def allow(url):
        if "169.254" in url:
            raise ValueError("zablokowany")

    monkeypatch.setattr(watchdog, "check_url", allow)
    channel = notify.save_channel(panel, "Rozmowa", "telegram", {"token": "123:TAJNY", "chat_id": "42"})
    mail = notify.save_channel(panel, "Poczta", "email", {"host": "smtp.example.com", "port": "25", "security": "none", "sender": "a@example.com", "to": "b@example.com"})
    return admin, panel, gateways, channel, mail


def save(client, **data):
    return client.post("/settings/alerts/watchdog", data={"minutes": "5", **data})


def body(request):
    return json.loads(base64.b64decode(request["body"]))


def test_settings_reach_the_gateways_once(world):
    client, panel, gateways, channel, _ = world
    assert save(client, enabled="1", channels=[str(channel)]).status_code == 204
    hub, edge = gateways.values()
    assert len(hub.puts()) == 1 and hub.config["minutes"] == 5
    down, up = hub.config["down"][0], hub.config["up"][0]
    assert down["url"] == "https://api.telegram.org/bot123:TAJNY/sendMessage" and down["id"] == str(channel) == up["id"]
    assert down["headers"]["Content-Type"] == "application/json"
    assert "hub" in body(down)["text"] and "nie odpowiada" in body(down)["text"] and "znowu działa" in body(up)["text"]
    assert "krawędź" in body(edge.config["down"][0])["text"]
    client.post("/settings/alerts/watchdog", data={"minutes": "5", "enabled": "1", "channels": [str(channel)]})
    assert len(hub.puts()) == 1  # nic się nie zmieniło, więc idzie tylko znak życia
    notify.save_channel(panel, "Rozmowa", "telegram", {"token": "123:NOWY", "chat_id": "42"}, channel)
    assert save(client, enabled="1", channels=[str(channel)], minutes="10").status_code == 204
    assert len(hub.puts()) == 2 and "NOWY" in hub.config["down"][0]["url"]
    saved = json.dumps(panel.db.setting("watchdog"))
    assert "TAJNY" not in saved and "NOWY" not in saved


@pytest.mark.anyio
async def test_switching_off_clears_the_gateway_and_stops_talking(world):
    client, panel, gateways, channel, _ = world
    hub_id, edge_id = gateways
    panel.db.set_setting("watchdog", {"enabled": True, "minutes": 5, "channels": [channel], "gateways": [edge_id]})
    await watchdog.beat(panel)
    assert gateways[edge_id].revision and not gateways[hub_id].puts()  # pilnuje tylko wybrana
    panel.db.set_setting("watchdog", {"enabled": False, "channels": [channel]})
    await watchdog.beat(panel)
    assert gateways[edge_id].puts()[-1] == {"revision": "", "minutes": 5}
    calls = len(gateways[edge_id].calls)
    await watchdog.beat(panel)
    assert len(gateways[edge_id].calls) == calls


@pytest.mark.anyio
async def test_lost_settings_old_gateway_and_break(world):
    _, panel, gateways, channel, _ = world
    hub, edge = gateways.values()
    panel.db.set_setting("watchdog", {"enabled": True, "minutes": 5, "channels": [channel]})
    edge.old = True
    await watchdog.beat(panel)
    assert [s["state"] for s in watchdog.STATUS.values()] == ["ok", "old"]
    hub.revision, hub.returned = "", {"since": time.time() - 600, "until": time.time()}  # bramka straciła dane i właśnie nas usłyszała
    await watchdog.beat(panel)
    assert len(hub.puts()) == 2
    note = panel.db.fetchone("SELECT message, level FROM notifications ORDER BY id DESC LIMIT 1")
    assert "hub" in note["message"] and note["level"] == "warn"
    hub.down = True
    await watchdog.beat(panel)
    assert watchdog.STATUS[list(gateways)[0]]["state"] == "offline"


@pytest.mark.anyio
async def test_update_asks_for_patience(world):
    _, panel, gateways, channel, _ = world
    hub = next(iter(gateways.values()))
    panel.db.set_setting("update_pending", {"target": "9.9.9", "started": time.time()})
    await watchdog.before_restart(panel)
    assert not hub.calls  # funkcja wyłączona
    panel.db.set_setting("watchdog", {"enabled": True, "minutes": 5, "channels": [channel]})
    await watchdog.before_restart(panel)
    assert hub.calls[0] == ("/api/watchdog/beat", {"hold_minutes": watchdog.UPDATE_HOLD})
    assert updates.pending(panel)
    panel.db.set_setting("update_pending", None)
    await watchdog.beat(panel)
    assert hub.calls[-1][1] == {"hold_minutes": 0}


def test_form_refuses_nonsense(world):
    client, panel, gateways, channel, mail = world
    assert save(client, enabled="1").status_code == 400
    assert save(client, enabled="1", channels=[str(mail)]).status_code == 400  # e-maila bramka nie wyśle
    assert save(client, minutes="1").status_code == 400
    for url in ("ftp://a.example", "https://a.example/x y", "http://169.254.169.254/latest"):
        assert save(client, heartbeat=url).status_code == 400, url
    assert not panel.db.setting("watchdog") and not any(g.calls for g in gateways.values())
    panel.db.execute("DELETE FROM gateway")
    assert save(client, enabled="1", channels=[str(channel)]).status_code == 400


def test_page_and_test_button(world):
    client, panel, gateways, channel, _ = world
    page = lambda: client.get("/settings/alerts", headers={"HX-Request": ""}).text  # noqa: E731
    assert 'id="watchdog"' in page() and "/settings/alerts/watchdog/test" not in page()
    list(gateways.values())[1].old = True
    save(client, enabled="1", channels=[str(channel)])
    text = page()
    assert "5.2.0" in text and "/settings/alerts/watchdog/test" in text and "TAJNY" not in text
    refused = client.post("/settings/alerts/watchdog/test")
    assert refused.status_code == 502 and "5.2.0" in refused.headers["HX-Trigger"]
    list(gateways.values())[1].old = False
    assert client.post("/settings/alerts/watchdog/test").status_code == 200
    bad = notify.save_channel(panel, "zły", "slack", {"url": "https://hooks.slack.example/x"})
    save(client, enabled="1", channels=[str(channel), str(bad)])
    refused = client.post("/settings/alerts/watchdog/test")
    assert refused.status_code == 502 and "404" in refused.headers["HX-Trigger"]


@pytest.mark.anyio
async def test_external_heartbeat(world, monkeypatch):
    _, panel, _, _, _ = world
    seen, status = [], [200, 500]
    real = httpx.AsyncClient

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(status[len(seen) - 1])

    monkeypatch.setattr(watchdog.httpx, "AsyncClient", lambda **kwargs: real(transport=httpx.MockTransport(handler)))
    panel.db.set_setting("watchdog", {"heartbeat": panel.sealer.seal("https://hc.example/tajne")})
    await watchdog.beat(panel)
    assert seen == ["https://hc.example/tajne"] and watchdog.HEARTBEAT["error"] is None
    await watchdog.beat(panel)
    assert watchdog.HEARTBEAT["error"] == "HTTP 500"


@pytest.mark.anyio
async def test_phone_messages_are_sealed_in_advance(world):
    _, panel, gateways, _, _ = world
    from cryptography.hazmat.primitives.asymmetric import ec

    device = webpush._b64(webpush._point(ec.generate_private_key(ec.SECP256R1()).public_key()))
    user = panel.db.fetchone("SELECT * FROM users")
    webpush.subscribe(panel, user, {"endpoint": "https://fcm.googleapis.com/fcm/send/abc", "keys": {"p256dh": device, "auth": webpush._b64(b"a" * 16)}}, "test")
    panel.db.set_setting("watchdog", {"enabled": True, "minutes": 5, "channels": ["push"]})
    await watchdog.beat(panel)
    hub = next(iter(gateways.values()))
    request = hub.config["down"][0]
    assert request["id"].startswith("push-") and request["url"] == "https://fcm.googleapis.com/fcm/send/abc"
    claims = json.loads(webpush._unb64(request["headers"]["Authorization"].split("t=")[1].split(",")[0].split(".")[1]))
    assert 22 * 3600 < claims["exp"] - time.time() <= 24 * 3600
    assert b"panel" not in base64.b64decode(request["body"]).lower()  # treść jest zaszyfrowana


@pytest.mark.anyio
async def test_unlinked_gateway_stops_watching(world):
    _, panel, gateways, channel, _ = world
    from deployra_panel.services import sync

    panel.db.set_setting("watchdog", {"enabled": True, "minutes": 5, "channels": [channel]})
    await watchdog.beat(panel)
    await sync.unlink_gateway(panel)
    assert all(g.revision == "" for g in gateways.values()) and not panel.gateways()
