"""Historia wersji aplikacji: zapis po wdrożeniu, powrót, przypięcie i automatyka, która go nie nadpisuje."""

import json

import pytest
from deployra_common.jobs import JobFailed
from test_git import A, B, REPO, account, deploys, git_app, hook, hub, run  # noqa: F401 — fixtures
from test_resources import job_of, make_app, nodes, wait_job  # noqa: F401 — fixture

from deployra_panel.services import app_updates, app_versions, deploy, git_deploy, relay

D1, D2 = "sha256:" + "1" * 64, "sha256:" + "2" * 64


@pytest.fixture
def world(admin, nodes, monkeypatch):  # noqa: F811
    """Węzeł, który jak prawdziwy zwraca sumę kontrolną obrazu albo commit."""
    panel, state = admin.app.state.panel, {"digest": D1, "sha": A, "subject": "Pierwsza", "fail": False}

    async def follow(client, path, body, job, prefix=""):
        client.calls.append(("JOB", path, body))
        if path != "/api/apps/deploy":
            return {"result": {}}
        if state["fail"]:
            raise JobFailed("nie wstaje")
        source, port = body["source"], {"host_port": client.port if body.get("container_port") else None}
        if source.get("git_url"):
            sha = source.get("git_commit") or state["sha"]
            return {"result": {**port, "sha": sha, "subject": {A: "Pierwsza", B: "Druga"}[sha]}}
        if source["kind"] == "image":
            repo, _, digest = source["image"].partition("@")
            return {"result": {**port, "repo": repo.rpartition(":")[0] or repo, "digest": digest or state["digest"]}}
        return {"result": port}

    monkeypatch.setattr(relay, "start_and_follow", follow)
    old = panel.db.execute
    old("UPDATE nodes SET info = ?", [json.dumps({"version": "6.0.0"})])
    return state


def fresh(admin, app):
    return admin.app.state.panel.db.get("apps", app["id"])


def redeploy(admin, app):
    job = wait_job(admin.app.state.panel, job_of(admin.post(f"/apps/{app['id']}/deploy")))
    assert job.status == "ok", job.lines


def listed(admin, app):
    return app_versions.versions(admin.app.state.panel, fresh(admin, app))


def edit(admin, app, **values):
    data = {"kind": "image", "image": "nginx:1.27", "container_port": "80", "name": "Web", "domains": "web.example.com", "decision": "deploy", **values}
    job = wait_job(admin.app.state.panel, job_of(admin.post(f"/apps/{app['id']}/edit", data=data)))
    assert job.status == "ok", job.lines


def back(admin, app, version, **data):
    return wait_job(admin.app.state.panel, job_of(admin.post(f"/apps/{app['id']}/versions/{version}/restore", data=data)))


def test_records_what_was_deployed_and_what_changed(admin, nodes, world):  # noqa: F811
    app = make_app(admin, nodes, image="nginx:1.27", env="HASLO=tajne1")
    redeploy(admin, app)
    assert [(v["title"], v["ref"], v["current"]) for v in listed(admin, app)] == [("nginx:1.27", "1" * 12, True)]  # to samo wdrożenie to nie nowa wersja
    world["digest"] = D2
    redeploy(admin, app)
    edit(admin, app, env="HASLO=tajne2\nNOWA=x")
    items = listed(admin, app)
    assert len(items) == 3 and "HASLO, NOWA" in items[0]["changes"][0] and len(items[1]["changes"]) == 1 and items[2]["changes"] == []
    page = admin.get(f"/apps/{app['id']}/versions").text
    assert "HASLO" in page and "tajne" not in page
    assert "tajne" not in json.dumps(admin.app.state.panel.db.fetchall("SELECT * FROM app_versions"))


def test_return_keeps_settings_and_pins_the_image(admin, nodes, world):  # noqa: F811
    panel = admin.app.state.panel
    app = make_app(admin, nodes, image="nginx:1.27", env="A=1")
    first = listed(admin, app)[0]["id"]
    world["digest"] = D2
    edit(admin, app, env="A=2", image="nginx:1.28", domains="nowa.example.com")
    panel.db.insert("app_updates", app_id=app["id"], items=[{"image": "nginx:1.28", "build": True}], checked_at=1, notified="")
    assert back(admin, app, first).status == "ok"
    sent = deploys(nodes[1])[-1]
    assert sent["source"]["image"] == f"nginx@{D1}" and sent["env"] == {"A": "2"} and sent["verify"]
    spec, options = deploy.load(panel, fresh(admin, app))
    assert app_versions.pinned(spec, options)["image"] == "nginx:1.27" and not panel.db.get("app_updates", app["id"], key="app_id")
    assert "/versions/latest" in admin.get(f"/apps/{app['id']}").text

    edit(admin, app, env="A=3", image=spec.source.image, domains="nowa.example.com")  # zmiana zmiennych nie kończy przypięcia
    assert app_versions.is_pinned(panel, fresh(admin, app))
    job = wait_job(panel, job_of(admin.post(f"/apps/{app['id']}/versions/latest")))
    assert job.status == "ok" and deploys(nodes[1])[-1]["source"]["image"] == "nginx:1.27" and not app_versions.is_pinned(panel, fresh(admin, app))
    assert admin.post(f"/apps/{app['id']}/versions/latest").status_code == 400


def test_return_with_settings_keeps_domains(admin, nodes, world):  # noqa: F811
    app = make_app(admin, nodes, image="nginx:1.27", env="A=1", memory_mb="128")
    first = listed(admin, app)[0]["id"]
    edit(admin, app, env="A=2", image="nginx:1.28", domains="nowa.example.com", memory_mb="256")
    assert back(admin, app, first, with_settings="1").status == "ok"
    sent = deploys(nodes[1])[-1]
    assert sent["env"] == {"A": "1"} and sent["domains"] == ["nowa.example.com"]
    assert deploy.load(admin.app.state.panel, fresh(admin, app))[0].memory_mb == 128


def test_failed_return_leaves_everything_as_it_was(admin, nodes, world):  # noqa: F811
    app = make_app(admin, nodes, image="nginx:1.27")
    first = listed(admin, app)[0]["id"]
    edit(admin, app, image="nginx:1.28")
    before = fresh(admin, app)["spec"]
    world["fail"] = True
    assert back(admin, app, first).status == "error"
    assert fresh(admin, app)["spec"] == before and listed(admin, app)[0]["title"] == "nginx:1.28"


def test_pinned_commit_is_not_replaced(admin, nodes, world, hub, account):  # noqa: F811
    panel = admin.app.state.panel
    world["sha"] = A
    app = make_app(admin, nodes, kind="git", image="", git_url=REPO, git_branch="main", git_mode="runtime", runtime="node-web", container_port="3000",
                   git_account=str(account["id"]), git_auto="1")  # fmt: skip
    world["sha"] = B
    redeploy(admin, app)
    items = listed(admin, app)
    assert [v["title"] for v in items] == ["Druga", "Pierwsza"]
    assert back(admin, app, items[1]["id"]).status == "ok"
    source = deploys(nodes[1])[-1]["source"]
    assert source["git_commit"] == A and source["git_branch"] == "main" and source["git_token"] == "dobry-token"
    assert [v["title"] for v in listed(admin, app)] == ["Pierwsza", "Druga"]  # ta sama wersja wraca na górę

    count = len(deploys(nodes[1]))
    hub.heads["main"] = B
    assert "ignored" in hook(admin, fresh(admin, app), {"ref": "refs/heads/main", "after": B}).json()
    run(admin, git_deploy.check, panel, fresh(admin, app))
    git_deploy.update(panel, app["id"], pending=B, checked_at=9e12)
    run(admin, git_deploy.tick, panel)
    assert len(deploys(nodes[1])) == count and git_deploy.settings(fresh(admin, app))["pending"] is None

    assert wait_job(panel, job_of(admin.post(f"/apps/{app['id']}/versions/latest"))).status == "ok"
    assert deploys(nodes[1])[-1]["source"]["git_commit"] is None


def test_auto_update_leaves_pinned_app_alone(admin, nodes, world):  # noqa: F811
    panel = admin.app.state.panel
    app = make_app(admin, nodes, image="nginx:1.27")
    assert back(admin, app, listed(admin, app)[0]["id"]).status == "ok"
    panel.db.insert("app_updates", app_id=app["id"], items=[{"image": "nginx:1.27", "build": True}], checked_at=1, notified="")
    config = {**app_updates.DEFAULTS, "mode": "auto"}
    assert run(admin, app_updates.auto_update, panel, config) == []


def test_old_node_and_foreign_version(admin, nodes, world):  # noqa: F811
    panel = admin.app.state.panel
    app = make_app(admin, nodes, image="nginx:1.27")
    version = listed(admin, app)[0]["id"]
    other = make_app(admin, nodes, image="nginx:1.27", slug="inna", domains="inna.example.com")
    other = panel.db.get("apps", "inna", key="slug") or other
    assert admin.post(f"/apps/{other['id']}/versions/{version}/restore").status_code == 400
    panel.db.execute("UPDATE nodes SET info = ?", [json.dumps({"version": "5.3.2"})])
    refused = admin.post(f"/apps/{app['id']}/versions/{version}/restore")
    assert refused.status_code == 400 and "6.0.0" in refused.headers["HX-Trigger"]
    assert "/rollback" in admin.get(f"/apps/{app['id']}").text


def test_versions_disappear_with_the_app_and_have_a_limit(admin, nodes, world, monkeypatch):  # noqa: F811
    panel = admin.app.state.panel
    monkeypatch.setattr(app_versions, "KEEP", 2)
    app = make_app(admin, nodes, image="nginx:1.27")
    for tag in ("1", "2", "3"):
        edit(admin, app, image=f"nginx:{tag}")
    assert [v["title"] for v in listed(admin, app)] == ["nginx:3", "nginx:2"]
    wait_job(panel, admin.post(f"/apps/{app['id']}/remove").headers["HX-Redirect"].rsplit("/", 1)[1].replace("?job=", ""))
    assert not panel.db.fetchall("SELECT id FROM app_versions")
