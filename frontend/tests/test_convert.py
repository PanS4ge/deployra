"""„Zamień na aplikację Deployry”: kontenery i stacki spoza listy aplikacji, aplikacje bez portu, braki limitów na węźle."""

from __future__ import annotations

import asyncio

import pytest

from deployra_common.client import RemoteError
from deployra_common.schemas import AppSpec
from deployra_panel.permissions import Permission
from deployra_panel.services import deploy, node_limits, ram_balance
from test_adopt import PLAN, with_plan
from test_hardening import _as, _user
from test_resources import job_of, nodes, wait_job  # noqa: F401 — fixture `nodes`

STACK = "services:\n  web:\n    image: nginx:alpine\n    ports: ['20080:80']\n  db:\n    image: postgres:16\n"
PAGE = {"HX-Request": ""}


def stack_plan(**extra):
    return {"name": "sklep", "compose": STACK, "env": {"HASLO": "x"}, "notes": [], "rebuilt": False, "system": False,
            "ports": [{"service": "web", "container": 80, "host": 20080, "public": True},
                      {"service": "db", "container": 5432, "host": 5432, "public": False}], **extra}  # fmt: skip


def serve(node, answers):
    original = node.get

    async def get(path, **kwargs):
        for prefix, answer in answers.items():
            if path.startswith(prefix):
                node.calls.append(("GET", path))
                if isinstance(answer, Exception):
                    raise answer
                return answer
        return await original(path, **kwargs)

    node.get = get


@pytest.fixture
def fresh(admin, nodes):  # noqa: F811
    """Węzeł w wersji, która umie zamieniać stacki."""
    panel = admin.app.state.panel
    info = {**(panel.node(1)["info"] or {}), "version": ".".join(map(str, deploy.CONVERT_SINCE))}
    panel.db.update("nodes", 1, info=info)
    return nodes[1]


def deployed(node, path="/api/apps/deploy"):
    return next(c[2] for c in node.calls if c[0] == "JOB" and c[1] == path)


def test_stack_becomes_an_app_under_the_same_name(admin, fresh):
    panel = admin.app.state.panel
    serve(fresh, {"/api/stacks/sklep/plan": stack_plan(), "/api/stacks?": [{"name": "sklep", "managed": True, "running": 2, "containers": [{"service": "web"}]}]})
    assert "/nodes/1/stacks/sklep/convert" in admin.get("/nodes/1/stacks", headers=PAGE).text
    page = admin.get("/nodes/1/stacks/sklep/convert", headers=PAGE).text
    assert "web:80" in page and "sklep" in page and "convert." not in page

    response = admin.post("/nodes/1/stacks/sklep/convert", data={"name": "Sklep", "port": "web:80", "domains": "sklep.example.com"})
    assert response.status_code == 204, response.headers.get("HX-Trigger")
    job = wait_job(panel, job_of(response))
    assert job.status == "ok", job.lines
    spec = deployed(fresh)
    assert spec["slug"] == "sklep" and spec["source"]["compose"] == STACK and spec["source"]["expose_service"] == "web"
    assert spec["env"] == {"HASLO": "x"} and (spec["container_port"], spec["host_port"], spec["takeover"]) == (80, 20080, True)
    app = panel.db.get("apps", "sklep", key="slug")
    assert app["name"] == "Sklep" and app["kind"] == "compose" and app["domains"] == ["sklep.example.com"]
    assert not deploy.load(panel, app)[0].takeover  # tylko raz: kolejne wdrożenia pobierają obrazy jak zwykle
    assert "/stacks/sklep/convert" not in admin.get("/nodes/1/stacks", headers=PAGE).text


def test_port_choices(admin, fresh):
    serve(fresh, {"/api/stacks/sklep/plan": stack_plan()})
    post = lambda **data: admin.post("/nodes/1/stacks/sklep/convert", data={"name": "x", **data})  # noqa: E731
    assert post().status_code == 400 and post(port="other", port_other="99999").status_code == 400
    assert post(port="other", port_other="80", service_other="nie-ma").status_code == 400
    wait_job(admin.app.state.panel, job_of(post(port="db:5432")))
    assert deployed(fresh)["host_port"] is None  # port otwarty tylko na serwerze nie staje się publiczny


def test_stack_without_a_port(admin, fresh):
    panel = admin.app.state.panel
    serve(fresh, {"/api/stacks/sklep/plan": stack_plan(ports=[])})
    assert wait_job(panel, job_of(admin.post("/nodes/1/stacks/sklep/convert", data={"port": "none", "domains": "x.example.com"}))).status == "ok"
    spec = deployed(fresh)
    assert spec["background"] and spec["container_port"] is None and spec["domains"] == []
    app = panel.db.get("apps", "sklep", key="slug")
    # zapis ustawień nie gubi trybu bez portu, a wyłączenie go wymaga podania portu
    form = {"kind": "compose", "compose": STACK, "name": "Sklep", "decision": "save"}
    assert admin.post(f"/apps/{app['id']}/edit", data={**form, "background": "1"}).status_code == 204
    assert deploy.load(panel, panel.db.get("apps", app["id"]))[0].background
    assert admin.post(f"/apps/{app['id']}/edit", data=form).status_code == 400


def test_foreign_stack_uses_the_rebuilt_file(admin, fresh):
    panel = admin.app.state.panel
    serve(fresh, {"/api/stacks/moj_sklep/plan": stack_plan(name="moj_sklep", rebuilt=True, env={}, notes=["Obraz zbudowany na miejscu"])})
    page = admin.get("/nodes/1/stacks/moj_sklep/convert", headers=PAGE).text
    assert "Obraz zbudowany na miejscu" in page and 'name="slug"' in page and any("fresh=true" in str(c) for c in fresh.calls)
    own = STACK.replace("nginx:alpine", "nginx:${WERSJA}")
    job = wait_job(panel, job_of(admin.post("/nodes/1/stacks/moj_sklep/convert", data={"slug": "moj-sklep", "port": "web:80", "compose": own, "env": "WERSJA=1.27"})))
    assert job.status == "ok", job.lines
    body = deployed(fresh, "/api/apps/moj-sklep/adopt-stack")
    assert body["stack"] == "moj_sklep" and "${WERSJA}" in body["spec"]["source"]["compose"] and body["spec"]["env"] == {"WERSJA": "1.27"}


def test_host_access_needs_its_own_permission(admin, fresh):
    panel = admin.app.state.panel
    risky = STACK + "    volumes: ['/var/run/docker.sock:/var/run/docker.sock']\n"
    serve(fresh, {"/api/stacks/sklep/plan": stack_plan(compose=risky)})
    helper = _as(admin, _user(panel, "d@example.com", Permission.ALLOW_DEPLOYMENT))
    assert helper.post("/nodes/1/stacks/sklep/convert", data={"port": "web:80"}).status_code == 403
    with_plan(fresh, {**PLAN, "volumes": [{"source": "/var/run/docker.sock", "target": "/var/run/docker.sock", "read_only": False}]})
    assert helper.post("/nodes/1/containers/abc123/adopt", data={"port": "6379"}).status_code == 403
    assert not panel.db.fetchall("SELECT id FROM apps") and not fresh.jobs()
    viewer = _as(admin, _user(panel, "v@example.com"))
    assert viewer.get("/nodes/1/stacks/sklep/convert").status_code == 403


def test_older_node(admin, nodes):  # noqa: F811
    """Zapisany przez nas stack da się zamienić od razu; obcego i aplikacji bez portu starszy węzeł nie zna."""
    panel = admin.app.state.panel
    listed = [{"stack": "sklep", "service": "web", "name": "sklep-web-1", "ports": [{"container": 80, "host": 20080, "proto": "tcp"}, {"container": 80, "host": None}]}]
    serve(nodes[1], {"/api/stacks/sklep?": {"name": "sklep", "compose": STACK, "env": {}}, "/api/stacks/obcy?": RemoteError(404, "nie ma"), "/api/containers": listed})
    assert "5.0.0" in admin.get("/nodes/1/stacks/obcy/convert", headers=PAGE).text
    assert admin.post("/nodes/1/stacks/obcy/convert", data={"port": "web:80"}).status_code == 400
    page = admin.get("/nodes/1/stacks/sklep/convert", headers=PAGE).text
    assert "web:80" in page and 'value="none"' not in page
    assert wait_job(panel, job_of(admin.post("/nodes/1/stacks/sklep/convert", data={"port": "web:80"}))).status == "ok"
    assert deployed(nodes[1])["host_port"] == 20080
    bot = deploy.create_app_row(panel, "bot", 1, AppSpec(slug="bot", source={"kind": "image", "image": "bot:1"}, background=True), {})
    assert wait_job(panel, job_of(admin.post(f"/apps/{bot}/deploy"))).status == "error"


def test_container_keeps_everything_as_compose(admin, fresh):
    panel = admin.app.state.panel
    plan = {**PLAN, "compose": "services:\n  gra:\n    image: gra:1\n    ports: ['7777:7777/udp']\n", "service": "gra", "extras": ["ports", "devices"], "notes": []}
    with_plan(fresh, plan)
    page = admin.get("/nodes/1/containers/abc123/adopt", headers=PAGE).text
    assert "devices" in page and 'value="none"' in page
    response = admin.post("/nodes/1/containers/abc123/adopt", data={"slug": "gra", "mode": "compose", "port": "none"})
    assert wait_job(panel, job_of(response)).status == "ok"
    spec = deployed(fresh, "/api/apps/gra/adopt")["spec"]
    assert spec["source"]["kind"] == "compose" and "7777/udp" in spec["source"]["compose"] and spec["background"] and spec["env"] == {}


def test_new_compose_app_does_not_overwrite_a_stack(admin, fresh):
    serve(fresh, {"/api/stacks?": [{"name": "sklep", "managed": False, "containers": [], "running": 0}]})
    form = {"kind": "compose", "name": "Sklep", "slug": "sklep", "node_id": "1", "compose": STACK, "container_port": "80"}
    assert admin.post("/apps/new", data=form).status_code == 400 and not fresh.jobs()
    assert "kind: 'compose'" in admin.get("/apps/new?kind=compose&node=1", headers=PAGE).text


# --- węzły bez limitów --------------------------------------------------------------------------------------------------


def test_missing_limits_are_shown_where_they_matter(admin, nodes):  # noqa: F811
    panel = admin.app.state.panel
    assert node_limits.names(panel.node(1)) == ""  # starszy węzeł nic o tym nie mówi, więc milczymy
    info = {**(panel.node(1)["info"] or {}), "limits": {"missing": ["memory", "swap", "cpu"], "notes": ["arm", "obce"]}}
    panel.db.update("nodes", 1, info=info)
    node = panel.node(1)
    assert node_limits.names(node) == "RAM, CPU" and len(node_limits.notes(node)) == 1 and node_limits.ignored(node, 256, None) == "RAM"
    page = admin.get("/nodes/1", headers=PAGE).text
    assert "RAM, CPU" in page and "arm64" in page and "nolimit." not in page
    for url in ("/nodes", "/apps/new", "/settings/users", "/nodes/1/settings"):
        body = admin.get(url, headers=PAGE).text
        assert "RAM" in body and "nolimit." not in body, url
    app_id = deploy.create_app_row(panel, "blog", 1, AppSpec(slug="blog", source={"kind": "image", "image": "ghost"}, container_port=80, memory_mb=256), {})
    assert "bi-speedometer" in admin.get("/nodes", headers=PAGE).text and "RAM" in admin.get(f"/apps/{app_id}", headers=PAGE).text


def test_ram_balance_stays_off_without_memory_limits(admin, nodes):  # noqa: F811
    panel = admin.app.state.panel
    panel.db.update("nodes", 1, info={**(panel.node(1)["info"] or {}), "limits": {"missing": ["memory"]}})
    assert admin.post("/nodes/1/ram-balance", data={"on": "1"}).status_code == 400
    panel.db.update("nodes", 1, ram_balance=1)
    assert asyncio.run(ram_balance.tick(panel, panel.node(1), {"host": {}, "containers": [], "apps": {}}, {}, 1.0)) == []
    assert panel.node(1)["ram_error"]
