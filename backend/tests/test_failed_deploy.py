"""Aplikacja, która nie wstała: kontener zostaje zatrzymany, żeby dało się poprawić jej pliki."""

from deployra_backend.services import docker_svc


def spec(image="nginx:zly", **extra):
    return {"slug": "web", "source": {"kind": "image", "image": image}, "container_port": 80, **extra}


def deploy(api, body):
    return api.wait_job(api.request("POST", "/api/apps/deploy", json=body).json()["job"]["id"])


def boxes(ctx):
    return {c["name"]: c for c in ctx.docker.api.containers_.values()}


def test_first_failed_deploy_keeps_stopped_container(api, ctx):
    ctx.docker.api.crash_images.add("nginx:zly")
    result = deploy(api, spec())
    assert result["job"]["status"] == "error" and any("Popraw pliki" in line for line in result["lines"])
    box = boxes(ctx)["app-web.failed"]
    assert list(boxes(ctx)) == ["app-web.failed"] and box["state"] == "exited" and box["labels"]["deployra.app"] == "web"
    assert docker_svc.list_container_files(ctx.docker, box["id"], "/etc")["running"] is False

    assert deploy(api, spec())["job"]["status"] == "error"  # kolejna nieudana próba zastępuje poprzednią
    assert list(boxes(ctx)) == ["app-web.failed"] and boxes(ctx)["app-web.failed"]["id"] != box["id"]

    assert deploy(api, spec("nginx:1.27"))["job"]["status"] == "ok"
    assert list(boxes(ctx)) == ["app-web"] and boxes(ctx)["app-web"]["state"] == "running"


def test_next_deploy_inherits_nothing_from_failed_container(api, ctx):
    ctx.docker.api.crash_images.add("nginx:zly")
    body = spec()
    body["source"]["command"] = ["zle-polecenie"]
    deploy(api, body)
    assert deploy(api, spec("nginx:1.27"))["job"]["status"] == "ok"
    assert boxes(ctx)["app-web"]["command"] is None


def test_container_that_cannot_start_is_kept_and_previous_version_returns(api, ctx):
    start = ctx.docker.api.start

    def broken(cid):
        if ctx.docker.api._find(cid)["image"] == "nginx:zly":
            raise RuntimeError("exec: \"brak\": executable file not found in $PATH")
        start(cid)

    ctx.docker.api.start = broken
    assert deploy(api, spec())["job"]["status"] == "error"
    assert list(boxes(ctx)) == ["app-web.failed"]
    assert deploy(api, spec("nginx:1.27"))["job"]["status"] == "ok"
    before = boxes(ctx)["app-web"]["id"]
    assert deploy(api, spec())["job"]["status"] == "error"
    assert {n: (c["id"], c["state"]) for n, c in boxes(ctx).items()} == {"app-web": (before, "running")}


def test_container_fixed_by_hand_counts_as_previous_version(api, ctx):
    ctx.docker.api.crash_images.add("nginx:zly")
    deploy(api, spec())
    fixed = boxes(ctx)["app-web.failed"]["id"]
    ctx.docker.api.crash_images.clear()
    ctx.docker.api.start(fixed)  # poprawione pliki i „Uruchom”
    ctx.docker.api.crash_images.add("nginx:gorszy")
    assert deploy(api, spec("nginx:gorszy"))["job"]["status"] == "error"
    assert {n: (c["id"], c["state"]) for n, c in boxes(ctx).items()} == {"app-web": (fixed, "running")}


def test_first_zero_downtime_deploy_keeps_container(api, ctx):
    ctx.docker.api.crash_images.add("nginx:zly")
    assert deploy(api, spec(zero_downtime=True))["job"]["status"] == "error"
    assert list(boxes(ctx)) == ["app-web.failed"] and "web#next" not in ctx.state.get("ports")


def test_failed_install_leaves_files_to_edit(api, ctx):
    ctx.docker.api.crash_images.add("node:22-alpine")
    body = {"slug": "web", "source": {"kind": "runtime", "runtime": "node-web"}}
    assert deploy(api, body)["job"]["status"] == "error"
    box = boxes(ctx)["app-web.failed"]
    listing = docker_svc.list_container_files(ctx.docker, box["id"], "/data")
    assert box["state"] == "created" and listing["items"]
    assert str(ctx.config.sites_dir / "web") in box["host_config"]["binds"]
    assert deploy(api, body)["job"]["status"] == "error" and list(boxes(ctx)) == ["app-web.failed"]


def test_remove_app_removes_failed_container(api, ctx):
    ctx.docker.api.crash_images.add("nginx:zly")
    deploy(api, spec())
    job = api.request("POST", "/api/apps/web/remove", json={"delete_data": True}).json()["job"]
    assert api.wait_job(job["id"])["job"]["status"] == "ok" and not boxes(ctx)
