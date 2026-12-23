"""Aplikacje kont z przydziałem: własna sieć, limity, żadnych plików węzła z cudzego repozytorium."""

import os
from types import SimpleNamespace

import pytest

from deployra_backend.services import apps, compose, docker_svc, static_sites
from deployra_common.jobs import Job
from deployra_common.schemas import AppSpec

NET = "deployra-u5"


def run(ctx, **over):
    spec = AppSpec(slug="bot-u5", **{"source": {"kind": "runtime", "runtime": "node-web"}, "network": NET, "memory_mb": 300, "cpus": 1, **over})
    return spec, apps.deploy(ctx, Job("deploy", "x"), spec)


def test_runtime_gets_own_network_and_limits(ctx):
    installs = []
    real = ctx.docker.api.create_host_config
    ctx.docker.api.create_host_config = lambda **kw: installs.append(kw) or real(**kw)
    run(ctx)
    assert len(installs) == 2  # instalacja zależności i sama aplikacja — te same ograniczenia
    for config in installs:
        assert config["network_mode"] == NET and config["pids_limit"] == 1024 and config["security_opt"] == ["no-new-privileges:true"]
        assert config["mem_limit"] == "300m" and config["nano_cpus"] == 10**9


def test_normal_app_stays_in_shared_network(ctx):
    run(ctx, network=None)
    config = docker_svc.find_container(ctx.docker, "app-bot-u5")
    assert config["HostConfig"]["NetworkMode"] == "deployra"
    assert "pids_limit" not in next(c for c in ctx.docker.api.containers_.values() if c["name"] == "app-bot-u5")["host_config"]


def test_internal_app_has_no_host_port(ctx):
    spec, record = run(ctx, internal=True)
    config = next(c for c in ctx.docker.api.containers_.values() if c["name"] == "app-bot-u5")["host_config"]
    assert record["host_port"] is None and not config.get("port_bindings")
    assert "ports" not in compose.expose_override("db", None, 3306, "baza-u5")["services"]["db"]
    _, shared = run(ctx, internal=True, network=None)  # baza administratora: aplikacje dosięgną jej we wspólnej sieci węzła
    config = next(c for c in ctx.docker.api.containers_.values() if c["name"] == "app-bot-u5")["host_config"]
    assert shared["host_port"] is None and not config.get("port_bindings") and config["network_mode"] == ctx.config.docker_network


def test_network_name_is_fixed_and_exact():
    for bad in ("deployra", "host", "deployra-u", "deployra-u5;x", "container:deployra-backend"):
        with pytest.raises(ValueError):
            AppSpec(slug="x", source={"kind": "static"}, network=bad)
    created = []
    api = SimpleNamespace(networks=lambda names: [{"Name": "deployra-u12"}], create_network=lambda name, **_: created.append(name))
    docker_svc.ensure_network(SimpleNamespace(api=api), "deployra-u1")
    assert created == ["deployra-u1"]


def test_stack_joins_account_network_under_app_name():
    joined = []
    api = SimpleNamespace(networks=lambda names: [{"Name": NET}], connect_container_to_network=lambda cid, net, aliases: joined.append((cid, net, aliases)),
                          containers=lambda all, filters: [{"Id": "a", "NetworkSettings": {"Networks": {"baza-u5_default": {}}}},
                                                           {"Id": "b", "NetworkSettings": {"Networks": {NET: {}}}}])  # fmt: skip
    spec = AppSpec(slug="baza-u5", source={"kind": "compose", "compose": "services: {db: {image: mysql}}"}, container_port=3306, network=NET)
    apps._join_network(SimpleNamespace(api=api), spec, "db")
    assert joined == [("a", NET, ["app-baza-u5"])]


def test_own_volume_is_removed_with_the_app(ctx):
    removed = []
    ctx.docker.api.remove_volume = lambda name, **_: removed.append(name)
    run(ctx, volumes=[{"source": f"{NET}-bot-u5-data", "target": "/data"}, {"source": "cudzy", "target": "/x"}])
    apps.remove(ctx, Job("remove", "x"), "bot-u5", True)
    assert removed == [f"{NET}-bot-u5-data"]


def test_repository_links_do_not_leak_node_files(tmp_path):
    secret, repo = tmp_path / "state.json", tmp_path / "repo"
    secret.write_text("SEKRET")
    (repo / "css").mkdir(parents=True)
    (repo / "index.html").write_text("ok")
    try:
        os.symlink(secret, repo / "wyciek.txt")
        os.symlink(tmp_path, repo / "css" / "katalog")
        os.symlink(repo / "index.html", repo / "start.html")
        os.symlink(repo, repo / "petla")
    except OSError:
        pytest.skip("Windows bez prawa do dowiązań")
    sites = tmp_path / "sites"
    sites.mkdir()
    static_sites.publish_dir(sites, "strona", repo, strict=True)
    assert sorted(p.name for p in (sites / "strona").rglob("*")) == ["css", "index.html", "start.html"]


@pytest.mark.parametrize("branch", ["--upload-pack", "-x"])
def test_branch_is_not_an_option(branch):
    with pytest.raises(ValueError):
        AppSpec(slug="x", source={"kind": "git", "git_url": "https://example.com/a.git", "git_branch": branch}, container_port=80)


def test_single_port_entry_reaches_account_apps(ctx):
    """Maszyna z jednym otwartym portem: strona konta działa przez wspólne wejście, choć jest w innej sieci."""
    from deployra_backend.services import ingress

    real = ctx.docker.api.networks
    ctx.docker.api.networks = lambda names=None: [*real(names), {"Id": "n5", "Name": NET}, {"Id": "n6", "Name": "cudza-u5"}]
    ingress.apply(ctx, 20200, "s3cr3t-ingress-token-123", [{"domains": ["a.pl"], "upstream": "app-bot-u5:80"}])
    box = docker_svc.find_container(ctx.docker, ingress.NAME)
    assert ctx.docker.api.containers_[box["Id"]]["networks"] == [NET]
