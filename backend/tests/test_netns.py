"""Kontenery odcięte od sieci właściciela i zacięty Docker."""

import threading
import time

import pytest

from deployra_backend.services import netns
from deployra_common.errors import CodedError
from deployra_common.jobs import Job


@pytest.fixture()
def pair(ctx):
    ctx.wait_seconds = 0
    api = ctx.docker.api
    vpn = api.create_container("gluetun:3", name="vpn", host_config={})["Id"]
    app = api.create_container("nginx:1", name="web", host_config={"network_mode": f"container:{vpn}"})["Id"]
    api.start(vpn)
    api.start(app)
    return api, vpn, app


def cut(ctx):
    return {c["name"]: (c["owner"], c["reason"]) for c in netns.cut_off(ctx, ctx.docker.api.containers(all=True))}


def job():
    return Job("container", "t")


def test_timestamps_compare_with_uneven_fractions():
    assert netns._moment("2026-12-16T05:52:01.51Z") > netns._moment("2026-12-16T05:52:01.5Z")
    assert netns._moment("2026-12-16T05:52:02Z") > netns._moment("2026-12-16T05:52:01.999999999Z")


def test_restarted_owner_cuts_off_and_restart_repairs(ctx, pair):
    api, vpn, app = pair
    assert cut(ctx) == {}
    api.restart(vpn)
    assert cut(ctx) == {"web": ("vpn", "restarted")}
    result = netns.run(ctx, job(), "web")
    assert result == {"container": app, "name": "web", "owner": "vpn", "recreated": False} and cut(ctx) == {}


def test_stopped_owner_must_be_started_first(ctx, pair):
    api, vpn, _ = pair
    api.stop(vpn)
    assert cut(ctx) == {"web": ("vpn", "stopped")}
    with pytest.raises(CodedError, match="vpn"):
        netns.run(ctx, job(), "web")
    api.stop("web")
    assert cut(ctx) == {}  # zatrzymany kontener nie jest „odcięty”


def test_recreated_owner_is_found_by_remembered_name(ctx, pair):
    api, vpn, app = pair
    cut(ctx)  # pętla co minutę zapamiętuje nazwę właściciela
    api.remove_container(vpn)
    assert cut(ctx) == {"web": ("vpn", "gone")}
    with pytest.raises(CodedError):  # następcy jeszcze nie ma
        netns.run(ctx, job(), "web")
    fresh = api.create_container("gluetun:3", name="vpn", host_config={})["Id"]
    api.start(fresh)
    result = netns.run(ctx, job(), "web")
    new = api.inspect_container("web")
    assert result["recreated"] and new["Id"] != app and new["HostConfig"]["NetworkMode"] == f"container:{fresh}"
    assert new["Config"]["Image"] == "nginx:1" and cut(ctx) == {}
    assert sorted(c["Names"][0] for c in api.containers(all=True)) == ["/vpn", "/web"]


def test_failed_recreate_brings_the_old_container_back(ctx, pair):
    api, vpn, app = pair
    cut(ctx)
    api.remove_container(vpn)
    api.start(api.create_container("gluetun:3", name="vpn", host_config={})["Id"])
    api.crash_images.add("nginx:1")
    with pytest.raises(Exception, match="web"):
        netns.run(ctx, job(), "web")
    assert api.inspect_container("web")["Id"] == app


def test_own_network_and_node_itself_are_refused(ctx, pair):
    api, vpn, app = pair
    with pytest.raises(CodedError):
        netns.reattach(ctx, job(), "vpn")
    api._find(app)["labels"] = {"deployra.component": "backend"}
    with pytest.raises(CodedError):
        netns.reattach(ctx, job(), "web")


def test_usage_and_endpoint(api, ctx, pair):
    docker, vpn, _ = pair
    docker.restart(vpn)
    data = api.request("GET", "/api/usage").json()
    assert data["docker"] == {"ok": True} and [c["name"] for c in data["cut_off"]] == ["web"]
    assert api.request("POST", "/api/containers/web/reattach", json={}).json()["job"]["id"]


def test_stuck_docker_is_reported_and_recovers(api, ctx, monkeypatch):
    gate, calls = threading.Event(), []
    real = ctx.docker.api.containers

    def slow(**kwargs):
        calls.append(1)
        gate.wait(10)
        return real(**kwargs)

    monkeypatch.setattr(ctx.docker.api, "containers", slow)
    ctx.usage.docker_wait = 0.2
    first = api.request("GET", "/api/usage").json()
    second = api.request("GET", "/api/usage").json()
    assert first["docker"]["error"] == "timeout" and first["host"] and first["containers"] == []
    assert second["docker"]["since"] == first["docker"]["since"] and len(calls) == 1  # zacięte zapytanie się nie mnoży
    gate.set()
    time.sleep(0.3)
    ctx.usage.docker_wait = 5
    assert api.request("GET", "/api/usage").json()["docker"] == {"ok": True}


def test_docker_down_then_up(api, ctx, monkeypatch):
    real = ctx.docker.api.containers

    def down(**_):
        raise ConnectionError("no daemon")

    monkeypatch.setattr(ctx.docker.api, "containers", down)
    assert api.request("GET", "/api/usage").json()["docker"]["error"] == "no daemon"
    monkeypatch.setattr(ctx.docker.api, "containers", real)
    assert api.request("GET", "/api/usage").json()["docker"] == {"ok": True}
