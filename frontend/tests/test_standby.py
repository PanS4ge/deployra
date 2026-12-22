"""Zapasowy węzeł: kopia, przełączenie po awarii, powrót i zabezpieczenia."""

import asyncio
import time

import httpx
import pytest

from deployra_common.client import RemoteError
from deployra_common.jobs import JobFailed
from deployra_panel.services import alerts, deploy, migrate, relay, resources, standby
from test_resources import FakeNode, host, make_app, nodes, wait_job  # noqa: F401 — `nodes` to fixture


@pytest.fixture
def world(admin, nodes, monkeypatch):  # noqa: F811
    """Dwa węzły w wersji z kopiami i aplikacja „web” na pierwszym. `world.down` — węzły, które nie odpowiadają."""
    panel = admin.app.state.panel
    panel.db.execute("UPDATE nodes SET info = '{\"version\": \"5.1.0\"}'")
    for memory in (standby._DOWN, standby._UP, standby._RUNNING, standby._SYNC, standby._WAIT):
        memory.clear()

    class World:
        down: set[int] = set()
        reachable: bool | None = False  # co mówi bramka o głównym węźle, gdy panel go nie widzi
        events: list = []

    World.down, World.events = set(), []

    async def alive(panel, node):
        return node["id"] not in World.down

    async def sees(panel, node, app):
        return World.reachable

    async def event(panel, rule, message):
        World.events.append((rule, message.level, message.text))
        return True

    follow = relay.start_and_follow

    async def guarded(client, path, body, job, prefix=""):
        if any(nodes[i] is client for i in World.down):
            raise httpx.ConnectError("down")
        return await follow(client, path, body, job, prefix)

    async def quick(*_, **__):
        return None

    monkeypatch.setattr(standby, "_alive", alive)
    monkeypatch.setattr(standby, "_gateway_sees", sees)
    monkeypatch.setattr(standby, "_ready", quick)
    monkeypatch.setattr(alerts, "event", event)
    monkeypatch.setattr(relay, "start_and_follow", guarded)
    World.panel, World.nodes, World.client = panel, nodes, admin
    World.app = make_app(admin, nodes)
    return World


def turn_on(world, **extra):
    data = {"node_id": "2", "minutes": "3", "sync_hours": "24", "auto_back": "1", **extra}
    response = world.client.post(f"/apps/{world.app['id']}/standby", data=data)
    if response.status_code == 200 and standby._RUNNING:
        wait_job(world.panel, standby._RUNNING[world.app["id"]][1].id)
    return response


def tick(world):
    """Jedna kontrola razem z zadaniem, które uruchomiła."""

    async def go():
        await standby.tick(world.panel)
        started = standby.busy(world.app["id"])
        while started and not started[1].done:
            await asyncio.sleep(0.01)
        return started[1] if started else None

    return asyncio.run(go())


def state(world):
    return world.panel.db.get("apps", world.app["id"]), standby.row_for(world.panel, world.app["id"])


def bodies(node, path):
    return [c[2] for c in node.calls if c[0] == "JOB" and c[1] == path]


def go_down(world, node_id, minutes=5):
    world.down.add(node_id)
    standby._DOWN[node_id] = time.time() - minutes * 60
    standby._UP.pop(node_id, None)


def test_copy_is_prepared_stopped_and_original_keeps_running(world):
    before = len(world.nodes[1].calls)
    assert turn_on(world).status_code == 200
    app, row = state(world)
    assert app["node_id"] == 1 and app["status"] == "running"
    assert row["state"] == "ready" and row["port"] == 20002 and row["synced_at"] and row["error"] is None
    sent = bodies(world.nodes[2], "/api/apps/deploy")[-1]
    assert sent["cold"] is True and sent["host_port"] is None and sent["zero_downtime"] is False
    assert not [c for c in world.nodes[1].calls[before:] if c[0] == "JOB"]  # obraz: na głównym węźle nic się nie dzieje
    page = world.client.get(f"/apps/{app['id']}/standby").text
    assert "vps" in page and "/standby/switch" in page


def test_files_are_copied_without_stopping_the_app(world):
    world.panel.db.update("apps", world.app["id"], spec=_with_source(world, kind="static"), kind="static")
    assert turn_on(world).status_code == 200
    assert bodies(world.nodes[1], "/api/apps/web/export")[0]["stop"] is False
    assert bodies(world.nodes[2], "/api/apps/web/import") == [{"transfer": "b" * 16, "replace": True}]


def _with_source(world, **source):
    spec, options = deploy.load(world.panel, world.panel.db.get("apps", world.app["id"]))
    data = spec.model_dump(mode="json")
    data["source"] = source
    return deploy.store(world.panel, type(spec).model_validate(data), options)


def test_failover_after_grace_and_only_when_gateway_agrees(world):
    turn_on(world)
    go_down(world, 1, minutes=1)
    assert tick(world) is None  # za krótko
    go_down(world, 1, minutes=5)
    world.reachable = True
    assert tick(world) is None  # bramka dalej widzi stronę: zerwane jest tylko połączenie z panelem
    world.reachable = None
    assert tick(world) is None  # bramka nie odpowiada, więc i tak nie przełączy
    world.reachable = False
    job = tick(world)
    assert job.status == "ok", job.lines
    app, row = state(world)
    assert app["node_id"] == 2 and app["host_port"] == 20002 and app["status"] == "running"
    assert row["node_id"] == 1 and row["home_node_id"] == 1 and row["state"] == "switched" and row["port"] == 20001
    site = world.panel.db.get("sites", app["site_id"])
    assert site["target"]["node_id"] == 2 and site["target"]["port"] == 20002
    assert bodies(world.nodes[2], "/api/apps/web/power")[-1] == {"kind": "image", "running": True}
    assert world.panel.db.fetchone("SELECT node_id FROM monitors WHERE kind = 'app' AND ref_id = ?", [app["id"]])["node_id"] == 2
    assert [(rule, level) for rule, level, _ in world.events] == [("app_failover", "err")]
    assert tick(world) is None  # dopóki stary nie wróci, nic więcej się nie dzieje


def test_old_node_returns_is_stopped_refreshed_and_app_goes_home(world):
    world.panel.db.update("apps", world.app["id"], spec=_with_source(world, kind="runtime", runtime="python-script"), kind="runtime")
    turn_on(world)
    go_down(world, 1)
    assert tick(world).status == "ok"
    world.down.clear()
    first = len(world.nodes[1].calls)
    assert tick(world).status == "ok"
    done = [(c[1], c[2]) for c in world.nodes[1].calls[first:] if c[0] == "JOB"]
    assert done[0] == ("/api/apps/web/power", {"kind": "runtime", "running": False})  # najpierw gaśnie stara wersja
    assert done[1] == ("/api/apps/web/import", {"transfer": "b" * 16, "replace": False})  # jej pliki zostają obok
    assert done[2][0] == "/api/apps/deploy" and done[2][1]["cold"] is True
    app, row = state(world)
    assert app["node_id"] == 2 and row["state"] == "ready"
    assert tick(world) is None  # wraca dopiero po spokojnej chwili
    standby._UP[1] = time.time() - standby.BACK_AFTER - 1
    assert tick(world).status == "ok"
    app, row = state(world)
    assert app["node_id"] == 1 and row["node_id"] == 2 and row["home_node_id"] == 1
    assert bodies(world.nodes[2], "/api/apps/web/power")[-1]["running"] is False


def test_no_return_when_auto_back_is_off(world):
    turn_on(world, auto_back="")
    go_down(world, 1)
    tick(world)
    world.down.clear()
    tick(world)
    standby._UP[1] = time.time() - standby.BACK_AFTER - 1
    assert tick(world) is None and state(world)[0]["node_id"] == 2


def test_manual_switch_changes_home(world):
    turn_on(world)
    response = world.client.post(f"/apps/{world.app['id']}/standby/switch")
    job = wait_job(world.panel, response.headers["HX-Redirect"].split("job=")[1])
    assert job.status == "ok", job.lines
    app, row = state(world)
    assert app["node_id"] == 2 and row["node_id"] == 1 and row["home_node_id"] == 2  # nie wróci sama
    assert bodies(world.nodes[1], "/api/apps/web/power")[-1]["running"] is False
    assert world.events[-1][:2] == ("app_failover", "info")


def test_failed_switch_leaves_everything_as_it_was(world, monkeypatch):
    turn_on(world)

    async def refuse(panel, job):
        raise JobFailed("bramka odmówiła")

    monkeypatch.setattr(deploy, "_push", refuse)
    go_down(world, 1)
    assert tick(world).status == "error"
    app, row = state(world)
    assert app["node_id"] == 1 and app["host_port"] == 20001 and row["node_id"] == 2 and "bramka odmówiła" in row["error"]
    assert world.panel.db.get("sites", app["site_id"])["target"]["node_id"] == 1
    assert bodies(world.nodes[2], "/api/apps/web/power")[-1]["running"] is False  # kopia nie zostaje włączona obok
    assert tick(world).status == "error" and len(world.events) == 1  # próbuje dalej, ale powiadamia raz
    monkeypatch.undo()


def test_missing_copy_container_is_rebuilt(world, monkeypatch):
    turn_on(world)
    original = FakeNode.get

    async def get(self, path, **kw):
        return [] if path == "/api/containers" else await original(self, path, **kw)

    monkeypatch.setattr(FakeNode, "get", get)
    go_down(world, 1)
    assert tick(world).status == "ok"
    assert bodies(world.nodes[2], "/api/apps/deploy")[-1]["cold"] is False and state(world)[0]["node_id"] == 2


def test_stopped_app_and_unfinished_copy_do_not_switch(world):
    turn_on(world)
    world.panel.db.update("apps", world.app["id"], status="stopped")
    go_down(world, 1)
    assert tick(world) is None
    world.panel.db.update("apps", world.app["id"], status="running")
    world.panel.db.execute("UPDATE app_standby SET synced_at = NULL, state = 'new'")
    assert tick(world) is None
    world.panel.db.execute("UPDATE app_standby SET synced_at = 1, state = 'ready'")
    world.down.add(2)
    assert tick(world) is None  # nie odpowiada żaden: to raczej panel stracił sieć


def test_deploy_makes_copy_stale_and_failed_refresh_keeps_it(world):
    turn_on(world)
    assert tick(world) is None
    wait_job(world.panel, world.client.post(f"/apps/{world.app['id']}/deploy").headers["HX-Redirect"].split("job=")[1])
    assert state(world)[1]["state"] == "stale"
    world.nodes[2].fail_on = "/api/apps/deploy"
    assert tick(world).status == "error"
    row = state(world)[1]
    assert row["synced_at"] and "boom" in row["error"] and world.events[-1][1] == "warn"
    assert tick(world) is None  # przerwa przed kolejną próbą
    standby._WAIT.clear()
    world.nodes[2].fail_on = None
    assert tick(world).status == "ok" and state(world)[1]["error"] is None


def test_refresh_stuck_on_dead_node_is_cut_off(world, monkeypatch):
    turn_on(world)

    async def go():
        hang = asyncio.Event()

        async def forever(*_):
            await hang.wait()

        with monkeypatch.context() as m:
            m.setattr(standby, "_sync", forever)
            job = standby.start_sync(world.panel, state(world)[0])
            await asyncio.sleep(0.2)
            go_down(world, 1)
            await standby.tick(world.panel)
            for _ in range(200):
                if job.done:
                    break
                await asyncio.sleep(0.01)
            return job

    assert asyncio.run(go()).status == "error"
    assert tick(world).status == "ok" and state(world)[0]["node_id"] == 2


def test_copy_survives_cleanup_and_blocks_moves(world):
    turn_on(world)
    resources.LATEST[2] = {"ts": time.time(), "host": host(), "apps": {}, "containers": [{"name": "app-web", "app": "web", "state": "exited"}]}
    assert migrate.leftovers(world.panel) == []
    assert world.client.post(f"/apps/{world.app['id']}/move", data={"node_id": "2"}).status_code == 400
    assert world.client.post("/nodes/2/delete").status_code == 409
    assert world.client.post(f"/apps/{world.app['id']}/standby/off").status_code == 200
    wait_job(world.panel, standby._RUNNING[world.app["id"]][1].id)
    assert bodies(world.nodes[2], "/api/apps/web/remove") == [{"delete_data": True}] and state(world)[1] is None


def test_turning_off_keeps_newer_files_of_returned_node(world):
    turn_on(world)
    go_down(world, 1)
    tick(world)
    world.down.clear()  # wrócił, ale jeszcze nie był odświeżony
    world.client.post(f"/apps/{world.app['id']}/standby/off")
    wait_job(world.panel, standby._RUNNING[world.app["id"]][1].id)
    assert bodies(world.nodes[1], "/api/apps/web/remove") == [{"delete_data": False}]


def test_removed_app_takes_its_copy_along(world):
    turn_on(world)
    response = world.client.post(f"/apps/{world.app['id']}/remove", data={"delete_data": "1"})
    wait_job(world.panel, response.headers["HX-Redirect"].split("/jobs/")[1].split("?")[0])
    assert bodies(world.nodes[2], "/api/apps/web/remove") and not world.panel.db.all("app_standby")


def test_refusals(world):
    assert turn_on(world, node_id="1").status_code == 400  # ten sam węzeł
    assert turn_on(world, minutes="1").status_code == 400
    world.panel.db.execute("UPDATE nodes SET info = '{\"version\": \"5.0.0\"}' WHERE id = 2")
    old = turn_on(world)
    assert old.status_code == 400 and not world.panel.db.all("app_standby")
    world.panel.db.execute("UPDATE nodes SET info = '{\"version\": \"5.1.0\"}'")
    spec, options = deploy.load(world.panel, world.app)
    data = spec.model_dump(mode="json")
    data["volumes"] = [{"source": "dane", "target": "/data"}]
    world.panel.db.update("apps", world.app["id"], spec=deploy.store(world.panel, type(spec).model_validate(data), options))
    assert turn_on(world).status_code == 400  # wolumen: kopia cofnęłaby dane
    assert "/standby" in world.client.get(f"/apps/{world.app['id']}").text


def test_gateway_and_node_probes(admin, nodes, monkeypatch):  # noqa: F811
    panel, answers = admin.app.state.panel, {}
    panel.db.update("nodes", 1, proxy_address="192.0.2.1")
    node, app = panel.node(1), {"domains": ["web.example.com"], "host_port": 20001}

    class Gateway:
        async def post(self, path, json=None, **_):
            answers["asked"] = json
            if isinstance(answers["reply"], Exception):
                raise answers["reply"]
            return answers["reply"]

    monkeypatch.setattr(panel, "gateway_client", lambda: Gateway())
    for reply, expected in (({"ok": True, "status": 502}, True), ({"ok": False, "status": None, "error": "x"}, False), (httpx.ConnectError("x"), None)):
        answers["reply"] = reply
        assert asyncio.run(standby._gateway_sees(panel, node, app)) is expected
    assert answers["asked"] == {"url": "http://192.0.2.1:20001/", "host": "web.example.com"}

    resources.LATEST.clear()
    assert asyncio.run(standby._alive(panel, node)) is True
    nodes[1].usage = None
    assert asyncio.run(standby._alive(panel, node)) is False

    async def refused(path, **_):
        raise RemoteError(500, "x")

    nodes[1].get = refused
    assert asyncio.run(standby._alive(panel, node)) is True  # odpowiada, choćby błędem
