"""Klon aplikacji: osobne porty, wolumeny i nazwy, nic wspólnego z oryginałem, a po błędzie oryginał działa dalej."""

import re

import pytest
import yaml

from deployra_panel.services import access, clone, clone_compose, deploy, env_groups, guest, resources
from deployra_panel.services.clone_compose import Ports, rewrite
from test_resources import host, job_of, make_app, nodes, wait_job  # noqa: F401 — `nodes` to fixture

GB = 1024**3


@pytest.fixture
def world(admin, nodes, monkeypatch):  # noqa: F811
    """Dwa węzły 5.2.0; `lists` to odpowiedzi węzłów na pytania o kontenery, stacki i wolumeny."""
    panel = admin.app.state.panel
    panel.db.execute("UPDATE nodes SET info = '{\"version\": \"5.2.0\"}'")
    lists = {1: {}, 2: {}}
    for node_id, fake in nodes.items():
        fake.usage["host"] = {**host(), "disk_total": 100 * GB, "disk_used": 20 * GB}
        plain = fake.get

        async def get(path, node_id=node_id, plain=plain, **kwargs):
            key = path.partition("?")[0]
            if key == "/api/disk/apps":
                return {"apps": lists[node_id].get(key, {"web": 5 * GB})}
            return lists[node_id].get(key, []) if key in ("/api/containers", "/api/stacks", "/api/volumes") else await plain(path, **kwargs)

        monkeypatch.setattr(fake, "get", get)
    return admin, panel, nodes, lists


def press(world, app, **form):
    """Klik „Utwórz klon” → (zadanie, wiersz klona albo None)."""
    admin, panel, *_ = world
    response = admin.post(f"/apps/{app['id']}/clone", data={"name": "Web kopia", "node_id": "1", "data": "1", "stop": "1", "start": "1", **form})
    assert response.status_code == 204, response.headers.get("HX-Trigger")
    job = wait_job(panel, job_of(response))
    return job, panel.db.get("apps", int(re.search(r"/apps/(\d+)", response.headers["HX-Redirect"]).group(1)))


def refused(world, app, **form):
    admin, panel, *_ = world
    before = len(panel.db.all("apps"))
    response = admin.post(f"/apps/{app['id']}/clone", data={"name": "Web kopia", "node_id": "1", "data": "1", "stop": "1", "start": "1", **form})
    assert response.status_code == 400 and len(panel.db.all("apps")) == before
    return response.headers["HX-Trigger"].encode().decode("unicode_escape")


def sent(node, path):
    return [c[2] for c in node.calls if c[0] == "JOB" and c[1] == path]


def respec(panel, app, options=None, **changes):
    spec, old = deploy.load(panel, app)
    data = {**spec.model_dump(mode="json"), **changes}
    fresh = type(spec).model_validate(data)
    panel.db.update("apps", app["id"], spec=deploy.store(panel, fresh, {**old, **(options or {})}), kind=fresh.source.kind, domains=fresh.domains)
    return panel.db.get("apps", app["id"])


# --- cały przebieg -----------------------------------------------------------------------------------


def test_clone_on_the_same_node_shares_nothing_with_the_original(world):
    admin, panel, nodes, _ = world  # noqa: F811
    app = make_app(admin, nodes, volumes="web-data:/data\nlogi:/logs", env="URL=https://web.example.com\nMAIL=ja@web.example.com\nDB=postgres://u:p@app-web:5432\nSECRET=tajne-xyz")
    group = env_groups.save(panel, None, "wspolne", {"A": "1"}, {})
    env_groups.set_attached(panel, app["id"], [group])
    panel.db.update("sites", app["site_id"], access_list_id=7, guard={"countries": ["PL"]})
    job, copy = press(world, app, domain="kopia.example.com")
    assert job.status == "ok", job.lines
    spec, options = deploy.load(panel, copy)
    assert copy["slug"] == "web-kopia" and copy["status"] == "running" and copy["domains"] == ["kopia.example.com"]
    assert [v.source for v in spec.volumes] == ["web-kopia-data", "web-kopia-logi"]
    assert spec.env["URL"] == "https://kopia.example.com" and spec.env["MAIL"] == "ja@web.example.com" and spec.env["DB"].endswith("@app-web-kopia:5432")
    assert copy["webhook_secret"] != app["webhook_secret"] and env_groups.attached_ids(panel, copy["id"]) == [group]
    site = panel.db.get("sites", copy["site_id"])
    assert site["access_list_id"] == 7 and site["guard"] == {"countries": ["PL"]}  # klon nie jest bardziej dostępny niż oryginał
    export = sent(nodes[1], "/api/apps/web/export")[-1]
    assert export["stop"] and export["resume"] and export["data"]
    assert sent(nodes[1], "/api/apps/web-kopia/import") == [
        {"transfer": "a" * 16, "source": "web", "volumes": {"web-data": "web-kopia-data", "logi": "web-kopia-logi"}}]  # fmt: skip
    assert not [c for c in nodes[1].calls if c[0] in ("UPLOAD", "STREAM")]  # ten sam węzeł: paczka nie jedzie przez panel
    assert "tajne-xyz" not in "\n".join(job.lines)
    old = panel.db.get("apps", app["id"])
    assert old["status"] == "running" and old["spec"] == app["spec"] and old["last_job"] == app["last_job"] and old["domains"] == ["web.example.com"]


def test_original_is_quiet_while_its_data_is_packed(world, monkeypatch):
    admin, panel, nodes, _ = world  # noqa: F811
    app = make_app(admin, nodes, volumes="web-data:/data")
    seen = []
    follow = clone.relay.start_and_follow

    async def watch(client, path, body, job, prefix=""):
        seen.append((path.rsplit("/", 1)[-1], panel.db.get("apps", app["id"])["status"]))
        return await follow(client, path, body, job, prefix)

    monkeypatch.setattr(clone.relay, "start_and_follow", watch)
    assert press(world, app)[0].status == "ok"
    assert seen == [("export", "deploying"), ("import", "running"), ("deploy", "running")]
    seen.clear()
    assert press(world, app, name="Druga", stop="")[0].status == "ok"
    assert seen[0] == ("export", "running") and sent(nodes[1], "/api/apps/web/export")[-1]["stop"] is False


def test_clone_to_another_node_goes_through_the_panel(world):
    admin, panel, nodes, _ = world  # noqa: F811
    app = make_app(admin, nodes, volumes="web-data:/data", host_port="25000")
    job, copy = press(world, app, node_id="2")
    assert job.status == "ok", job.lines
    assert copy["node_id"] == 2 and deploy.load(panel, copy)[0].host_port == 25000  # tam jest wolny
    assert nodes[2].jobs() == ["/api/apps/web-kopia/import", "/api/apps/deploy"]
    assert ("DELETE", "/api/transfers/" + "a" * 16) in nodes[1].calls and copy["domains"] == []


def test_without_data_nothing_is_packed_and_clone_can_wait(world):
    admin, panel, nodes, _ = world  # noqa: F811
    app = make_app(admin, nodes, volumes="web-data:/data", host_port="25000", env="URL=https://web.example.com")
    before = len(nodes[1].jobs())
    job, copy = press(world, app, data="", start="")
    assert job.status == "ok" and copy["status"] == "new" and len(nodes[1].jobs()) == before
    spec, _ = deploy.load(panel, copy)
    assert spec.volumes[0].source == "web-kopia-data" and spec.host_port != 25000
    assert any("URL" in line for line in job.lines)  # wskazuje domenę oryginału


def test_failed_copy_leaves_no_half_clone_and_original_as_it_was(world):
    admin, panel, nodes, _ = world  # noqa: F811
    app = make_app(admin, nodes, volumes="web-data:/data")
    nodes[1].fail_on = "/import"
    job, copy = press(world, app)
    assert job.status == "error" and copy is None and "boom" in job.error
    old = panel.db.get("apps", app["id"])
    assert old["status"] == "running" and old["last_job"] == job.id  # powód widać na stronie oryginału
    assert panel.db.fetchall("SELECT * FROM apps WHERE slug = 'web-kopia'") == []


def test_no_space_means_the_original_is_not_even_stopped(world):
    admin, panel, nodes, _ = world  # noqa: F811
    app = make_app(admin, nodes, volumes="web-data:/data")
    nodes[1].usage["host"]["disk_used"] = 90 * GB
    resources.LATEST.clear()
    job, copy = press(world, app)
    assert job.status == "error" and copy is None and "dom" in job.error
    assert not sent(nodes[1], "/api/apps/web/export")


def test_name_avoids_leftovers_on_the_node(world):
    admin, panel, nodes, lists = world  # noqa: F811
    app = make_app(admin, nodes, volumes="web-data:/data")
    lists[1]["/api/containers"] = [{"name": "web_kopia"}]  # cudzy kontener o tej nazwie
    lists[1]["/api/volumes"] = [{"name": "web-kopia-2-data"}]  # dane po usuniętej aplikacji
    assert press(world, app)[1]["slug"] == "web-kopia-3"


def test_refusals_before_anything_is_created(world):
    admin, panel, nodes, _ = world  # noqa: F811
    app = make_app(admin, nodes, volumes="web-data:/data")
    assert "web.example.com" in refused(world, app, domain="web.example.com")  # domena oryginału zostaje u niego
    assert refused(world, app, name=" ")
    panel.db.execute("UPDATE nodes SET info = '{\"version\": \"5.1.0\"}' WHERE id = 2")
    assert "5.2.0" in refused(world, app, node_id="2")  # stary węzeł zatrzymałby oryginał i go nie włączył
    assert press(world, app, node_id="2", data="")[0].status == "ok"  # bez danych stary węzeł wystarczy
    app = respec(panel, app, volumes=[{"source": "/srv/zdjecia", "target": "/data"}])
    assert "/srv/zdjecia" in refused(world, app)
    app = respec(panel, app, volumes=[{"source": "/srv/zdjecia", "target": "/data", "read_only": True}])
    assert press(world, app, name="Galeria")[0].status == "ok"


def test_files_app_always_carries_files_and_skips_data_on_request(world):
    admin, panel, nodes, _ = world  # noqa: F811
    app = respec(panel, make_app(admin, nodes), source={"kind": "runtime", "runtime": "python-script"}, domains=[], container_port=None)
    assert press(world, app, data="")[0].status == "ok"
    export = sent(nodes[1], "/api/apps/web/export")[-1]
    assert export["data"] is False and export["stop"] is False  # same pliki, więc nie ma po co zatrzymywać


def test_git_app_keeps_token_but_not_auto_deploy(world):
    admin, panel, nodes, _ = world  # noqa: F811
    source = {"kind": "git", "git_url": "https://github.com/a/b.git", "git_token": "ghp_tajny"}
    app = respec(panel, make_app(admin, nodes), source=source)
    panel.db.update("apps", app["id"], git={"account": None, "auto": True, "previews": True, "hook": 5})
    job, copy = press(world, app)
    assert job.status == "ok" and deploy.load(panel, copy)[0].source.git_token == "ghp_tajny" and "ghp_tajny" not in "\n".join(job.lines)
    assert copy["git"].get("auto") is False and copy["git"]["previews"] is False and not copy["git"].get("hook")


def test_wireguard_file_is_never_used_twice(world):
    admin, panel, nodes, _ = world  # noqa: F811
    app = respec(panel, make_app(admin, nodes), options={"vpn": {"on": True, "mode": "file", "conf": {"private_key": "x"}}})
    assert "WireGuard" in refused(world, app)
    job, copy = press(world, app, start="")
    vpn = deploy.load(panel, copy)[1]["vpn"]
    assert job.status == "ok" and vpn == {"on": True, "mode": "server", "client_id": None}  # do wgrania pliku nie wyjdzie zwykłym łączem
    before = len(nodes[1].jobs())
    failed = wait_job(panel, job_of(admin.post(f"/apps/{copy['id']}/deploy")))
    assert failed.status == "error" and len(nodes[1].jobs()) == before


def test_minecraft_clone_gets_its_own_pairing(world):
    admin, panel, nodes, _ = world  # noqa: F811
    app = respec(panel, make_app(admin, nodes), env={"DEPLOYRA_PAIR_CODE": "STARY", "DEPLOYRA_PANEL_URL": "https://x"})
    job, copy = press(world, app)
    env = deploy.load(panel, copy)[0].env
    assert job.status == "ok" and env["DEPLOYRA_PAIR_CODE"] not in ("STARY", "auto", "")
    assert panel.db.fetchone("SELECT name FROM minecraft_servers WHERE app_id = ?", [copy["id"]])["name"] == "Web kopia"


# --- konto z przydziałem --------------------------------------------------------------------------------


def test_clone_of_an_owned_app_stays_within_the_owners_limits(world):
    admin, panel, nodes, _ = world  # noqa: F811
    app = make_app(admin, nodes, volumes="deployra-u9-web-data:/data")
    quota = {"servers": 2, "memory_mb": 512, "disk_mb": 1024, "cpus": None, "domains": [], "nodes": [1], "pick_node": False}
    form = {"email": "gosc@example.com", "password": "haslo-goscia-1", "scoped": "2", "quota_servers": "2", "quota_memory": "512", "quota_domains": "example.com"}
    assert admin.post("/settings/users/save", data=form).status_code == 204
    uid = panel.db.fetchone("SELECT id FROM users WHERE email = 'gosc@example.com'")["id"]
    panel.db.update("users", uid, quota=quota)
    app = respec(panel, app, network=f"deployra-u{uid}")
    panel.db.update("apps", app["id"], owner_id=uid, ram_cap_mb=512)
    access.add(panel, uid, "app", "l", app_id=app["id"])
    perms = panel.db.fetchone("SELECT perms FROM grants WHERE app_id = ?", [app["id"]])["perms"]
    app = panel.db.get("apps", app["id"])
    assert "vps" in refused(world, app, node_id="2")  # nie jego węzeł
    job, copy = press(world, app)
    assert job.status == "ok", job.lines
    assert copy["slug"] == f"web-kopia-u{uid}" and copy["owner_id"] == uid and copy["ram_cap_mb"] == 512
    assert deploy.load(panel, copy)[0].network == f"deployra-u{uid}"
    assert panel.db.fetchone("SELECT perms FROM grants WHERE user_id = ? AND app_id = ?", [uid, copy["id"]])["perms"] == perms
    assert "2" in refused(world, app, name="Trzecia")  # limit aplikacji
    panel.db.update("users", uid, quota={**quota, "servers": 9})
    panel.db.update("apps", app["id"], disk_bytes=2 * GB, disk_at=1.0)
    assert refused(world, app, name="Trzecia")  # limit dysku


# --- plik compose ------------------------------------------------------------------------------------------

STACK = """name: stary
services:
  web:
    image: nginx
    container_name: moj-web
    restart: no
    mac_address: 02:42:ac:11:00:02
    ports: ["8080:80", "127.0.0.1:9000:9000", "27015:27015/udp", "27015:27015/tcp", "3000-3001:3000-3001"]
    volumes: [dane:/d, stare:/s, /etc/localtime:/etc/localtime:ro]
    networks:
      proxy: {ipv4_address: 172.20.0.5}
  db:
    image: postgres
    ports:
      - {target: 5432, published: "${DB_PORT:-5432}", protocol: tcp}
networks:
  proxy: {external: true}
volumes:
  dane:
  stare: {external: true, name: "${PREFIX}_stare"}
"""


def test_compose_gets_its_own_names_ports_volumes_and_networks():
    ports = Ports({8080, 27015, 3000, 5432})
    out = rewrite(STACK, {"PREFIX": "abc"}, "klon", ports, True)
    data = yaml.safe_load(out.text)
    web, db = data["services"]["web"], data["services"]["db"]
    assert not out.problems and "name" not in data
    assert "container_name" not in web and "mac_address" not in web and web["restart"] == "no"  # „no” zostaje tekstem
    assert web["networks"] == {"proxy": {"aliases": ["moj-web"]}}  # inne usługi stacka dalej znajdą go pod starą nazwą
    assert data["networks"]["proxy"] is None and data["volumes"] == {"dane": None, "stare": None}
    assert out.volumes == {"abc_stare": "klon_stare"}
    moved = dict(ports.moved)
    assert set(moved) == {8080, 27015, 3000, 5432} and all(30000 <= p <= 39999 for p in moved.values())
    game = moved[27015]
    assert web["ports"] == [f"{moved[8080]}:80", "127.0.0.1:9000:9000", f"{game}:27015/udp", f"{game}:27015/tcp", f"{moved[3000]}:3000", "3001:3001"]
    assert db["ports"][0]["published"] == str(moved[5432]) and db["ports"][0]["target"] == 5432


def test_compose_without_conflicts_stays_untouched():
    text = "services:\n  web:\n    image: nginx  # komentarz\n    ports: ['8081:80']\n    env_file: .env\n    volumes: ['dane:/d']\nvolumes: {dane: }\n"
    out = rewrite(text, {}, "klon", Ports({8080}), True)
    assert out.text == text and not out.problems and not out.files  # .env zapisuje sama Deployra


@pytest.mark.parametrize("service, extra", [
    ("volumes: ['/srv/dane:/d']", ""), ("volumes: ['~/dane:/d']", ""), ("volumes: ['../dane:/d']", ""), ("volumes: ['${NIEZNANA}:/d']", ""),
    ("volumes: [{type: bind, source: /srv/dane, target: /d}]", ""), ("network_mode: 'container:inny'", ""), ("volumes_from: ['container:inny']", ""),
    ("volumes: ['nfs:/d']", "volumes: {nfs: {driver_opts: {type: nfs, device: ':/x'}}}"), ("extends: {file: inny.yml, service: a}", ""),
    ("network_mode: host", ""), ("networks: [lan]", "networks: {lan: {driver: macvlan}}"), ("image: a", "include: [inny.yml]"),
])  # fmt: skip
def test_compose_that_would_touch_the_original_is_refused(service, extra):
    out = rewrite(f"services:\n  web:\n    {service}\n{extra}\n", {}, "klon", Ports(set()), True)
    assert out.problems


def test_compose_files_next_to_the_stack_are_noticed():
    text = "services:\n  web:\n    build: .\n    env_file: [app.env]\n    volumes: ['./data:/d', '/srv/ro:/r:ro']\n    configs: [c]\nconfigs: {c: {file: ./c.conf}}\n"
    out = rewrite(text, {}, "klon", Ports(set()), True)
    assert set(out.files) == {".", "./app.env", "./data", "./c.conf"} and not out.problems and any("/srv/ro" in n for n in out.notes)


def test_open_ports_go_only_to_what_was_public():
    ports = Ports({20001, 8080}, [20001, 20002, 20003], same_node=True)
    assert ports.pick(20001) == 20002  # gra: następny otwarty port
    assert ports.pick(8080) not in (20002, 20003)  # port niewidoczny z internetu nie zabiera otwartego
    assert Ports(set(), [20005]).pick(8080) == 20005  # na innym węźle trzeba trafić w otwarty


def test_compose_clone_end_to_end_and_files_required(world):
    admin, panel, nodes, lists = world  # noqa: F811
    text = "services:\n  web:\n    image: nginx\n    container_name: moj\n    ports: ['8080:80', '9000:9000/udp']\n    volumes: ['./conf:/c', 'dane:/d']\nvolumes:\n  dane:\n"
    app = respec(panel, make_app(admin, nodes), source={"kind": "compose", "compose": text, "expose_service": "web"}, host_port=9000)
    lists[1]["/api/containers"] = [{"name": "moj", "stack": "web", "ports": [{"host": 8080}, {"host": 9000}]}]
    assert "./conf" in refused(world, app, data="")
    job, copy = press(world, app)
    assert job.status == "ok", job.lines
    spec, _ = deploy.load(panel, copy)
    ports = yaml.safe_load(spec.source.compose)["services"]["web"]["ports"]
    assert spec.host_port not in (8080, 9000) and ports[1] == f"{spec.host_port}:9000/udp"  # TCP i UDP tej samej gry pod jednym numerem
    assert "container_name" not in spec.source.compose and sent(nodes[1], "/api/apps/web-kopia/import")[-1]["volumes"] == {}


def test_game_clone_gets_its_own_play_address(world):
    admin, panel, nodes, _ = world  # noqa: F811
    text = "services:\n  gra:\n    image: gra\n    ports: ['2456:2456/udp', '2457:2457/udp']\n"
    app = respec(panel, make_app(admin, nodes), source={"kind": "compose", "compose": text}, container_port=2456, host_port=2456, domains=[])
    panel.db.update("apps", app["id"], play_address="1.2.3.4:2456")
    job, copy = press(world, panel.db.get("apps", app["id"]))
    port = deploy.load(panel, copy)[0].host_port
    assert job.status == "ok" and port != 2456 and copy["play_address"].endswith(f":{port}")


# --- okno i drobiazgi -----------------------------------------------------------------------------------------


def test_window_shows_size_warnings_and_blockers(world):
    admin, panel, nodes, lists = world  # noqa: F811
    other = panel.db.insert("apps", slug="baza", name="Baza główna", node_id=1, kind="image", spec="x", status="running")
    app = make_app(admin, nodes, volumes="web-data:/data", env="DB=postgres://u:p@app-baza:5432")
    lists[1]["/api/containers"] = [{"name": "app-web", "state": "running", "mounts": [{"type": "volume", "name": "x" * 64, "destination": "/cache"}]}]
    html = admin.get(f"/apps/{app['id']}/clone").text
    assert other and "Baza główna" in html and "/cache" in html and "5.0 GB" in html and 'name="stop"' in html and "clone." not in html.replace("clone.example", "")
    assert f'hx-get="/apps/{app["id"]}/clone"' in admin.get(f"/apps/{app['id']}").text
    app = respec(panel, app, volumes=[{"source": "/srv/zdjecia", "target": "/data"}])
    html = admin.get(f"/apps/{app['id']}/clone").text
    assert "/srv/zdjecia" in html and 'name="name"' not in html  # nie da się bezpiecznie: samo wyjaśnienie


def test_names_and_replacements():
    assert clone._volume_name("blog-dane", "blog", "blog-2") == "blog-2-dane" and clone._volume_name("dane", "blog", "blog-2") == "blog-2-dane"
    assert clone._volume_name("myblog-dane", "blog", "b2") == "b2-myblog-dane"
    pairs = [("a.pl", "b.pl"), ("app-x", "app-y")]
    text = "https://a.pl/x api.a.pl a.pl.com me@a.pl app-x:80 u@app-x my-app-x app-x-db"
    assert clone.swap(text, pairs) == "https://b.pl/x api.a.pl a.pl.com me@a.pl app-y:80 u@app-y my-app-x app-x-db"
    assert guest.SPARE_PORTS == clone_compose.SPARE_PORTS
