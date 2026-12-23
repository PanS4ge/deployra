"""Bramka pilnuje panelu i sama wysyła powiadomienie, gdy zamilknie."""

import base64
import json
import os

import httpx
import pytest
from fastapi.testclient import TestClient
from loguru import logger

from deployra_common.hmac_auth import sign
from deployra_gateway.app import create_api_app
from deployra_gateway.watchdog import MAX_TRIES, WatchConfig, Watchdog, WatchRequest


def request(cid, kind, url=None):
    return {"id": cid, "name": f"kanał {cid}", "url": url or f"https://hooks.example/{cid}/tajny-token", "headers": {"X-Key": "k"},
            "body": base64.b64encode(kind.encode()).decode()}  # fmt: skip


def config(revision="r1", minutes=5, ids=("1", "2")):
    return WatchConfig(revision=revision, minutes=minutes, down=[request(i, "down") for i in ids], up=[request(i, "up") for i in ids])


class World:
    def __init__(self, path):
        self.path, self.now, self.sent, self.broken, self.paired = path, 1000.0, [], set(), True
        self.start()

    def start(self):
        self.dog = Watchdog(self.path, lambda: self.paired, clock=lambda: self.now, client=self.client)

    def client(self):
        def handler(req):
            cid = req.url.path.split("/")[1]
            if cid in self.broken:
                raise httpx.ConnectError("https://hooks.example/tajny-token")
            assert req.headers["X-Key"] == "k"
            self.sent.append((cid, req.content.decode()))
            return httpx.Response(204)

        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def after(self, seconds):
        self.now += seconds
        await self.dog.tick()


@pytest.fixture
def world(tmp_path):
    return World(tmp_path / "watchdog.json")


@pytest.mark.anyio
async def test_silence_sends_one_alarm_and_one_return(world):
    world.dog.configure(config())
    for _ in range(6):  # panel żyje
        assert world.dog.beat() == {"revision": "r1", "returned": None, "errors": {}}
        await world.after(60)
    await world.after(230)
    assert world.sent == []
    await world.after(20)
    assert sorted(world.sent) == [("1", "down"), ("2", "down")]
    await world.after(3600)
    assert len(world.sent) == 2
    assert world.dog.beat()["returned"]["since"] > 0 and world.dog.beat()["returned"] is None
    await world.after(15)
    assert sorted(world.sent[2:]) == [("1", "up"), ("2", "up")]
    await world.after(30)
    assert len(world.sent) == 4


@pytest.mark.anyio
async def test_failed_channel_is_retried_and_return_goes_only_where_alarm_did(world):
    world.dog.configure(config())
    world.broken = {"2"}
    lines = []
    sink = logger.add(lines.append, format="{message}")
    await world.after(301)
    assert world.sent == [("1", "down")] and world.dog.errors == {"kanał 2": "ConnectError"}
    await world.after(5)
    assert len(world.sent) == 1  # nie od razu
    world.broken = set()
    await world.after(60)
    assert world.sent[1:] == [("2", "down")] and world.dog.errors == {}
    world.dog.beat()
    await world.after(1)
    assert len(world.sent) == 4
    world.sent.clear()
    world.broken = {"2"}
    await world.after(301)
    assert world.dog.beat()["errors"] == {"kanał 2": "ConnectError"}
    world.broken = set()
    await world.after(15)
    assert world.sent == [("1", "down"), ("1", "up")]  # kanał 2 nie wiedział o awarii, więc nie dostaje „wrócił”
    logger.remove(sink)
    assert lines and "tajny" not in "".join(lines)


@pytest.mark.anyio
async def test_giving_up_after_many_tries(world):
    world.dog.configure(config(ids=("1",)))
    world.broken = {"1"}
    await world.after(301)
    for _ in range(MAX_TRIES + 5):
        await world.after(1000)
    assert world.dog.state["queue"] == [] and world.dog.state["alarm"]


@pytest.mark.anyio
async def test_restart_of_the_gateway(world):
    world.dog.configure(config())
    await world.after(290)
    world.start()  # restart tuż przed progiem: cisza liczy się od nowa
    await world.after(290)
    assert world.sent == []
    world.broken = {"2"}
    await world.after(20)
    assert world.sent == [("1", "down")]
    world.broken = set()
    world.start()  # restart w trakcie alarmu: niewysłane idzie dalej, wysłane się nie powtarza
    await world.after(1)
    assert world.sent == [("1", "down"), ("2", "down")]
    assert world.dog.beat()["returned"]
    await world.after(1)
    assert sorted(world.sent[2:]) == [("1", "up"), ("2", "up")]


@pytest.mark.anyio
async def test_no_alarm_during_update_after_switching_off_and_without_panel(world):
    world.dog.configure(config())
    world.dog.beat(hold_minutes=15)
    await world.after(14 * 60)
    assert world.sent == []
    world.dog.beat()
    world.paired = False
    await world.after(3600)
    assert world.sent == []
    world.paired = True
    world.dog.configure(WatchConfig())
    await world.after(3600)
    assert world.sent == [] and "tajny-token" not in world.path.read_text(encoding="utf-8")
    world.dog.configure(config())
    await world.after(16 * 60)
    assert len(world.sent) == 2  # po włączeniu działa od nowa


def test_file_is_private_and_damage_does_not_stop_the_gateway(tmp_path, monkeypatch):
    modes = []
    monkeypatch.setattr(os, "chmod", lambda path, mode: modes.append(mode))
    path = tmp_path / "watchdog.json"
    Watchdog(path, lambda: True).configure(config())
    assert modes == [0o600]
    path.write_text("{popsute", encoding="utf-8")
    assert Watchdog(path, lambda: True).beat()["revision"] == ""


def _call(api, secret, method, path, body):
    raw = json.dumps(body).encode()
    return api.request(method, path, content=raw, headers={**sign(secret, method, path, raw), "Content-Type": "application/json"})


def test_api_is_signed_and_takes_only_http_addresses(ctx):
    secret = b"s" * 32
    ctx.state.update(panel_secret=base64.b64encode(secret).decode())
    api = TestClient(create_api_app(ctx, start_scheduler=False))
    assert api.post("/api/watchdog/beat", json={}).status_code == 401 and api.put("/api/watchdog", json={}).status_code == 401
    for url in ("file:///etc/passwd", "ftp://a.example/x", "javascript:alert(1)", "https://"):
        body = {"revision": "r", "down": [request("1", "down", url)]}
        assert _call(api, secret, "PUT", "/api/watchdog", body).status_code == 422, url
    assert _call(api, secret, "PUT", "/api/watchdog", config().model_dump()).json() == {"revision": "r1"}
    assert _call(api, secret, "POST", "/api/watchdog/beat", {"hold_minutes": 10}).json()["revision"] == "r1"
    ctx.reset_pairing()
    assert ctx.watchdog.state["revision"] == "" and ctx.watchdog.state["down"] == []


@pytest.mark.anyio
async def test_test_message_reports_each_channel(world):
    world.broken = {"2"}
    result = await world.dog.test([WatchRequest(**request("1", "test")), WatchRequest(**request("2", "test"))])
    assert [r["error"] for r in result] == [None, "ConnectError"] and world.sent == [("1", "test")]
