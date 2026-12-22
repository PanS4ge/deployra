"""Serwery bez kontroli RAM, CPU albo liczby procesów (LXC, OpenVZ, Docker bez roota): aplikacja wstaje bez limitu, a nie wcale."""

from __future__ import annotations

import time

import pytest
import yaml

from deployra_backend.fake_docker import FakeDocker
from deployra_backend.services import apps, compose, docker_svc, limits
from deployra_backend.services.usage import set_memory
from deployra_common.errors import CodedError
from deployra_common.jobs import Job, JobFailed
from deployra_common.schemas import AppSource, AppSpec, ContainerSpec

MISSING = "openat2 /sys/fs/cgroup/docker/0123/{}: no such file or directory: unknown"


@pytest.fixture(autouse=True)
def _clean():
    limits.forget()
    yield
    limits.forget()


def _job() -> Job:
    return Job("test", "test")


def _host(client, name) -> dict:
    return client.api._find(name)["host_config"]


SPEC = ContainerSpec(name="app-blog", image="nginx", memory_mb=256, cpus=1.5, confined=True)


def test_limits_stay_where_the_server_supports_them():
    client = FakeDocker()
    docker_svc.run_container(client, SPEC)
    host = _host(client, "app-blog")
    assert (host["mem_limit"], host["nano_cpus"], host["pids_limit"]) == ("256m", 1_500_000_000, 1024)
    assert limits.LABEL not in client.api._find("app-blog")["labels"]


def test_refused_limit_is_dropped_and_remembered():
    client, log = FakeDocker(), []
    client.api.refused = {"memory", "pids"}
    docker_svc.run_container(client, SPEC, log=log.append)
    box = client.api._find("app-blog")
    assert box["state"] == "running" and "mem_limit" not in box["host_config"] and "pids_limit" not in box["host_config"]
    assert box["host_config"]["nano_cpus"] and box["labels"][limits.LABEL] == "256"  # procesor zostaje, limit RAM-u jest zapisany
    assert "RAM" in log[-1] and len(client.api.containers(all=True)) == 1
    log.clear()
    docker_svc.run_container(client, SPEC.model_copy(update={"name": "app-dwa"}), log=log.append)
    assert len(log) == 1  # drugi raz od razu bez limitu, zostaje samo ostrzeżenie


def test_knowledge_expires(monkeypatch):
    client = FakeDocker()
    client.api.refused = {"memory"}
    docker_svc.run_container(client, SPEC)
    client.api.refused = set()  # dostawca włączył obsługę
    assert "memory" in limits.missing(client)
    later = time.monotonic() + limits.TTL + 1
    monkeypatch.setattr(limits.time, "monotonic", lambda: later)
    assert limits.missing(client) == frozenset()


@pytest.mark.parametrize(("details", "gone"), [
    ({"MemoryLimit": False}, "mem_limit"), ({"PidsLimit": False}, "pids_limit"), ({"CpuCfsQuota": False}, "nano_cpus"), ({"CgroupDriver": "none"}, "mem_limit"),
])  # fmt: skip
def test_docker_info_is_enough_to_skip_a_limit(details, gone):
    client = FakeDocker()
    client.details = details
    docker_svc.run_container(client, SPEC)
    assert gone not in _host(client, "app-blog")


def test_missing_swap_keeps_the_memory_limit():
    client = FakeDocker()
    client.details = {"SwapLimit": False}
    docker_svc.run_container(client, SPEC)
    assert _host(client, "app-blog")["mem_limit"] == "256m" and _host(client, "app-blog")["memswap_limit"] == -1


def test_more_cpus_than_the_server_has():
    client, log = FakeDocker(), []
    client.details = {"NCPU": 1}
    docker_svc.run_container(client, SPEC, log=log.append)
    assert _host(client, "app-blog")["nano_cpus"] == 1_000_000_000 and "1.5" in log[0]


@pytest.mark.parametrize(("error", "found"), [
    (MISSING.format("memory.max"), {"memory"}), (MISSING.format("memory.swap.max"), {"swap"}), (MISSING.format("pids.max"), {"pids"}),
    (MISSING.format("cpu.weight"), {"cpu"}), ("write /sys/fs/cgroup/memory/docker/1/memory.memsw.limit_in_bytes: permission denied", {"swap"}),
    ("NanoCPUs can not be set, as your kernel does not support CPU CFS scheduler or the cgroup is not mounted", {"cpu"}),
    ("exec: \"python\": executable file not found in $PATH", set()), ("open /app/memory.max.txt.conf: is a directory", set()),
    ("bind source path does not exist: /srv/cpu", set()),
])  # fmt: skip
def test_reading_the_error(error, found):
    assert limits.learn(FakeDocker(), error) == found


@pytest.mark.parametrize(("error", "word"), [
    ('open sysctl net.ipv4.ip_unprivileged_port_start file: reopen fd 8: permission denied', "AppArmor"),
    ("can't initialize iptables table `nat': Table does not exist (do you need to insmod?)", "OpenVZ"),
    ("no matching manifest for linux/arm64/v8 in the manifest list entries", "aarch64"),
    ('cannot enter cgroupv2 "/sys/fs/cgroup/docker" with domain controllers -- it is in threaded mode', "cgroup"),
    ("unable to join session keyring: unable to create session key: disk quota exceeded", "maxkeys"),
])  # fmt: skip
def test_problems_only_the_provider_can_fix_are_explained(error, word):
    client = FakeDocker()
    client.details = {"Architecture": "aarch64"}

    def broken(cid):
        raise RuntimeError(error)

    client.api.start = broken
    with pytest.raises(CodedError, match=word) as failed:
        docker_svc.run_container(client, SPEC)
    assert failed.value.code == "DPL-HOST" and error[:30] in str(failed.value)


def test_other_errors_stay_as_they_were():
    client = FakeDocker()

    def broken(cid):
        raise RuntimeError("port is already allocated")

    client.api.start = broken
    with pytest.raises(RuntimeError, match="already allocated"):
        docker_svc.run_container(client, SPEC)


def test_deploy_logs_the_warning_and_usage_knows_the_wanted_limit(ctx):
    ctx.docker.api.refused = {"memory"}
    job = _job()
    apps.deploy(ctx, job, AppSpec(slug="blog", source=AppSource(kind="image", image="nginx"), container_port=80, memory_mb=300))
    assert any("RAM" in line for line in job.lines)
    app = ctx.usage.collect(ctx)["apps"]["blog"]
    assert app["limit"] == 300 * 1024 * 1024 and app["soft"] is True
    with pytest.raises(ValueError, match="RAM"):
        set_memory(ctx, "app-blog", 200)


def test_memory_without_cgroup_comes_from_processes(ctx, monkeypatch):
    apps.deploy(ctx, _job(), AppSpec(slug="blog", source=AppSource(kind="image", image="nginx"), container_port=80))
    monkeypatch.setattr(ctx.docker.api, "stats", lambda *a, **k: {"memory_stats": {}, "cpu_stats": {}})
    monkeypatch.setattr(ctx.docker.api, "top", lambda cid, args="": {"Titles": ["PID", "RSS"], "Processes": [["1", "2048"], ["7", "1024"]]})
    assert ctx.usage.collect(ctx)["apps"]["blog"]["mem"] == 3 * 1024 * 1024


def test_starting_an_old_container_with_a_limit_says_what_to_do():
    client = FakeDocker()
    cid = docker_svc.run_container(client, SPEC, start=False)
    client.api.refused = {"memory"}
    with pytest.raises(ValueError, match="RAM"):
        docker_svc.container_action(client, cid, "start")


# --- compose ----------------------------------------------------------------------------------------------------------

STACK = """x-common: &common
  mem_limit: 512m
  restart: unless-stopped
services:
  web:
    <<: *common
    image: nginx
    ports: [22:22, "80:80"]
    environment: {FLAGA: yes, LICZBA: 010}
    cpus: 4
    pids_limit: 100
    deploy:
      resources:
        limits: {memory: 1g, cpus: "2"}
        reservations: {memory: 64m}
  db:
    image: mariadb
    cpus: 0.5
    mem_limit: 256m
"""


def test_compose_loses_only_what_the_server_lacks():
    text, lost = limits.fit_compose(STACK, {"memory", "pids"})
    assert lost == {"memory", "pids"} and "mem_limit" not in text and "pids_limit" not in text and "memory" not in text
    assert "22:22" in text and "FLAGA: yes" in text and "LICZBA: 010" in text  # zapis wartości bez zmian
    data = yaml.safe_load(text)["services"]
    assert data["web"]["restart"] == "unless-stopped" and data["web"]["deploy"]["resources"]["limits"] == {"cpus": "2"} and data["db"]["cpus"] == 0.5
    assert limits.fit_compose(STACK, frozenset()) == (STACK, set())


def test_compose_without_swap_and_with_fewer_cores():
    text, lost = limits.fit_compose(STACK, {"swap"}, cores=2)
    data = yaml.safe_load(text)["services"]
    assert not lost and data["db"]["memswap_limit"] == -1 and data["db"]["mem_limit"] == "256m"
    assert data["web"]["cpus"] == 2 and data["db"]["cpus"] == 0.5


def test_stack_retries_from_a_copy_and_keeps_the_original(ctx, tmp_path, monkeypatch):
    compose.write_stack(tmp_path, "blog", STACK)
    used = []

    def fake(job, cmd, cwd=None, env=None, shown=None, seen=None):
        path = cmd[cmd.index("-f") + 1]
        used.append(path)
        if "mem_limit" in open(path, encoding="utf-8").read():
            seen.append("Error response from daemon: " + MISSING.format("memory.max") + "\n")
            raise JobFailed("kod 1")

    monkeypatch.setattr(compose, "run_streaming", fake)
    job = _job()
    compose.up(job, tmp_path, "blog", client=ctx.docker)
    assert [p.rsplit("deployra", 1)[-1][-11:] for p in used][-1] == "compose.yml" and used[0] != used[1]
    assert (tmp_path / "blog" / compose.COMPOSE_FILE).read_text(encoding="utf-8") == STACK
    assert any("RAM" in line for line in job.lines)
    limits.forget()
    monkeypatch.setattr(compose, "run_streaming", lambda *a, **k: None)
    compose.up(job, tmp_path, "blog", client=ctx.docker)
    assert not (tmp_path / "blog" / compose.FITTED_FILE).exists()  # serwer umie już limity, więc wraca oryginał


# --- opis węzła --------------------------------------------------------------------------------------------------------


def test_summary_confirms_a_suspicion_with_a_probe(tmp_path, monkeypatch):
    controllers = tmp_path / "cgroup.controllers"
    controllers.write_text("cpuset cpu io pids\n")
    monkeypatch.setattr(limits, "CONTROLLERS", controllers)
    client = FakeDocker()
    docker_svc.run_container(client, ContainerSpec(name="cos", image="nginx"))
    assert limits.summary(client)["missing"] == []  # samo podejrzenie nie wystarczy
    client.api.refused = {"memory"}
    assert limits.summary(client)["missing"] == ["memory", "swap"]
    assert [c["Names"] for c in client.api.containers(all=True)] == [["/cos"]]  # po próbie nic nie zostaje


def test_summary_names_unusual_hosting():
    client = FakeDocker()
    client.details = {"Driver": "vfs", "Architecture": "aarch64", "SecurityOptions": ["name=rootless"]}
    assert limits.summary(client)["notes"] == ["rootless", "vfs", "arm"]
