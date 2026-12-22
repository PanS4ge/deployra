"""Zamiana kontenerów i stacków spoza Deployry na aplikacje: plik compose odtworzony z `docker inspect`, nic nie ginie."""

import pytest
import yaml

from deployra_backend.services import apps, compose, stackify, transfer
from deployra_common.jobs import JobFailed
from deployra_common.schemas import AppSpec
from test_adopt import make_container, run

P, S = stackify.PROJECT, stackify.SERVICE


class Api:
    """Tyle Dockera, ile czyta stackify."""

    def __init__(self, *infos, images=None, volumes=None, networks=None):
        self.infos, self.images_, self.volumes_, self.nets = {i["Id"]: i for i in infos}, images or {}, volumes or {}, networks or {}

    def containers(self, all=False, filters=None):
        return [{"Id": i["Id"], "Labels": i["Config"]["Labels"], "Mounts": i.get("Mounts")} for i in self.infos.values()]

    def inspect_container(self, cid):
        return next(i for i in self.infos.values() if i["Id"].startswith(cid))

    def inspect_image(self, ref):
        return self.images_[ref]

    def inspect_volume(self, name):
        return self.volumes_[name]

    def inspect_network(self, name):
        return self.nets[name]


class Client:
    def __init__(self, *infos, **kwargs):
        self.api = Api(*infos, **kwargs)


def info(cid, name, image, labels=None, host=None, networks=None, mounts=None, **config):
    return {"Id": cid * 64, "Name": f"/{name}", "Image": image, "Config": {"Image": image, "Labels": labels or {}, "Hostname": cid * 12, **config},
            "HostConfig": host or {}, "NetworkSettings": {"Networks": networks or {}}, "Mounts": mounts or []}  # fmt: skip


def labels(service, number=1, **more):
    return {P: "sklep", S: service, "com.docker.compose.container-number": str(number), "com.docker.compose.config-hash": "abc", **more}


def shop():
    web = info("a", "sklep-web-1", "nginx:alpine", labels("web", **{"com.docker.compose.depends_on": "db:service_healthy:false,cron:service_started:false",
                                                                    "traefik.enable": "true", "maintainer": "nginx"}),
               host={"PortBindings": {"80/tcp": [{"HostIp": "", "HostPort": "20080"}, {"HostIp": "::", "HostPort": "20080"}],
                                      "443/tcp": [{"HostIp": "127.0.0.1", "HostPort": "8443"}]},
                     "RestartPolicy": {"Name": "unless-stopped"}, "NetworkMode": "sklep_default", "Memory": 256 * 1048576, "NanoCpus": 500_000_000},
               networks={"sklep_default": {"Aliases": ["web", "a" * 12, "sklep-web-1"]}, "proxy": {"Aliases": ["sklep"]}},
               mounts=[{"Type": "bind", "Source": "/srv/www", "Destination": "/usr/share/nginx/html", "RW": False}],
               Env=["PATH=/bin", "NGINX_VERSION=1", "HASLO=a$b{c}"], Cmd=["nginx"], ExposedPorts={"80/tcp": {}, "443/tcp": {}, "9000/tcp": {}})  # fmt: skip
    db = info("b", "sklep-db-1", "postgres:16", labels("db"),
              host={"RestartPolicy": {"Name": "on-failure", "MaximumRetryCount": 3}, "NetworkMode": "sklep_default", "ShmSize": 128 * 1048576},
              networks={"sklep_default": {"Aliases": ["db"], "IPAMConfig": None}},
              mounts=[{"Type": "volume", "Name": "sklep_baza", "Destination": "/var/lib/postgresql/data", "RW": True},
                      {"Type": "volume", "Name": "f" * 64, "Destination": "/tmp/cache", "RW": True}],
              Healthcheck={"Test": ["CMD-SHELL", "pg_isready -U $POSTGRES_USER"], "Interval": 10_000_000_000, "Retries": 5})  # fmt: skip
    cron = info("c", "sklep_cron_1", "sklep-cron", labels("cron"), host={"NetworkMode": "container:" + "b" * 64}, Entrypoint=["/run.sh"], Cmd=["--co", "5"])
    job = info("d", "sklep-migrate-run-1", "sklep-cron", labels("migrate", **{"com.docker.compose.oneoff": "True"}))
    images = {"nginx:alpine": {"RepoDigests": ["nginx@sha256:1"], "Config": {"Env": ["PATH=/bin", "NGINX_VERSION=1"], "Cmd": ["nginx"],
                                                                             "Labels": {"maintainer": "nginx"}}},
              "postgres:16": {"RepoDigests": ["postgres@sha256:2"], "Config": {}}, "sklep-cron": {"RepoDigests": [], "Config": {}}}  # fmt: skip
    return Client(web, db, cron, job, images=images,
                  volumes={"sklep_baza": {"Labels": {P: "sklep", "com.docker.compose.volume": "baza"}}, "f" * 64: {"Labels": {}}},
                  networks={"sklep_default": {"Driver": "bridge", "Labels": {P: "sklep", "com.docker.compose.network": "default"}},
                            "proxy": {"Driver": "bridge", "Labels": {}}})  # fmt: skip


def test_stack_is_rebuilt_from_running_containers():
    plan = stackify.stack(shop(), "sklep")
    data = yaml.safe_load(plan["compose"])
    web, db, cron = data["services"]["web"], data["services"]["db"], data["services"]["cron"]
    assert set(data["services"]) == {"web", "db", "cron"}  # jednorazowe `compose run` to nie usługa
    assert web["ports"] == ["20080:80", "127.0.0.1:8443:443"] and web["volumes"] == ["/srv/www:/usr/share/nginx/html:ro"]
    assert web["environment"] == {"HASLO": "a$$b{c}"} and web["labels"] == {"traefik.enable": "true"}  # bez tego, co wnosi obraz
    assert "command" not in web and "container_name" not in web and "hostname" not in web
    assert web["mem_limit"] == "256m" and web["cpus"] == 0.5 and web["restart"] == "unless-stopped"
    assert web["depends_on"] == {"db": {"condition": "service_healthy"}, "cron": {"condition": "service_started"}}
    assert web["networks"] == {"proxy": {"aliases": ["sklep"]}, "default": None}
    assert data["networks"] == {"proxy": {"name": "proxy", "external": True}}  # domyślną sieć stacka compose zna sam
    # dane: wolumeny pod dokładnie tymi samymi nazwami i nietykalne dla compose
    assert data["volumes"]["baza"] == {"name": "sklep_baza", "external": True}
    assert "baza:/var/lib/postgresql/data" in db["volumes"] and {"name": "f" * 64, "external": True} in data["volumes"].values()
    assert db["restart"] == "on-failure:3" and db["shm_size"] == "128m" and "networks" not in db
    assert db["healthcheck"] == {"test": ["CMD-SHELL", "pg_isready -U $$POSTGRES_USER"], "interval": "10s", "retries": 5}
    assert cron["network_mode"] == "service:db" and cron["entrypoint"] == ["/run.sh"] and cron["command"] == ["--co", "5"]
    assert cron["pull_policy"] == "never" and any("sklep-cron" in n for n in plan["notes"])  # zbudowany na miejscu
    assert plan["ports"][0] == {"service": "web", "container": 80, "host": 20080, "public": True}
    assert {"service": "web", "container": 443, "host": 8443, "public": False} in plan["ports"]


def test_static_addresses_and_replicas():
    first = info("a", "sklep-api-1", "api", labels("api"), networks={"sklep_wew": {"IPAMConfig": {"IPv4Address": "10.5.0.4"}}})
    second = info("b", "sklep-api-2", "api", labels("api", 2), networks={"sklep_wew": {}})
    net = {"Labels": {P: "sklep", "com.docker.compose.network": "wew"}, "Driver": "bridge"}
    data = yaml.safe_load(stackify.stack(Client(second, first, networks={"sklep_wew": net}), "sklep")["compose"])
    assert data["services"]["api"]["scale"] == 2 and data["services"]["api"]["networks"] == {"wew": {"ipv4_address": "10.5.0.4"}}
    assert data["networks"]["wew"] == {"name": "sklep_wew", "external": True}  # odtworzona od nowa dostałaby inną podsieć


def test_single_container_reports_what_a_plain_app_would_lose():
    game = info("a", "Moja Gra", "gra:1", host={"PortBindings": {"7777/udp": [{"HostPort": "7777"}], "8080/tcp": [{"HostPort": "8080"}]},
                                                "Devices": [{"PathOnHost": "/dev/dri", "PathInContainer": "/dev/dri", "CgroupPermissions": "rwm"}],
                                                "Privileged": True, "CapAdd": ["NET_ADMIN"], "Binds": None})  # fmt: skip
    out = stackify.single(Client(game), game)
    service = yaml.safe_load(out["compose"])["services"][out["service"]]
    assert out["service"] == "moja-gra" and service["container_name"] == "Moja Gra"
    assert service["ports"] == ["7777:7777/udp", "8080:8080"] and service["devices"] == ["/dev/dri:/dev/dri:rwm"]
    assert out["extras"] == ["ports", "cap_add", "devices", "privileged"]
    plain = info("b", "blog", "ghost:5", host={"PortBindings": {"2368/tcp": [{"HostPort": "2368"}]}}, networks={"bridge": {}})
    assert stackify.single(Client(plain), plain)["extras"] == []
    local = info("c", "baza", "redis", host={"PortBindings": {"6379/tcp": [{"HostIp": "127.0.0.1", "HostPort": "6379"}]}})
    assert stackify.single(Client(local), local)["extras"] == ["ports"]
    host_net = info("d", "dns", "dns", host={"NetworkMode": "host"}, networks={"host": {}})
    assert yaml.safe_load(stackify.single(Client(host_net), host_net)["compose"])["services"]["dns"]["network_mode"] == "host"


# --- węzeł: plan i wdrożenie -------------------------------------------------------------------------------------------

STACK = "services:\n  web:\n    image: nginx:alpine\n    ports: ['20080:80']\n"


@pytest.fixture
def commands(monkeypatch):
    calls = []
    monkeypatch.setattr(compose, "run_streaming", lambda job, cmd, **kw: calls.append([c for c in cmd if not c.startswith(("/", "C:", "-"))]))
    return calls


def _spec(**extra):
    return {"slug": "sklep", "source": {"kind": "compose", "compose": STACK, "expose_service": "web"}, "container_port": 80, **extra}


def test_plan_of_own_and_foreign_stack(api, ctx):
    ctx.docker.api.create_container("nginx:alpine", name="sklep-web-1", labels={P: "sklep", S: "web"},
                                    host_config={"port_bindings": {"80/tcp": 20080}})  # fmt: skip
    plan = api.request("GET", "/api/stacks/sklep/plan").json()
    assert plan["rebuilt"] and "nginx:alpine" in plan["compose"] and plan["ports"][0]["host"] == 20080
    compose.write_stack(ctx.config.stacks_dir, "sklep", STACK, {"HASLO": "x"})
    plan = api.request("GET", "/api/stacks/sklep/plan").json()
    assert not plan["rebuilt"] and plan["compose"] == STACK and plan["env"] == {"HASLO": "x"} and plan["ports"][0]["service"] == "web"
    assert api.request("GET", "/api/stacks/nie-ma/plan").status_code == 404


def test_app_never_overwrites_a_plain_stack(api, ctx, commands):
    cid = ctx.docker.api.create_container("nginx:alpine", name="sklep-web-1", labels={P: "sklep", S: "web"}, host_config={"port_bindings": {"80/tcp": 20080}})["Id"]
    ctx.docker.api.start(cid)
    refused = run(api, "POST", "/api/apps/deploy", _spec())
    assert refused["job"]["status"] == "error" and "sklep" in refused["job"]["error"] and commands == []
    done = run(api, "POST", "/api/apps/deploy", _spec(host_port=20080, takeover=True))
    assert done["job"]["status"] == "ok", done["lines"]
    assert done["job"]["result"]["host_port"] == 20080  # port trzyma nasz własny stack, więc zostaje
    assert not any("pull" in c for c in commands)  # zamiana nie podmienia obrazów na nowsze
    commands.clear()
    assert run(api, "POST", "/api/apps/deploy", _spec(host_port=20080))["job"]["status"] == "ok"
    assert any("pull" in c for c in commands)


def test_background_stack_publishes_nothing(api, ctx, commands):
    result = run(api, "POST", "/api/apps/deploy", _spec(background=True, host_port=20080))["job"]["result"]
    assert result["host_port"] is None and "sklep" not in ctx.state.get("ports", {})
    override = yaml.safe_load((ctx.config.stacks_dir / "sklep" / compose.OVERRIDE_FILE).read_text(encoding="utf-8"))
    assert override == {"services": {"web": {"labels": {"deployra.app": "sklep"}}}}


def test_service_in_host_network_keeps_its_own_port(api, ctx, commands):
    text = "services:\n  dns:\n    image: dns\n    network_mode: host\n"
    spec = {"slug": "dns", "source": {"kind": "compose", "compose": text}, "container_port": 5380}
    result = run(api, "POST", "/api/apps/deploy", spec)["job"]["result"]
    assert result["host_port"] == 5380
    assert "ports" not in (ctx.config.stacks_dir / "dns" / compose.OVERRIDE_FILE).read_text(encoding="utf-8")


def test_background_image_app(api, ctx):
    spec = {"slug": "bot", "source": {"kind": "image", "image": "bot:1"}, "background": True}
    assert run(api, "POST", "/api/apps/deploy", spec)["job"]["status"] == "ok"
    box = next(c for c in ctx.docker.api.containers_.values() if c["name"] == "app-bot")
    assert not box["ports"] and box["state"] == "running"
    with pytest.raises(ValueError):
        AppSpec(slug="bot", source={"kind": "image", "image": "bot:1"})  # sam brak portu to dalej pomyłka


def test_container_becomes_a_stack_and_returns_when_it_fails(api, ctx, monkeypatch):
    cid = make_container(ctx)
    plan = api.request("GET", f"/api/containers/{cid}/adopt-plan").json()
    spec = {"slug": "redis", "source": {"kind": "compose", "compose": plan["compose"], "expose_service": plan["service"]}, "background": True, "takeover": True}

    def refuse(job, cmd, **kw):
        if "up" in cmd:
            raise JobFailed("kod 1")

    monkeypatch.setattr(compose, "run_streaming", refuse)
    assert run(api, "POST", "/api/apps/redis/adopt", {"container": cid, "spec": spec})["job"]["status"] == "error"
    original = ctx.docker.api.containers_[cid]
    assert original["name"] == "moj-redis" and original["state"] == "running" and not (ctx.config.stacks_dir / "redis").exists()

    monkeypatch.setattr(compose, "run_streaming", lambda *a, **k: None)
    assert run(api, "POST", "/api/apps/redis/adopt", {"container": cid, "spec": spec})["job"]["status"] == "ok"
    assert ctx.docker.api.containers_[cid]["name"] == "moj-redis-pre-deployra"


def test_failed_adoption_leaves_a_stack_of_the_same_name(api, ctx, commands):
    compose.write_stack(ctx.config.stacks_dir, "redis", STACK)
    cid = make_container(ctx)
    spec = {"slug": "redis", "source": {"kind": "compose", "compose": STACK}, "container_port": 80, "takeover": True}
    assert run(api, "POST", "/api/apps/redis/adopt", {"container": cid, "spec": spec})["job"]["status"] == "error"
    assert (ctx.config.stacks_dir / "redis" / compose.COMPOSE_FILE).exists() and ctx.docker.api.containers_[cid]["name"] == "moj-redis"


def test_move_and_removal_cover_every_volume(ctx, monkeypatch):
    api = ctx.docker.api
    api.create_volume("sklep_baza", labels={P: "sklep"})
    listed = [{"Id": "x", "Labels": {P: "sklep"}, "Mounts": [{"Type": "volume", "Name": "reczny"}, {"Type": "bind", "Source": "/srv"}]}]
    monkeypatch.setattr(api, "containers", lambda **_: listed)
    names = {v["name"] for v in transfer.app_volumes(ctx, "sklep", AppSpec(**_spec()))[0]}
    assert names == {"sklep_baza", "reczny"}


def test_delete_with_data_removes_external_volumes_of_the_stack(api, ctx, commands):
    run(api, "POST", "/api/apps/deploy", _spec())
    ctx.docker.api.create_volume("sklep_baza", labels={P: "sklep"})
    ctx.docker.api.create_volume("cudzy", labels={P: "inny"})

    class Job:
        lines = []

        def log(self, line):
            self.lines.append(line)

    apps.remove(ctx, Job(), "sklep", delete_data=False)
    assert "sklep_baza" in {v["Name"] for v in ctx.docker.api.volumes_}
    run(api, "POST", "/api/apps/deploy", _spec())
    apps.remove(ctx, Job(), "sklep", delete_data=True)
    left = {v["Name"] for v in ctx.docker.api.volumes_}
    assert "cudzy" in left and "sklep_baza" not in left


def test_stack_with_a_name_apps_cannot_have(api, ctx, commands, monkeypatch):
    """„moj_sklep” nie może być identyfikatorem aplikacji: staje jako „moj-sklep”, a przy błędzie wracają stare kontenery."""
    docker = ctx.docker.api
    ids = []
    for service in ("web", "db"):
        ids.append(docker.create_container("nginx:alpine", name=f"moj_sklep-{service}-1", labels={P: "moj_sklep", S: service})["Id"])
        docker.start(ids[-1])
    compose.write_stack(ctx.config.stacks_dir, "moj_sklep", STACK)
    plan = api.request("GET", "/api/stacks/moj_sklep/plan?fresh=true").json()
    assert plan["rebuilt"] and set(yaml.safe_load(plan["compose"])["services"]) == {"web", "db"}
    spec = {"slug": "moj-sklep", "source": {"kind": "compose", "compose": plan["compose"], "expose_service": "web"}, "container_port": 80, "takeover": True}

    original = compose.up
    monkeypatch.setattr(compose, "up", lambda *a, **k: (_ for _ in ()).throw(JobFailed("nie wstał")))
    assert run(api, "POST", "/api/apps/moj-sklep/adopt-stack", {"stack": "moj_sklep", "spec": spec})["job"]["status"] == "error"
    assert {docker.containers_[i]["name"] for i in ids} == {"moj_sklep-web-1", "moj_sklep-db-1"}
    assert all(docker.containers_[i]["state"] == "running" for i in ids)

    monkeypatch.setattr(compose, "up", original)
    assert run(api, "POST", "/api/apps/moj-sklep/adopt-stack", {"stack": "moj_sklep", "spec": spec})["job"]["status"] == "ok"
    assert all(docker.containers_[i]["name"].endswith("-pre-deployra") and docker.containers_[i]["state"] == "exited" for i in ids)
