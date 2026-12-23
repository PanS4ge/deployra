"""Usypianie aplikacji: kto może spać, kiedy zasypia, budzenie po wejściu i wyłączniki."""

import asyncio
import time

import pytest

from deployra_common.schemas import AppSpec, ProxyState
from deployra_panel.services import alerts, deploy, proxy_state, resources, scheduled_tasks, sleep, uptime


class Node:
    """Węzeł z jednym kontenerem na aplikację."""

    def __init__(self):
        self.state = {}
        self.actions = []
        self.stuck = False

    def add(self, slug):
        self.state[f"app-{slug}"] = "running"

    async def get(self, path, **_):
        return [{"id": name, "name": name, "app": name[4:], "state": state, "status": "Up"} for name, state in self.state.items()]

    async def post(self, path, json=None, **_):
        _, _, _, name, _, action = path.split("/")
        self.actions.append((name, action))
        if not self.stuck:
            self.state[name] = "running" if action == "start" else "exited"
        return {}


class Gateway:
    def __init__(self):
        self.seen, self.since, self.checks, self.order = {}, 0.0, 0, []

    async def get(self, path, **_):
        if path == "/api/activity":
            return {"enabled": True, "since": self.since, "domains": self.seen}
        return {"version": "5.2.0"}

    async def post(self, path, json=None, **_):
        self.checks += 1
        return {"status": 200 if self.checks % 2 == 0 else None, "ok": True, "ms": 5}  # najpierw jeszcze wstaje


@pytest.fixture
def world(admin, monkeypatch):
    panel = admin.app.state.panel
    resources.LATEST.clear()
    sleep._LOCKS.clear()
    sleep._WAKING.clear()
    node_id = panel.db.insert("nodes", name="dom", transport="direct", api_url="http://127.0.0.1:1", status="paired", proxy_address="10.0.0.5")

    class World:
        node, gateway, states = Node(), Gateway(), []

    World.panel, World.client, World.node_id = panel, admin, node_id

    async def push(p):
        state = proxy_state.build_state(p)
        World.states.append((state, dict(World.node.state)))
        return {"ok": True, "status": "applied"}

    async def fresh(p, since):
        return []

    monkeypatch.setattr(panel, "node_client", lambda n: World.node)
    monkeypatch.setattr(panel, "gateway_client", lambda: World.gateway)
    monkeypatch.setattr(sleep, "_gateways", lambda p: [World.gateway])
    monkeypatch.setattr(proxy_state, "push", push)
    monkeypatch.setattr(proxy_state, "gateways_older_than", fresh)

    def app(slug, kind="image", domains=None, **values):
        source = {"image": {"kind": "image", "image": "nginx"}, "static": {"kind": "static"}}[kind]
        domains = [f"{slug}.example.com"] if domains is None else domains
        spec = AppSpec.model_validate({"slug": slug, "source": source, "container_port": 80, "domains": domains})
        app_id = deploy.create_app_row(panel, slug, node_id, spec, {})
        panel.db.update("apps", app_id, status="running", host_port=20000 + app_id, last_deploy_at="2020-01-01T00:00:00+00:00", **values)
        World.node.add(slug)
        if domains:
            deploy._upsert_site(panel, panel.db.get("apps", app_id), panel.node(node_id), 20000 + app_id, {})
        return app_id

    World.app = staticmethod(app)
    return World


def status(world, app_id):
    return world.panel.db.get("apps", app_id)["status"]


def tick(world):
    asyncio.run(sleep.tick(world.panel))


def test_nothing_sleeps_until_someone_turns_it_on(world):
    app_id = world.app("web")
    tick(world)
    assert status(world, app_id) == "running"
    world.panel.db.update("apps", app_id, sleep={"mode": "on", "minutes": None})
    tick(world)
    assert status(world, app_id) == "sleeping" and world.node.state["app-web"] == "exited"
    # strona budzenia była na bramce, zanim kontener się zatrzymał
    state, containers = world.states[-1]
    assert state.sites[0].asleep and containers["app-web"] == "running"


def test_visits_and_global_switch_decide(world):
    quiet, busy, never = world.app("quiet"), world.app("busy"), world.app("never", sleep={"mode": "off", "minutes": None})
    world.gateway.seen = {"busy.example.com": time.time() - 60, "quiet.example.com": time.time() - 3 * 3600}
    asyncio.run(sleep.save_config(world.panel, "all", 60))
    tick(world)
    assert [status(world, i) for i in (quiet, busy, never)] == ["sleeping", "running", "running"]
    assert world.panel.db.get("apps", busy)["last_visit_at"] > time.time() - 120

    async def off():  # wyłączenie wszędzie budzi od razu to, co spało
        await sleep.save_config(world.panel, "off", 60)
        while sleep._TASKS:
            await asyncio.gather(*list(sleep._TASKS))

    asyncio.run(off())
    assert status(world, quiet) == "running" and world.node.state["app-quiet"] == "running"
    tick(world)
    assert status(world, quiet) == "running"


def test_restarted_or_silent_gateway_puts_nothing_to_sleep(world, monkeypatch):
    app_id = world.app("web", sleep={"mode": "on", "minutes": 30})
    world.gateway.since = time.time() - 300  # bramka widzi ruch dopiero od 5 minut
    tick(world)
    assert status(world, app_id) == "running"

    async def nothing(p):
        return None

    monkeypatch.setattr(sleep, "visits", nothing)
    tick(world)
    assert status(world, app_id) == "running"


def test_wildcards_count_as_visits():
    app = {"id": 1, "site_id": 5, "node_id": 1, "host_port": 1}
    sites = [{"id": 5, "kind": "proxy", "app_id": 1, "domains": ["*.shop.example.com"]}]
    assert sleep.last_visit(app, sites, {"domains": {"a.shop.example.com": 50.0, "shop.example.com": 90.0}}) == 50.0


def test_who_cannot_sleep(world):
    panel = world.panel
    static, worker, game = world.app("static", kind="static"), world.app("redis", domains=[]), world.app("mapa")
    shared = world.app("api")
    port = panel.db.get("apps", game)["host_port"]
    panel.db.insert("streams", listen_port=25565, upstream_host="", node_id=world.node_id, upstream_port=port, tcp=1, udp=0, enabled=1, created_at="x")
    other = world.app("front")
    target = {"type": "node", "node_id": world.node_id, "port": panel.db.get("apps", shared)["host_port"]}
    panel.db.update("sites", panel.db.get("apps", other)["site_id"], locations=[{"path": "/api", "target": target}])
    for app_id in (static, worker, game, shared):
        assert sleep.blocked(panel, panel.db.get("apps", app_id)), panel.db.get("apps", app_id)["slug"]
    assert sleep.blocked(panel, panel.db.get("apps", other)) is None


def test_first_visit_wakes_the_app_and_then_restores_traffic(world):
    app_id = world.app("web")

    async def go():
        await sleep.put_to_sleep(world.panel, app_id)
        assert sleep.wake_domains(world.panel, ["other.example.com"]) == []
        assert sleep.wake_domains(world.panel, ["web.example.com"]) == [app_id]
        await asyncio.gather(*list(sleep._TASKS))

    asyncio.run(go())
    app = world.panel.db.get("apps", app_id)
    assert app["status"] == "running" and app["last_visit_at"] > time.time() - 10 and app["slept"] is None
    state, containers = world.states[-1]
    assert not state.sites[0].asleep and containers["app-web"] == "running" and world.gateway.checks >= 2


def test_failed_wake_is_an_error_with_an_alert(world, monkeypatch):
    app_id, told = world.app("web"), []

    async def event(panel, rule, message):
        told.append(rule)

    monkeypatch.setattr(alerts, "event", event)

    async def go():
        await sleep.put_to_sleep(world.panel, app_id)
        world.node.stuck = True
        assert await sleep.wake(world.panel, app_id) is False

    asyncio.run(go())
    app = world.panel.db.get("apps", app_id)
    assert app["status"] == "error" and app["last_error"] and told == ["app_wake_failed"]
    assert not world.states[-1][0].sites[0].asleep  # odwiedzający widzą „zaraz wracamy”, a nie wieczne budzenie


def test_container_that_will_not_stop_keeps_working(world):
    app_id = world.app("web")
    world.node.stuck = True
    with pytest.raises(LookupError):
        asyncio.run(sleep.put_to_sleep(world.panel, app_id))
    assert status(world, app_id) == "running" and not world.states[-1][0].sites[0].asleep


def test_sleep_is_not_an_outage(world):
    app_id = world.app("web")
    asyncio.run(sleep.put_to_sleep(world.panel, app_id))
    ok, _, message = asyncio.run(uptime.Checker(world.panel).check(uptime.monitor_for(world.panel, "app", app_id)))
    assert ok is True and message


def test_scheduled_task_wakes_the_app(world, monkeypatch):
    app_id = world.app("web")

    async def container(panel, app):
        return None, "local", None

    from deployra_panel.routes import apps as apps_routes

    monkeypatch.setattr(apps_routes, "app_container", container)

    async def go():
        await sleep.put_to_sleep(world.panel, app_id)
        await scheduled_tasks._run_in_container(world.panel, {"app_id": app_id, "command": "true", "timeout_s": 60})

    asyncio.run(go())
    assert status(world, app_id) == "running"


def test_container_started_outside_the_panel_is_noticed(world):
    app_id = world.app("web")

    async def go():
        await sleep.put_to_sleep(world.panel, app_id)
        world.panel.db.update("apps", app_id, slept={"at": time.time() - 600, "mem": None})
        resources.LATEST[world.node_id] = {"ts": time.time(), "containers": [{"name": "app-web", "app": "web", "state": "running"}]}
        await sleep.tick(world.panel)
        await asyncio.gather(*list(sleep._TASKS))

    asyncio.run(go())
    assert status(world, app_id) == "running" and not world.states[-1][0].sites[0].asleep


def test_card_and_buttons(world):
    app_id = world.app("web")
    client = world.client
    card = client.get(f"/apps/{app_id}/sleep").text
    assert "/sleep/now" in card
    assert client.post(f"/apps/{app_id}/sleep", data={"mode": "on", "minutes": "15"}).status_code == 200
    assert world.panel.db.get("apps", app_id)["sleep"] == {"mode": "on", "minutes": 15}
    assert client.post(f"/apps/{app_id}/sleep", data={"mode": "zle"}).status_code == 400
    assert client.post(f"/apps/{app_id}/sleep/now").status_code == 204 and status(world, app_id) == "sleeping"
    page = client.get(f"/apps/{app_id}", headers={"HX-Request": ""}).text
    assert "/sleep/wake" in page
    assert "bi-moon-stars" in client.get("/apps", headers={"HX-Request": ""}).text or "sleeping" in client.get("/apps", headers={"HX-Request": ""}).text
    assert client.post(f"/apps/{app_id}/sleep/wake").status_code == 204 and status(world, app_id) == "running"
    page = client.get("/settings", headers={"HX-Request": ""}).text
    assert 'name="sleep_scope"' in page


def test_state_survives_the_wire(world):
    app_id = world.app("web")
    world.panel.db.update("apps", app_id, status="sleeping")
    site = world.panel.db.get("apps", app_id)["site_id"]
    world.panel.db.update("sites", site, guard={"countries": ["PL"], "country_mode": "allow", "rate": 5, "burst": 10}, maintenance={"text": "x", "ip": None})
    state = ProxyState.model_validate(proxy_state.build_state(world.panel).model_dump(mode="json"))
    assert state.sites[0].asleep and state.sites[0].guard.countries == ["PL"] and state.sites[0].maintenance.text == "x"
