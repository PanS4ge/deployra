"""Konto z przydziałem: kolega sam stawia serwer gry, ale nie wyjdzie poza limit ani poza swój stack."""

import re
import time

import pytest
import yaml
from fastapi.testclient import TestClient
from test_resources import host, nodes  # noqa: F401 — fixture `nodes`

from deployra_panel.services import deploy, dns, guest, node_ingress, resources

QUOTA = {"servers": 1, "memory_mb": 1024, "cpus": 2, "domains": ["example.com"], "nodes": [], "pick_node": False}


def build(compose, port=7777, busy=(), trusted=False, **quota):
    return guest.build(compose, {**QUOTA, **quota}, port, None, set(busy), trusted)


def service(**more):
    return yaml.safe_dump({"services": {"gra": {"image": "x/gra", **more}}})


@pytest.mark.parametrize("compose", [
    service(privileged=True), service(network_mode="host"), service(pid="host"), service(cap_add=["SYS_ADMIN"]), service(devices=["/dev/sda"]),
    service(volumes=["/:/host"]), service(volumes=["/var/run/docker.sock:/var/run/docker.sock"]), service(volumes=["./x:/x"]), service(volumes=["../../etc:/x"]),
    service(volumes=["${HOME}:/x"]), service(volumes=[{"type": "bind", "source": "/", "target": "/x"}]), service(volumes=["/anon"]),
    service(labels={"deployra.system": "node"}), service(container_name="deployra-node"), service(networks=["deployra"]), service(env_file=["/etc/passwd"]),
    service(build="."), service(extends={"file": "/x"}), service(security_opt=["apparmor:unconfined"]), service(volumes_from=["deployra-node"]),
    service(environment={"A": "${DEPLOYRA_NODE_SECRET}"}), service(ports=["0.0.0.0:80:80"]), service(ports=["1000-2000:1000-2000"]), service(ports=[{"target": 80}]),
    service(volumes=["postgres-data:/x"]) + "volumes: {postgres-data: {external: true}}\n",
    service(volumes=["d:/x"]) + "volumes: {d: {driver_opts: {type: none, o: bind, device: /}}}\n",
    service(volumes=["d:/x"]) + "volumes: {d: {name: inna_dane}}\n",
    service() + "networks: {default: {name: deployra, external: true}}\n", service() + "secrets: {a: {file: /etc/shadow}}\n", service() + "include: [/etc/x.yml]\n",
    "services: []", "services: {a: [", yaml.safe_dump({"services": {str(i): {"image": "x"} for i in range(9)}}),
])  # fmt: skip
def test_nothing_outside_the_allowed_list(compose):
    with pytest.raises(ValueError):
        build(compose)


def test_limits_and_ports_are_set_by_the_panel():
    text, main, port, play = build(service(mem_limit="64g", cpus=64, restart="no", volumes=["dane:/data"], ports=["7777:7777", "7777:7777/udp", "80:80"]))
    gra = yaml.safe_load(text)["services"]["gra"]
    assert (main, port, play) == ("gra", 7777, 7777) and gra["mem_limit"] == "1024m" and gra["cpus"] == 2 and gra["restart"] == "unless-stopped"
    assert gra["security_opt"] == ["no-new-privileges:true"] and "7777:7777/udp" in gra["ports"]
    web = next(p for p in gra["ports"] if p.endswith(":80/tcp"))
    assert 30000 <= int(web.split(":")[0]) <= 39999  # porty systemowe nie dla gości
    text, _, port, play = build(service(ports=["2456:2456/udp"]), port=2456, busy=[2456])  # zajęty przez inny serwer
    assert play != 2456 and yaml.safe_load(text)["services"]["gra"]["ports"] == [f"{play}:2456/udp"] and port != 2456


@pytest.fixture
def friend(admin, nodes, monkeypatch):
    """Administrator zakłada konto z przydziałem przez zwykły formularz; kolega loguje się."""
    panel = admin.app.state.panel
    original = {i: n.get for i, n in nodes.items()}
    for node_id, fake in nodes.items():
        async def get(path, _original=original[node_id], **kwargs):
            return [{"id": "x", "name": "inny", "ports": [{"host": 25565}]}] if path == "/api/containers" else await _original(path, **kwargs)

        fake.get = get
    assert "quota_servers" in admin.get("/settings/users").text and "example.com" in guest.known_domains(panel)
    form = {"email": "kolega@example.com", "password": "haslo-kolegi-1", "scoped": "2", "quota_servers": "1", "quota_memory": "1024", "quota_cpus": "",
            "quota_domain": "example.com", "quota_domains": ""}  # fmt: skip
    assert admin.post("/settings/users/save", data={**form, "quota_domains": "nie domena!"}).status_code == 400
    assert admin.post("/settings/users/save", data=form).status_code == 204
    user = panel.db.fetchone("SELECT * FROM users WHERE email = 'kolega@example.com'")
    assert user["scoped"] == 1 and user["quota"] == {"servers": 1, "memory_mb": 1024, "cpus": None, "domains": ["example.com"], "nodes": [], "pick_node": False}
    client = TestClient(admin.app, follow_redirects=False)
    assert client.post("/login", data={"email": "kolega@example.com", "password": "haslo-kolegi-1"}, headers={"HX-Request": "true"}).status_code == 204
    csrf = re.search(r'name="csrf-token" content="([^"]+)"', client.get("/servers").text).group(1)
    client.headers.update({"X-CSRF-Token": csrf, "HX-Request": "true"})
    return client, user


def finish(panel, app):
    for _ in range(200):
        job = panel.jobs.get(panel.db.get("apps", app["id"])["last_job"])
        if job.done:
            return job
        time.sleep(0.05)
    raise AssertionError("zadanie wisi")


def unlimited(panel, user, **over):
    panel.db.update("users", user["id"], quota={**QUOTA, "servers": None, "memory_mb": None, "cpus": None, **over})
    for node in panel.db.all("nodes"):
        panel.db.update("nodes", node["id"], info={**(node["info"] or {}), "version": "4.0.4"})


def newest(panel):
    app = panel.db.fetchone("SELECT * FROM apps ORDER BY id DESC")
    finish(panel, app)
    return panel.db.get("apps", app["id"]), deploy.load(panel, app)[0]


def test_limits_can_be_a_number_or_none(friend, panel, admin, nodes):
    client, user = friend
    form = {"id": user["id"], "email": user["email"], "scoped": "2", "quota_servers_free": "1", "quota_memory_free": "1", "quota_domain": "example.com"}
    assert admin.post("/settings/users/save", data=form).status_code == 204
    quota = panel.db.get("users", user["id"])["quota"]
    assert quota["servers"] is None and quota["memory_mb"] is None and quota["cpus"] is None
    assert "Bez limitu" in client.get("/servers/new").text
    for i in range(3):
        assert client.post("/servers/new", data={"name": f"baza{i}", "kind": "image", "image": "mysql:8", "container_port": "3306", "env": "MYSQL_ROOT_PASSWORD=x"}).status_code == 204
    app, spec = newest(panel)
    service = yaml.safe_load(spec.source.compose)["services"]
    main = next(iter(service.values()))
    assert len(panel.db.all("apps")) == 3 and "mem_limit" not in main and "cpus" not in main and main["pids_limit"] == 1024
    assert spec.env == {"MYSQL_ROOT_PASSWORD": "x"} and main["environment"]["MYSQL_ROOT_PASSWORD"] == "${MYSQL_ROOT_PASSWORD}"
    assert spec.network is None  # starszy węzeł: stack i tak ma własną sieć
    page = admin.get("/settings/users").text  # formularz pamięta „bez limitu”
    assert "quota_servers_free" in page and "free: true" in page
    assert admin.post("/settings/users/save", data={**form, "quota_servers_free": "", "quota_servers": "3"}).status_code == 204
    assert client.post("/servers/new", data={"name": "x", "kind": "image", "image": "redis", "container_port": "6379"}).status_code == 400


def test_every_source_from_the_admin_wizard(friend, panel, admin, nodes):
    client, user = friend
    git = {"name": "Repo", "kind": "git", "git_url": "https://github.com/a/b.git", "container_port": "3000", "data_path": "/app/data", "label": "repo", "zone": "example.com"}
    assert client.post("/servers/new", data=git).status_code == 400  # węzeł w starej wersji nie odizoluje aplikacji
    unlimited(panel, user, memory_mb=512, servers=None)
    page = client.get("/servers/new").text
    for text in ("docker-compose", "Strona statyczna", "Repozytorium Git", "Flask", "Bun", "Wklej polecenie", "Minecraft"):
        assert text in page, text
    for bad in ({"git_url": "file:///etc"}, {"git_url": "git@github.com:a/b.git"}, {"git_branch": "--upload-pack=x"}, {"data_path": "/a/../../etc"}, {"data_path": "dane"}):
        assert client.post("/servers/new", data={**git, **bad}).status_code == 400, bad
    assert client.post("/servers/new", data=git).status_code == 204
    app, spec = newest(panel)
    net = f"deployra-u{user['id']}"
    assert app["kind"] == "git" and spec.network == net and spec.memory_mb == 512 and spec.domains == ["repo.example.com"] and spec.host_port is None
    assert [(v.source, v.target) for v in spec.volumes] == [(f"{net}-{spec.slug}-data", "/app/data")]
    grant = panel.db.fetchone("SELECT * FROM grants ORDER BY id DESC")
    assert "git_branch" in client.get(f"/servers/{grant['id']}").text
    assert client.post(f"/servers/{grant['id']}/source", data={"git_url": "file:///x"}).status_code == 400
    assert client.post(f"/servers/{grant['id']}/source", data={"git_url": git["git_url"], "git_branch": "dev", "container_port": "4000"}).status_code == 204
    app, spec = newest(panel)
    assert spec.source.git_branch == "dev" and spec.container_port == 4000 and spec.network == net and spec.volumes

    form = {"kind": "git", "name": "Repo", "git_url": git["git_url"], "container_port": "4000", "domains": "repo.example.com"}  # administrator zapisuje swoją edycję
    assert admin.post(f"/apps/{app['id']}/edit", data=form).status_code in (200, 204, 303)
    assert newest(panel)[1].network == net
    assert "kolega@example.com" in admin.get("/apps").text and "kolega@example.com" in admin.get(f"/apps/{app['id']}").text

    zip_file = {"file": ("strona.zip", b"PK", "application/zip")}
    assert client.post("/servers/new", data={"name": "Wizytówka", "kind": "static"}).status_code == 400  # strona bez domeny nie ma adresu
    nodes_uploaded = []
    for fake in nodes.values():
        async def upload(path, _file, **_):
            nodes_uploaded.append(path)
            return {"files": 1}

        fake.upload_file = upload
    assert client.post("/servers/new", data={"name": "Wizytówka", "kind": "static", "label": "wiz", "zone": "example.com"}, files=zip_file).status_code == 204
    app, spec = newest(panel)
    grant = panel.db.fetchone("SELECT * FROM grants ORDER BY id DESC")
    assert app["kind"] == "static" and grant["perms"] == "FD" and nodes_uploaded == [f"/api/apps/{spec.slug}/upload"]
    detail = client.get(f"/servers/{grant['id']}").text
    assert "/power/" not in detail and "/upload" in detail

    assert client.post("/servers/new", data={"name": "Bot", "kind": "runtime", "runtime": "python-script", "label": "bot", "zone": "example.com"}).status_code == 204
    app, spec = newest(panel)
    assert spec.container_port is None and spec.domains == [] and spec.network == net
    assert client.post("/servers/new", data={"name": "X", "kind": "runtime", "runtime": "cobol"}).status_code == 400
    compose = "services:\n  web:\n    image: nginx\n    environment: {A: '${A}'}\n"
    assert client.post("/servers/new", data={"name": "S", "kind": "compose", "compose": compose, "container_port": "80", "env": "A=1"}).status_code == 204
    assert client.post("/servers/new", data={"name": "S", "kind": "compose", "compose": compose + "    privileged: true\n", "container_port": "80"}).status_code == 400


def test_only_open_ports_of_the_node(friend, panel, admin, nodes):
    """Maszyna z kilkoma otwartymi portami: port węzła i wspólne wejście stron odpadają, strona pod domeną nie zużywa portu."""
    client, user = friend
    unlimited(panel, user, nodes=[1])
    assert admin.post("/nodes/1/open-ports", data={"ports": "abc"}).status_code == 400
    assert admin.post("/nodes/1/open-ports", data={"ports": "20101, 30101-30103"}).status_code == 204
    panel.db.update("nodes", 1, api_url="http://127.0.0.1:20101", ingress_port=30101)
    redis = {"name": "Baza", "kind": "image", "image": "redis", "container_port": "6379"}
    assert client.post("/servers/new", data={**redis, "label": "www3", "zone": "example.com"}).status_code == 204
    app, spec = newest(panel)
    assert spec.host_port not in (20101, 30101, 30102, 30103) and spec.network == f"deployra-u{user['id']}"
    assert node_ingress.routes_for(panel, 1) == [{"domains": ["www3.example.com"], "upstream": f"app-{spec.slug}:6379"}]  # strona idzie wspólnym wejściem
    assert client.post("/servers/new", data=redis).status_code == 204
    assert newest(panel)[1].host_port == 30102
    assert client.post("/servers/new", data={"name": "API", "kind": "runtime", "runtime": "python-flask"}).status_code == 204
    app, spec = newest(panel)
    assert spec.host_port == 30103
    assert f":{app['host_port']}" in client.get("/servers").text
    assert client.post("/servers/new", data=redis).status_code == 400 and len(panel.db.all("apps")) == 3  # porty się skończyły
    text, _, port, play = guest.build(service(ports=["7777:7777", "7777:7777/udp"]), QUOTA, 7777, None, {30102}, False, [30102, 30103], True)
    assert port == play == 30103 and yaml.safe_load(text)["services"]["gra"]["ports"] == ["30103:7777/udp"]


def test_friend_sets_up_minecraft(friend, panel, nodes):
    client, user = friend
    resources.LATEST.clear()
    nodes[2].usage = {"host": host(free_mb=3500), "apps": {}, "containers": []}  # tu jest najwięcej miejsca
    page = client.get("/servers/new").text
    assert "Minecraft" in page and "example.com" in page and "node_id" not in page and "guest." not in page
    form = {"name": "Kraina Ądama", "template": "apps-catalog:minecraft", "label": "mc", "zone": "example.com", "node_id": "1"}
    assert client.post("/servers/new", data={**form, "zone": "obca.pl"}).status_code == 400
    assert client.post("/servers/new", data={**form, "label": "deploy"}).status_code == 400  # domena panelu
    response = client.post("/servers/new", data=form)
    assert response.status_code == 204, response.text
    app = panel.db.fetchone("SELECT * FROM apps")
    spec, _ = deploy.load(panel, app)
    assert app["node_id"] == 2 and app["owner_id"] == user["id"] and app["ram_cap_mb"] == 1024  # wybór węzła 1 zignorowany: brak uprawnienia
    assert spec.env["MEMORY"] == "768M" and spec.env["DEPLOYRA_PAIR_CODE"] != "auto" and spec.domains == [] and spec.host_port != 25565
    assert yaml.safe_load(spec.source.compose)["services"]["minecraft"]["mem_limit"] == "1024m"
    assert finish(panel, app).status == "ok"
    app = panel.db.get("apps", app["id"])
    assert app["play_address"] == f"vps:{spec.host_port}"  # węzeł z adresem 127.0.0.1 nie ma publicznego adresu
    grant = panel.db.fetchone("SELECT * FROM grants WHERE user_id = ?", [user["id"]])
    detail = client.get(f"/servers/{grant['id']}").text
    assert app["play_address"] in detail and "/logs/stream" in detail and f"/servers/{grant['id']}/delete" in detail

    assert client.post("/servers/new", data=form).status_code == 400 and len(panel.db.all("apps")) == 1  # limit: jeden serwer
    assert "/servers/new" not in client.get("/servers").text
    assert client.get("/apps", headers={"HX-Request": ""}).headers["location"] == "/servers"
    assert client.post(f"/servers/{grant['id']}/delete").status_code == 204
    for _ in range(200):
        if not panel.db.all("apps"):
            break
        time.sleep(0.05)
    assert panel.db.all("apps") == [] and "/servers/new" in client.get("/servers").text
    assert nodes[2].jobs()[-1].endswith("/remove")


def test_node_choice_needs_permission_and_docker_command(friend, panel, nodes):
    client, user = friend
    panel.db.update("users", user["id"], quota={**QUOTA, "servers": 2, "pick_node": True, "nodes": [1]})
    command = "docker run -d -p 7777:7777 -v swiat:/world -e PASS=tajne ryshe/terraria"
    form = {"name": "Terraria", "template": "docker", "command": command, "game": "1", "node_id": "2"}
    assert client.post("/servers/new", data=form).status_code == 400  # węzeł spoza listy
    for bad in ("docker run --privileged -p 1:1 x", "docker run -v /:/host -p 1:1 x", "docker run -e DEPLOYRA_NODE_SECRET=a -p 1:1 x", "ls"):
        assert client.post("/servers/new", data={**form, "node_id": "1", "command": bad}).status_code == 400, bad
    assert panel.db.all("apps") == []
    assert client.post("/servers/new", data={**form, "node_id": "1"}).status_code == 204
    app = panel.db.fetchone("SELECT * FROM apps")
    spec, _ = deploy.load(panel, app)
    assert app["node_id"] == 1 and app["kind"] == "compose" and spec.env == {"PASS": "tajne"} and spec.host_port == 7777 and spec.container_port == 7777
    finish(panel, app)
    grant = panel.db.fetchone("SELECT * FROM grants WHERE user_id = ?", [user["id"]])
    assert client.post(f"/servers/{grant['id']}/env", data={"env": "PASS=nowe"}).status_code == 204
    for key in ("DEPLOYRA_NODE_SECRET", "COMPOSE_FILE", "DOCKER_HOST"):
        assert client.post(f"/servers/{grant['id']}/env", data={"env": f"PASS=x\n{key}=x"}).status_code == 400
    # strona WWW: domena przez host proxy, drugi raz ta sama jest zajęta
    site = {"name": "Strona", "template": "docker", "command": "docker run -p 8080:80 nginx", "label": "www2", "zone": "example.com"}
    assert client.post("/servers/new", data=site).status_code == 204
    assert panel.db.get("apps", f"strona-u{user['id']}", key="slug")["domains"] == ["www2.example.com"]
    with pytest.raises(ValueError):
        guest.pick_domain(panel, QUOTA, "www2", "example.com")


def test_admin_assigned_server_cannot_be_deleted(friend, panel, admin):
    client, user = friend
    app_id = panel.db.insert("apps", slug="cudza", name="Cudza", node_id=1, kind="image", spec="", domains=[], status="running", created_at="x")
    grant = panel.db.insert("grants", user_id=user["id"], kind="app", app_id=app_id, perms="PLCFDE", created_at="x")
    assert client.post(f"/servers/{grant}/delete").status_code == 403
    assert admin.get("/servers/new").status_code == 403
    panel.db.update("users", user["id"], quota=None)
    assert client.get("/servers/new").status_code == 403 and client.post("/servers/new", data={"name": "x"}).status_code == 403


def test_game_domain_points_to_the_node(panel, admin, nodes, monkeypatch):
    import asyncio

    calls = []

    class Cf:
        async def upsert(self, domain, ip, proxied):
            calls.append((domain, ip, proxied))
            return "z", "r1"

        async def create_record(self, zone, payload):
            calls.append(payload)
            return {"id": "r2"}

        async def delete(self, zone, record):
            calls.append(("del", record))

        async def aclose(self):
            pass

    monkeypatch.setattr(dns, "client", lambda panel: Cf())
    panel.db.update("nodes", 1, api_url="https://8.8.8.8:2750")
    app_id = panel.db.insert("apps", slug="mc", name="mc", node_id=1, kind="compose", spec="", domains=[], status="running", created_at="x")
    job = type("J", (), {"log": lambda self, line: None})()
    asyncio.run(guest.set_play_address(panel, job, app_id, 25570, "mc.example.com", True))
    assert calls[0] == ("mc.example.com", "8.8.8.8", False) and calls[1]["data"]["port"] == 25570
    assert panel.db.get("apps", app_id)["play_address"] == "mc.example.com"
    asyncio.run(dns.remove_records(panel, -app_id))
    assert calls[-2:] == [("del", "r1"), ("del", "r2")] and panel.db.all("dns_records") == []
