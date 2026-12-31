"""Budowanie obrazu na innym węźle: wybór miejsca, droga obrazu, awarie, kopie zapasowe i sprzątanie."""

import contextlib

import pytest

from deployra_common.client import RemoteError
from deployra_common.schemas import AppSpec
from deployra_panel.services import deploy, git_deploy, relay, remote_build, standby, sync
from test_app_settings_roundtrip import EditForm
from test_resources import FakeNode, host, nodes, wait_job  # noqa: F401 — fixture `nodes`

SHA = "a1" * 20
SOURCE = {"kind": "git", "git_url": "https://github.com/ktos/sklep.git", "git_branch": "main"}


class Node(FakeNode):
    """Węzeł, który buduje, wysyła i przyjmuje paczki."""

    def __init__(self, name, seen, **kwargs):
        super().__init__(**kwargs)
        self.name, self.seen, self.present, self.down = name, seen, False, False

    async def get(self, path, **kwargs):
        if "/image/" in path:
            return {"present": self.present}
        return await super().get(path, **kwargs)

    async def delete(self, path, **kwargs):
        self.seen.append((self.name, "DELETE", path))
        return {}

    @contextlib.asynccontextmanager
    async def stream(self, method, path, **_):
        class Response:
            headers = {"content-length": "5"}

            async def aiter_bytes(self, _size):
                yield b"obraz"

        self.seen.append((self.name, method, path))
        yield Response()

    async def upload_file(self, path, file, **_):
        self.seen.append((self.name, "UPLOAD", open(file, "rb").read()))
        return {"transfer": "b" * 16}


@pytest.fixture
def farm(admin, nodes, monkeypatch):  # noqa: F811
    """dom (1) ma aplikację, vps (2) buduje."""
    panel, seen = admin.app.state.panel, []
    fakes = {i: Node(name, seen, usage={"host": host(), "apps": {}, "containers": []}, port=20000 + i) for i, name in ((1, "dom"), (2, "vps"))}
    for node_id in fakes:
        panel.db.update("nodes", node_id, info={"version": "6.0.0", "docker": {"Arch": "amd64"}})
    monkeypatch.setattr(panel, "node_client", lambda node: fakes[node["id"]])

    async def follow(client, path, body, _job, _prefix=""):
        seen.append((client.name, path, body))
        if client.down:
            raise RemoteError(502, "węzeł milczy")
        if path.endswith("/image"):
            return {"result": {"transfer": "a" * 16, "image": f"deployra/sklep:{SHA[:12]}", "sha": SHA, "subject": "x", "size": 9}}
        return {"result": {"host_port": 20001, "sha": SHA}}

    monkeypatch.setattr(relay, "start_and_follow", follow)
    admin.fakes, admin.seen = fakes, seen
    return admin


def make(panel, **extra):
    spec = AppSpec.model_validate({"slug": "sklep", "source": SOURCE, "container_port": 3000, "env": {"DB_PASS": "tajne", "NPM": "t"},
                                   "env_scopes": {"NPM": "build"}, **extra})  # fmt: skip
    return deploy.create_app_row(panel, "Sklep", 1, spec, {})


def run(admin, app_id):
    return wait_job(admin.app.state.panel, admin.post(f"/apps/{app_id}/deploy").headers["HX-Redirect"].split("job=")[1])


def sent(admin, tail):
    return [call for call in admin.seen if str(call[1]).endswith(tail)]


def test_builder_makes_the_image_and_the_app_node_only_runs_it(farm):
    panel = farm.app.state.panel
    app_id = make(panel)
    assert farm.post("/nodes/1/builder", data={"builder": "2"}).status_code == 204
    assert run(farm, app_id).status == "ok"
    [(where, _, order)] = sent(farm, "/image")
    assert where == "vps" and order["env"] == {"NPM": "t"}  # hasło działającej aplikacji nie jedzie na serwer, który tylko buduje
    [(where, _, spec)] = sent(farm, "/deploy")
    assert where == "dom" and spec["prebuilt"]["transfer"] == "b" * 16 and spec["prebuilt"]["sha"] == SHA and spec["env"]["DB_PASS"] == "tajne"
    assert ("dom", "UPLOAD", b"obraz") in farm.seen and ("vps", "DELETE", f"/api/transfers/{'a' * 16}") in farm.seen
    assert panel.db.get("apps", app_id)["built_on"] == 2 and "prebuilt" not in deploy.load(panel, panel.db.get("apps", app_id))[0].model_dump(exclude_none=True)

    panel.db.update("apps", app_id, build_on="here")  # powrót do budowania u siebie sprząta na poprzednim
    farm.seen.clear()
    assert run(farm, app_id).status == "ok"
    assert sent(farm, "/deploy")[0][2]["prebuilt"] is None and ("vps", "DELETE", "/api/apps/sklep/image") in farm.seen
    assert panel.db.get("apps", app_id)["built_on"] is None


def test_silent_builder_is_an_error_not_a_quiet_local_build(farm):
    panel = farm.app.state.panel
    app_id = make(panel)
    panel.db.update("apps", app_id, build_on="2")
    farm.fakes[2].down = True
    job = run(farm, app_id)
    assert job.status == "error" and "vps" in panel.db.get("apps", app_id)["last_error"] and not sent(farm, "/deploy")


def test_known_version_is_not_built_again(farm):
    panel = farm.app.state.panel
    app_id = make(panel, source={**SOURCE, "git_commit": SHA})
    panel.db.update("apps", app_id, build_on="2")
    farm.fakes[1].present = True
    assert run(farm, app_id).status == "ok"
    assert not sent(farm, "/image") and sent(farm, "/deploy")[0][2]["prebuilt"] is None


@pytest.mark.parametrize("change", [{"source": {"kind": "image", "image": "nginx:1"}}, {"network": "deployra-u5"},
                                    {"source": {**SOURCE, "git_static_dir": "public"}, "container_port": None}])  # fmt: skip
def test_only_own_dockerfile_apps_leave_their_node(farm, change):
    panel = farm.app.state.panel
    panel.db.update("nodes", 1, build_node_id=2)
    app = panel.db.get("apps", make(panel, **change))
    assert remote_build.builder_for(panel, app, deploy.load(panel, app)[0], panel.node(1)) is None


def test_wrong_choices_are_refused_when_saving(farm):
    panel = farm.app.state.panel
    app_id = make(panel)
    page = farm.get(f"/apps/{app_id}/edit").text
    assert 'name="build_on"' in page and '<option value="2" >vps (amd64)' in page and ">dom (" not in page
    data = EditForm(page).data
    save = lambda value: farm.post(f"/apps/{app_id}/edit", data={**data, "build_on": value})  # noqa: E731
    assert save("2").status_code == 204 and panel.db.get("apps", app_id)["build_on"] == "2"
    assert save("99").status_code == 400
    panel.db.update("nodes", 2, info={"version": "6.0.0", "docker": {"Arch": "arm64"}})
    assert save("2").status_code == 400 and farm.post("/nodes/1/builder", data={"builder": "2"}).status_code == 400
    panel.db.update("nodes", 2, info={"version": "5.3.2"})
    assert save("2").status_code == 400
    assert save("1").status_code == 204 and panel.db.get("apps", app_id)["build_on"] == "here"  # ten sam węzeł
    assert "builder" in farm.get("/nodes/1/settings").text


def test_standby_copy_has_the_token_and_survives_a_dead_builder(farm, monkeypatch):
    panel = farm.app.state.panel
    app_id = make(panel)
    account = panel.db.insert("git_accounts", provider="github", name="gh", login="ktos", base_url="https://github.com", token=panel.sealer.seal("ghp_x"), created_at="x")
    git_deploy.update(panel, app_id, account=account)
    app = panel.db.get("apps", app_id)
    assert standby._copy_spec(panel, app, deploy.load(panel, app)[0], cold=True).source.git_token == "ghp_x"

    third = panel.db.insert("nodes", name="zapas", transport="direct", api_url="http://127.0.0.1:1", status="paired", info={"version": "6.0.0"})
    farm.fakes[third] = Node("zapas", farm.seen, port=20009)
    panel.db.update("apps", app_id, build_on="2")
    farm.fakes[2].down = True
    logs = []
    job = type("J", (), {"log": staticmethod(logs.append), "id": "j"})()
    app, spec = panel.db.get("apps", app_id), deploy.load(panel, app)[0]
    import asyncio

    ready = asyncio.run(remote_build.prepare(panel, job, app, spec, panel.node(third), copy=True, fallback=True))
    assert ready.prebuilt is None and any("vps" in line for line in logs)
    assert asyncio.run(remote_build.prepare(panel, job, app, spec, panel.node(2), copy=True)).prebuilt is None  # kopia stoi na budującym


def test_removed_node_is_no_longer_a_builder(farm):
    panel = farm.app.state.panel
    app_id = make(panel)
    panel.db.update("apps", app_id, build_on="2", built_on=2)
    panel.db.update("nodes", 1, build_node_id=2)
    import asyncio

    asyncio.run(sync.remove_node(panel, panel.node(2)))
    app = panel.db.get("apps", app_id)
    assert app["build_on"] is None and app["built_on"] is None and panel.node(1)["build_node_id"] is None
