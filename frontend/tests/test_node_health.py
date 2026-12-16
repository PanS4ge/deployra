"""Odcięte kontenery i zacięty Docker: odczyt, alerty, strony, naprawa."""

import asyncio
import time

import httpx
import pytest

from deployra_common.client import RemoteError
from deployra_panel.services import alerts, resources

from test_resources import host

CUT = [{"id": "c" * 64, "name": "web", "owner": "vpn", "reason": "restarted"}]


class Node:
    def __init__(self, usage=None, vitals=None):
        self.usage, self.vitals, self.posts = usage, vitals, []

    async def get(self, path, **_):
        value = self.usage if path == "/api/usage" else self.vitals
        if isinstance(value, Exception):
            raise value
        if path.startswith("/api/containers"):
            return [{"id": "c" * 64, "short_id": "c" * 12, "name": "web", "image": "nginx", "state": "running", "status": "Up", "ports": [],
                     "mounts": [], "networks": []}]  # fmt: skip
        return value

    async def post(self, path, json=None, **_):
        self.posts.append(path)
        return {"job": {"id": "j1"}}


@pytest.fixture()
def node(admin):
    panel = admin.app.state.panel
    resources.LATEST.clear()
    alerts.forget_settings_cache()
    node_id = panel.db.insert("nodes", name="cezary", transport="direct", api_url="http://127.0.0.1:1", status="paired")
    return panel, panel.db.get("nodes", node_id)


def fetch(panel, node, fake):
    panel.node_client = lambda _: fake
    return asyncio.run(resources.fetch(panel, node))


def evaluate(panel, node, tracker, usage, at):
    alerts.forget_settings_cache()
    return asyncio.run(alerts.evaluate_node(panel, tracker, node, usage, {}, at))


def firing(panel, rule):
    return panel.db.fetchall("SELECT * FROM alerts WHERE status = 'firing' AND rule = ?", [rule])


def test_old_node_with_stuck_docker_is_online_not_offline(node):
    panel, row = node
    for broken in (httpx.ReadTimeout("x"), RemoteError(500, "no daemon")):
        usage = fetch(panel, row, Node(broken, host()))
        assert resources.docker_stuck(usage) and usage["host"]["cpu"] == 10.0
    assert fetch(panel, row, Node(httpx.ConnectError("x"), host())) is None
    assert fetch(panel, row, Node(httpx.ReadTimeout("x"), httpx.ConnectError("x"))) is None  # cały węzeł milczy
    assert not resources.docker_stuck(fetch(panel, row, Node(RemoteError(404, "Not Found"), host())))


def test_stuck_docker_alert_and_no_placement(node):
    panel, row = node
    usage, tracker = {"host": host(), "apps": {}, "containers": [], "docker": {"ok": False, "error": "timeout"}}, alerts.Tracker()
    assert evaluate(panel, row, tracker, usage, 1000) == []
    assert evaluate(panel, row, tracker, usage, 1000 + 180) == ["node_docker"]
    resources.LATEST[row["id"]] = {**usage, "ts": time.time()}
    assert resources.suggest([row])["best"] is None
    assert "cezary" in asyncio.run(resources.capacity_problem(panel, row, 64))
    evaluate(panel, row, tracker, {**usage, "docker": {"ok": True}}, 2000)
    assert firing(panel, "node_docker") == []


def test_cut_off_alert_fires_once_and_resolves(node):
    panel, row = node
    usage, tracker = {"host": host(), "apps": {}, "containers": [], "cut_off": CUT}, alerts.Tracker()
    assert evaluate(panel, row, tracker, usage, 1000) == []
    assert evaluate(panel, row, tracker, usage, 1061) == ["container_cut_off"]
    assert evaluate(panel, row, tracker, usage, 1122) == []
    assert [a["target_name"] for a in firing(panel, "container_cut_off")] == ["cezary · web"]
    stuck = {**usage, "cut_off": [], "docker": {"ok": False, "error": "timeout"}}
    evaluate(panel, row, tracker, stuck, 1200)  # bez danych z Dockera nie wiadomo, czy naprawione
    assert firing(panel, "container_cut_off")
    evaluate(panel, row, tracker, {**usage, "cut_off": []}, 1300)
    assert firing(panel, "container_cut_off") == []


def test_pages_show_problem_and_repair(admin, node):
    panel, row = node
    fake = Node({}, host())
    panel.node_client = lambda _: fake
    resources.LATEST[row["id"]] = {"ts": time.time(), "host": host(), "apps": {}, "containers": [], "cut_off": CUT}
    page = admin.get(f"/nodes/{row['id']}/containers").text
    assert f"/nodes/{row['id']}/containers/web/reattach" in page and "vpn" in page
    assert "web/reattach" in admin.get(f"/nodes/{row['id']}").text

    async def follow(client, job_id, job, prefix=""):
        return {"container": "x"}

    from deployra_panel.services import relay

    original, relay.follow_remote_job = relay.follow_remote_job, follow
    try:
        answer = admin.post(f"/nodes/{row['id']}/containers/web/reattach", headers={"HX-Request": "true"})
        for _ in range(50):
            if not resources.health(row["id"])["cut_off"]:
                break
            time.sleep(0.05)
    finally:
        relay.follow_remote_job = original
    assert answer.headers["HX-Redirect"].startswith("/jobs/") and fake.posts == ["/api/containers/web/reattach"]
    assert resources.health(row["id"])["cut_off"] == []
    assert admin.post(f"/nodes/{row['id']}/containers/..%2Fx/reattach").status_code == 404

    resources.LATEST[row["id"]] = {"ts": time.time(), "host": host(), "apps": {}, "containers": [], "docker": {"ok": False, "error": "timeout"}}
    assert "systemctl restart docker" in admin.get(f"/nodes/{row['id']}/containers").text
    assert "dot err" in admin.get(f"/nodes/{row['id']}/vitals?compact=1").text
    assert "dot err" in admin.get("/dashboard/nodes").text
