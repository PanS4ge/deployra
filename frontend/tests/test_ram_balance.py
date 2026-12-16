"""Automatyczny podział RAM-u: zabiera nadmiar po obserwacji, dokłada od razu, nigdy więcej, niż jest wolne."""

import asyncio
from datetime import datetime, timezone

from deployra_common.client import RemoteError
from test_resources import make_app, nodes  # noqa: F401 — fixture `nodes`

from deployra_panel.services import ram_balance as rb
from deployra_panel.services import resources

MB, T0 = 1024 * 1024, 1_800_000_000.0
RULES = {"a": {}, "b": {}, "c": {"fixed": True}, "d": {"cap": 300}}


def box(app, mem, limit=None, **more):
    started = datetime.fromtimestamp(T0 - 86400, timezone.utc).isoformat()
    return {"name": f"app-{app}", "app": app, "state": "running", "mem": mem * MB, "limit": limit and limit * MB, "started_at": started, **more}


def host(free=1000, total=4096):
    return {"ram_total": total * MB, "ram_used": (total - free) * MB}


def run(containers, memory=None, ts=T0, **kwargs):
    memory = {} if memory is None else memory
    changes, short = rb.plan(host(**kwargs), containers, memory, RULES, ts)
    return {c.name: c.limit_mb for c in changes}, short, memory


def test_shrinks_only_after_watching():
    changes, _, memory = run([box("a", 100, 1024)])
    assert changes == {}
    assert run([box("a", 100, 1024)], memory, T0 + 3700)[0] == {"app-a": 176}  # 100 + zapas, wielokrotność 16
    fresh = box("a", 100, 1024, started_at=datetime.fromtimestamp(T0 + 3600, timezone.utc).isoformat())
    assert run([fresh], {"app-a": {"peak": 100, "since": T0, "oom_at": None}}, T0 + 3700)[0] == {}  # dopiero wstał
    assert run([box("a", 100)], {"app-a": {"peak": 100, "since": T0, "oom_at": None}}, T0 + 3700)[0] == {"app-a": 176}  # dotąd bez limitu


def test_remembers_the_peak():
    """Nocna cisza: zużycie spadło, ale szczyt sprzed kilku godzin trzyma limit."""
    memory = {"app-a": {"peak": 800, "since": T0 - 86400, "oom_at": None}}
    assert run([box("a", 50, 1050)], memory)[0] == {}
    for _ in range(2 * 1440):
        rb.plan(host(), [box("a", 50, 1050)], memory, RULES, T0)
    assert 190 < memory["app-a"]["peak"] < 210


def test_grows_at_once_but_only_from_free_memory():
    assert run([box("a", 200, 208)])[0] == {"app-a": 272}  # 200 + 64 → 264 → 272
    changes, short, _ = run([box("a", 1000, 1008), box("b", 900, 912)], free=404)  # rezerwa systemu 204 → 200 do rozdania
    assert changes == {"app-a": 1200} and short == ["app-b"]


def test_oom_fixed_cap_and_system_containers():
    memory = {"app-a": {"peak": 90, "since": T0, "oom_at": None}}
    assert run([box("a", 20, 256, oom_at="2027-01-01")], memory)[0] == {"app-a": 384}  # padł, choć teraz używa mało
    assert run([box("a", 20, 384, oom_at="2027-01-01")], memory)[0] == {}  # ten sam OOM liczy się raz
    old = {name: {"peak": 100, "since": T0 - 9999, "oom_at": None} for name in ("app-c", "deployra-node")}
    assert run([box("c", 100, 2000), {**box("a", 100, 2000), "app": None, "name": "deployra-node"}], old)[0] == {}
    assert run([box("d", 290, 296)])[0] == {} and run([box("d", 200, 208)])[0] == {"app-d": 272}


def test_tick_updates_node_and_survives_old_one(admin, nodes):
    panel = admin.app.state.panel
    app = make_app(admin, nodes)
    node_id = app["node_id"]
    slug = app["slug"]
    usage = {"host": host(), "containers": [{**box(slug, 250, 256), "name": f"app-{slug}"}], "apps": {}}
    apps = {slug: app}
    fake = nodes[node_id]

    def tick(ts=T0):
        return asyncio.run(rb.tick(panel, panel.node(node_id), usage, apps, ts))

    assert tick() == [] and panel.db.fetchall("SELECT * FROM ram_limits") == []  # domyślnie wyłączony
    assert admin.post(f"/nodes/{node_id}/ram-balance", data={"on": "1"}).status_code == 204
    assert [c.limit_mb for c in tick()] == [336]
    assert ("POST", "/api/containers/memory", {"items": [{"name": f"app-{slug}", "limit_mb": 336}]}) in fake.calls
    assert panel.db.fetchone("SELECT * FROM ram_limits")["limit_mb"] == 336

    resources.LATEST[node_id] = {**usage, "ts": T0}
    page = admin.get(f"/nodes/{node_id}/settings").text
    assert app["name"] in page and "250 MB" in page and "ram." not in page
    assert "ram-fixed" in admin.get(f"/apps/{app['id']}/resources").text
    assert rb.start_limit(panel, panel.node(node_id), app, 128) == 336 and rb.start_limit(panel, {}, app, 128) == 128

    original = fake.post

    async def refuse(path, json=None, **_):
        raise RemoteError(404, "Not Found")

    fake.post = refuse
    assert tick() == [] and panel.node(node_id)["ram_error"]
    fake.post = original
    assert admin.post(f"/nodes/{node_id}/ram-balance", data={}).status_code == 204  # wyłączenie oddaje limit z ustawień
    restored = [c for c in fake.calls if c[1] == "/api/containers/memory"][-1]
    assert restored[2]["items"][0]["name"] == f"app-{slug}" and restored[2]["items"][0]["limit_mb"] != 336
