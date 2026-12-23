"""Konto z przydziałem: kolega sam stawia serwer gry, ale nie wyjdzie poza limit ani poza swój stack."""

import re
import time

import pytest
import yaml
from fastapi.testclient import TestClient
from test_resources import host, nodes  # noqa: F401 — fixture `nodes`

from deployra_panel.services import certs, deploy, dns, guest, node_ingress, own_domain, resources, site_doctor, suffixes

QUOTA = {"servers": 1, "memory_mb": 1024, "cpus": 2, "domains": ["example.com"], "own_domain": True, "nodes": [], "pick_node": False}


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
    assert user["scoped"] == 1 and user["quota"] == {"servers": 1, "memory_mb": 1024, "cpus": None, "disk_mb": None, "disk_stop": False, "domains": ["example.com"], "own_domain": False,
                                                     "nodes": [], "pick_node": False}  # fmt: skip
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
        panel.db.update("nodes", node["id"], info={**(node["info"] or {}), "version": "4.1.0"})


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
        assert client.post("/servers/new", data={"name": f"baza{i}", "kind": "image", "image": "mysql:8", "container_port": "3306", "env": "MYSQL_ROOT_PASSWORD=x", "label": f"b{i}", "zone": "example.com"}).status_code == 204
    app, spec = newest(panel)
    service = yaml.safe_load(spec.source.compose)["services"]
    main = next(iter(service.values()))
    assert len(panel.db.all("apps")) == 3 and "mem_limit" not in main and "cpus" not in main and main["pids_limit"] == 1024
    assert spec.env == {"MYSQL_ROOT_PASSWORD": "x"} and main["environment"]["MYSQL_ROOT_PASSWORD"] == "${MYSQL_ROOT_PASSWORD}"
    assert spec.network is None  # starszy węzeł: stack i tak ma własną sieć
    page = admin.get("/settings/users").text  # formularz pamięta „bez limitu”
    assert "quota_servers_free" in page and "free: true" in page
    assert admin.post("/settings/users/save", data={**form, "quota_servers_free": "", "quota_servers": "3"}).status_code == 204
    assert client.post("/servers/new", data={"name": "x", "kind": "image", "image": "redis", "container_port": "6379", "label": "b9", "zone": "example.com"}).status_code == 400


def test_every_source_from_the_admin_wizard(friend, panel, admin, nodes):
    client, user = friend
    git = {"name": "Repo", "kind": "git", "git_url": "https://github.com/a/b.git", "container_port": "3000", "data_path": "/app/data", "label": "repo", "zone": "example.com"}
    assert client.post("/servers/new", data=git).status_code == 400  # węzeł w starej wersji nie odizoluje aplikacji
    unlimited(panel, user, memory_mb=512, servers=None)
    page = client.get("/servers/new").text
    for text in ("Moja własna domena", "docker-compose", "Strona statyczna", "Repozytorium Git", "Flask", "Bun", "Wklej polecenie", "Minecraft"):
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
    assert client.post("/servers/new", data={"name": "S", "kind": "compose", "compose": compose, "container_port": "80", "env": "A=1", "label": "stos", "zone": "example.com"}).status_code == 204
    assert client.post("/servers/new", data={"name": "S", "kind": "compose", "compose": compose + "    privileged: true\n", "container_port": "80"}).status_code == 400


def test_only_open_ports_of_the_node(friend, panel, admin, nodes):
    """Maszyna z kilkoma otwartymi portami: port węzła i wspólne wejście stron odpadają, strona pod domeną nie zużywa portu."""
    client, user = friend
    unlimited(panel, user, nodes=[1])
    assert admin.post("/nodes/1/open-ports", data={"ports": "abc"}).status_code == 400
    assert admin.post("/nodes/1/open-ports", data={"ports": "20101, 30101-30103"}).status_code == 204
    panel.db.update("nodes", 1, api_url="http://127.0.0.1:20101", ingress_port=30101, ingress_secret=panel.sealer.seal("s"))
    redis = {"name": "Baza", "kind": "image", "image": "redis", "container_port": "6379"}
    assert client.post("/servers/new", data={**redis, "label": "www3", "zone": "example.com"}).status_code == 204
    app, spec = newest(panel)
    assert spec.host_port not in (20101, 30101, 30102, 30103) and spec.network == f"deployra-u{user['id']}"
    assert node_ingress.routes_for(panel, 1) == [{"domains": ["www3.example.com"], "upstream": f"app-{spec.slug}:6379"}]  # strona idzie wspólnym wejściem
    assert client.post("/servers/new", data=redis).status_code == 400  # strona musi mieć domenę, żeby nie zjadała portów
    assert client.post("/servers/new", data={**redis, "addr": "internal"}).status_code == 204
    app, spec = newest(panel)
    assert spec.internal and spec.host_port is None and "ports" not in next(iter(yaml.safe_load(spec.source.compose)["services"].values()))
    game = {"name": "Gra", "template": "docker", "command": "docker run -p 7777:7777 ryshe/terraria", "game": "1", "addr": "port"}
    for port in (30102, 30103):  # otwarte porty zostają dla gier
        assert client.post("/servers/new", data=game).status_code == 204
        assert newest(panel)[1].host_port == port
    assert client.post("/servers/new", data=game).status_code == 400 and len(panel.db.all("apps")) == 4
    text, _, port, play = guest.build(service(ports=["7777:7777", "7777:7777/udp"]), QUOTA, 7777, None, {30102}, False, [30102, 30103], True)
    assert port == play == 30103 and yaml.safe_load(text)["services"]["gra"]["ports"] == ["30103:7777/udp"]


def test_friend_sets_up_minecraft(friend, panel, nodes):
    client, user = friend
    resources.LATEST.clear()
    nodes[2].usage = {"host": host(free_mb=3500), "apps": {}, "containers": []}  # tu jest najwięcej miejsca
    page = client.get("/servers/new").text
    assert "Minecraft" in page and "example.com" in page and "node_id" not in page and "guest." not in page
    form = {"name": "Kraina Ądama", "template": "apps-catalog:minecraft", "label": "mc", "zone": "example.com", "node_id": "1", "field_EULA": "1"}
    assert client.post("/servers/new", data={**form, "field_EULA": ""}).status_code == 400 and not panel.db.all("apps")  # bez zgody na licencję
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


def test_own_domain_names(panel, admin, nodes):
    assert [own_domain.zone(d) for d in ("sklep.firma.com.pl", "firma.pl", "a.b.firma.pl", "ja.duckdns.org")] == ["firma.com.pl", "firma.pl", "firma.pl", "ja.duckdns.org"]
    assert own_domain.record("firma.pl", "1.2.3.4")["name"] == "@" and own_domain.record("a.b.firma.pl", "1.2.3.4") == {
        "type": "A", "name": "a.b", "full": "a.b.firma.pl", "value": "1.2.3.4"}  # fmt: skip
    assert own_domain.check_name(panel, " https://Sklep.Firma.pl/oferta ") == "sklep.firma.pl"
    panel.db.set_setting("base_domain", "moje.example.com")
    for bad in ("", "firma", "10.0.0.1", "gra.local", "*.firma.pl", "cokolwiek.example.com", "example.com"):  # strefa administratora tylko z przydziału
        with pytest.raises(ValueError):
            own_domain.check_name(panel, bad)


def test_known_domains_are_really_ours(panel, admin, nodes):
    """Na liście domen do rozdania nie ma końcówek (glogow.pl), domen użytkowników ani stron z archiwum."""
    assert [suffixes.zone(d) for d in ("noreto.glogow.pl", "a.noreto.glogow.pl", "x.krakow.pl", "x.co.uk", "glogow.pl")] == [
        "noreto.glogow.pl", "noreto.glogow.pl", "x.krakow.pl", "x.co.uk", "glogow.pl"]  # fmt: skip
    assert [suffixes.parent(d) for d in ("noreto.glogow.pl", "a.b.firma.pl", "firma.pl", "firma.com.pl")] == ["noreto.glogow.pl", "b.firma.pl", "firma.pl", "firma.com.pl"]
    assert own_domain.record("noreto.glogow.pl", "1.2.3.4")["name"] == "@"

    def site(*domains, **extra):
        return panel.db.insert("sites", kind="proxy", domains=list(domains), created_at="x", **extra)

    before = set(guest.known_domains(panel))
    site("noreto.glogow.pl")
    site("sklep.firma.com.pl", "inna.com.pl", "vm.moja.pl")
    site("stara.example.net", archived=1)
    panel.db.insert("apps", slug="cudza", name="cudza", node_id=1, kind="runtime", spec="", domains=["www.kolega.pl"], status="running", created_at="x",
                    own_domain="www.kolega.pl", site_id=site("www.kolega.pl"))  # fmt: skip
    assert set(guest.known_domains(panel)) - before == {"noreto.glogow.pl", "firma.com.pl", "inna.com.pl", "moja.pl"}
    page = admin.get("/settings/users").text
    assert 'value="noreto.glogow.pl"' in page and 'value="glogow.pl"' not in page
    assert own_domain.check_name(panel, "sasiad.glogow.pl") == "sasiad.glogow.pl"  # cudza domena w tej samej końcówce
    with pytest.raises(ValueError):
        own_domain.check_name(panel, "x.noreto.glogow.pl")


def test_hide_domain_that_is_not_ours(friend, panel, admin, nodes):
    """Przycisk przy domenie: znika z listy do rozdania, można ją przywrócić, a przydzielonej nikomu nie zabiera."""
    _, user = friend
    panel.db.insert("sites", kind="proxy", domains=["vm.cudza.pl"], created_at="x")
    assert "hidden: []" in admin.get("/settings/users").text
    assert admin.post("/settings/users/domains", data={"domain": "cudza.pl", "hide": "1"}).status_code == 200
    assert panel.db.setting("hidden_domains") == ["cudza.pl"]
    page = admin.get("/settings/users").text
    assert "hidden: [&#34;cudza.pl&#34;]" in page and 'value="cudza.pl"' in page  # wiersz zostaje w kodzie strony, żeby dało się go przywrócić
    assert panel.db.get("users", user["id"])["quota"]["domains"] == user["quota"]["domains"]
    for bad in ("", "nieznana.pl", "glogow.pl"):
        assert admin.post("/settings/users/domains", data={"domain": bad, "hide": "1"}).status_code == 400
    assert admin.post("/settings/users/domains", data={"domain": "cudza.pl", "hide": ""}).status_code == 200
    assert panel.db.setting("hidden_domains") == []


def test_friend_cannot_hide_domains(friend, panel):
    client, _ = friend
    assert client.post("/settings/users/domains", data={"domain": "example.com", "hide": "1"}).status_code == 403
    assert not panel.db.setting("hidden_domains")


def test_setup_suggests_whole_domain(client):
    for host, base in (("panel.noreto.glogow.pl", "noreto.glogow.pl"), ("panel.firma.pl", "firma.pl"), ("10.0.0.1", "example.com"), ("localhost", "example.com")):
        assert f'name="base_domain" value="{base}"' in client.get("/setup", headers={"host": host}).text


def test_friend_brings_own_domain(friend, panel, admin, nodes, monkeypatch):
    """Strona pod domeną kolegi: instrukcja DNS, działa bez HTTPS, a gdy rekord zacznie działać, dostaje certyfikat."""
    client, user = friend
    where, issued = {}, []

    async def resolve(name):
        return {name} if re.fullmatch(r"[0-9.]+", name or "") else where.get(name, set())

    async def issue(panel, job, cert_id):
        issued.append(panel.db.get("certificates", cert_id)["domains"])
        panel.db.update("certificates", cert_id, status="valid")

    monkeypatch.setattr(site_doctor, "resolve", resolve)
    monkeypatch.setattr(own_domain, "resolve", resolve)
    monkeypatch.setattr(certs, "issue", issue)

    class Gateway:
        async def put(self, path, **_):
            return {"ok": True, "status": "applied"}

        async def post(self, path, **_):
            return {"status": 200, "ms": 5}

        async def get(self, path, **_):
            return {}

    monkeypatch.setattr(panel, "gateway_client", lambda: Gateway())
    panel.db.set_setting("public_ip", "203.0.113.9")
    form = {"name": "Sklep", "kind": "runtime", "runtime": "python-flask", "addr": "own", "own_domain": "sklep.kolega.pl"}
    unlimited(panel, user, own_domain=False)
    assert client.post("/servers/new", data=form).status_code == 400
    assert "Moja własna domena" not in client.get("/servers/new").text
    unlimited(panel, user, domains=[])  # bez żadnej domeny administratora
    assert "203.0.113.9" in client.get("/servers/new").text
    assert client.post("/servers/new", data={**form, "own_domain": "x.example.com"}).status_code == 400
    assert client.post("/servers/new", data=form).status_code == 204
    app, spec = newest(panel)
    site = panel.db.get("sites", app["site_id"])
    assert app["status"] == "running" and app["own_domain"] == "sklep.kolega.pl" and spec.domains == ["sklep.kolega.pl"] and not site["cert_id"] and not issued
    grant = panel.db.fetchone("SELECT * FROM grants ORDER BY id DESC")
    page = client.get(f"/servers/{grant['id']}").text
    assert "203.0.113.9" in page and 'data-copy="sklep"' in page and "kolega.pl" in page

    where["sklep.kolega.pl"] = {"198.51.100.1"}
    assert "198.51.100.1" in client.get(f"/servers/{grant['id']}/own-domain?now=1").text and not issued
    where["sklep.kolega.pl"] = {"203.0.113.9", "198.51.100.1"}  # dobry rekord, ale stary też został
    panel.db.update("apps", app["id"], dns_check=None)
    assert "198.51.100.1" in client.get(f"/servers/{grant['id']}/own-domain").text
    app, _ = newest(panel)
    site = panel.db.get("sites", app["site_id"])
    assert issued == [["sklep.kolega.pl"]] and site["cert_id"] and site["ssl_forced"]
    assert admin.get(f"/apps/{app['id']}/own-domain").status_code == 200

    with pytest.raises(ValueError):  # zajęta
        own_domain.check_name(panel, "sklep.kolega.pl")
    assert client.post(f"/servers/{grant['id']}/domain", data={"addr": "own", "own_domain": "nowy.kolega.pl"}).status_code == 204
    app, spec = newest(panel)
    site = panel.db.get("sites", app["site_id"])
    assert spec.domains == ["nowy.kolega.pl"] == site["domains"] and app["own_domain"] == "nowy.kolega.pl" and not site["cert_id"] and len(issued) == 1
    admin_form = {"kind": "runtime", "name": "Sklep", "runtime": "python-flask", "container_port": str(spec.container_port), "domains": "inna.example.com"}
    assert admin.post(f"/apps/{app['id']}/edit", data=admin_form).status_code in (200, 204, 303)
    assert newest(panel)[0]["own_domain"] is None


def test_game_on_own_domain(friend, panel, nodes):
    client, user = friend
    unlimited(panel, user)
    form = {"name": "MC", "template": "apps-catalog:minecraft", "addr": "own", "own_domain": "gra.kolega.pl", "field_EULA": "1"}
    assert client.post("/servers/new", data=form).status_code == 400  # żaden węzeł nie ma publicznego adresu
    for node_id in nodes:
        panel.db.update("nodes", node_id, api_url="https://8.8.8.8:2750")
    assert client.post("/servers/new", data=form).status_code == 204
    app, spec = newest(panel)
    assert app["play_address"] == f"gra.kolega.pl:{spec.host_port}" and spec.domains == []
    page = client.get(f"/servers/{panel.db.fetchone('SELECT id FROM grants')['id']}").text
    assert "8.8.8.8" in page and "_minecraft._tcp.gra" in page
