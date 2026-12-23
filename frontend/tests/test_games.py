"""Szablony gier: porty TCP i UDP na węźle, pola serwera, losowe hasła i zgoda na licencję."""

import re

import pytest
import yaml

from deployra_common import envfile
from deployra_common.schemas import AppSource, AppSpec
from deployra_panel.services import deploy, guest, resources
from test_clone import world  # noqa: F401 — fixture
from test_guest import friend  # noqa: F401 — fixture
from test_resources import job_of, nodes, wait_job  # noqa: F401 — `nodes` to fixture

GAMES = {  # port dla graczy i wszystkie porty na węźle
    "minecraft": (25565, set()), "terraria": (7777, set()), "valheim": (2456, {"2456/udp", "2457/udp"}), "factorio": (34197, {"34197/udp"}),
    "palworld": (8211, {"8211/udp"}), "satisfactory": (7777, {"7777/udp", "8888/tcp"}), "cs2": (27015, {"27015/udp"}),
    "7dtd": (26900, {"26900/udp", "26901/udp", "26902/udp"}), "necesse": (14159, {"14159/udp"}), "enshrouded": (15637, {"15637/udp"}),
}  # fmt: skip


def template(panel, name):
    return panel.plugins.app_template(f"apps-catalog:{name}")


def ports_of(text, service):
    return {re.sub(r"^\d+:", "", p) for p in yaml.safe_load(text)["services"][service].get("ports", [])}


def install(world, name, **form):  # noqa: F811
    admin, panel, nodes, _ = world  # noqa: F811
    nodes[1].usage["host"].update(ram_total=64 * 1024**3, ram_used=4 * 1024**3)
    resources.LATEST.clear()
    response = admin.post(f"/apps/marketplace/apps-catalog:{name}/install", data={"name": name, "node_id": "1", **form})
    assert response.status_code in (200, 204, 303), response.headers.get("HX-Trigger")
    job = wait_job(panel, job_of(response))
    assert job.status == "ok", "\n".join(job.lines)
    app = panel.db.fetchone("SELECT * FROM apps ORDER BY id DESC")
    return job, app, deploy.load(panel, app)[0]


def test_every_listed_game_is_covered(panel):
    assert {t["id"] for t in panel.plugins.app_templates() if t["category"] == "games"} == set(GAMES) - {"minecraft"}


@pytest.mark.parametrize("name", GAMES)
def test_game_template_is_complete(panel, name):
    tpl = template(panel, name)
    main, extra = GAMES[name]
    env, _ = envfile.parse(tpl["env"])
    raw = tpl["source"]["compose"]
    assert tpl["description"] and "RANDOM" not in tpl["env"] and "RANDOM" not in raw
    used = set(re.findall(r"\$\{(\w+)\}", raw))
    assert used == set(env)  # każda zmienna z formularza trafia do gry i żadna nie jest pusta przez literówkę
    assert {f["key"] for f in tpl["fields"]} <= set(env) and all(f["label"] for f in tpl["fields"])
    text, service, host_port, play = guest.build(raw, {"memory_mb": 4096, "cpus": 2}, tpl["container_port"], tpl["source"]["expose_service"], set(), True)
    assert service == name and host_port == play == main == tpl["container_port"]
    assert ports_of(text, service) == {p for p in extra}
    box = yaml.safe_load(text)["services"][service]
    assert box["image"] == yaml.safe_load(raw)["services"][name]["image"] and ":" in box["image"] and box["volumes"]
    AppSpec(slug=name, source=AppSource(kind="compose", compose=text, expose_service=service), container_port=main, host_port=host_port, env=env)


def test_passwords_are_random_and_easy_to_type(panel):
    first, second = (envfile.parse(template(panel, "palworld")["env"])[0] for _ in range(2))
    assert re.fullmatch(r"[a-z2-9]{12}", first["SERVER_PASSWORD"]) and len({first["SERVER_PASSWORD"], first["ADMIN_PASSWORD"], second["SERVER_PASSWORD"]}) == 3


def test_install_page_shows_fields_and_ports(world):  # noqa: F811
    admin, *_ = world
    html = admin.get("/apps/marketplace/apps-catalog:valheim/install").text
    assert 'name="field_SERVER_PASS"' in html and 'minlength="5"' in html and "2456/udp, 2457/udp" in html and "force_ssl" not in html
    assert "SERVER_PUBLIC=true" in html and "SERVER_PASS=" not in html and "marketplace." not in html.replace("/marketplace", "")
    assert "7777/tcp + udp, 8888/tcp" in admin.get("/apps/marketplace/apps-catalog:satisfactory/install").text
    assert "steamcommunity.com/dev/managegameservers" in admin.get("/apps/marketplace/apps-catalog:cs2/install").text
    postgres = admin.get("/apps/marketplace/apps-catalog:postgres/install").text
    assert "POSTGRES_PASSWORD=" in postgres and "field_" not in postgres
    moved = admin.get("/apps/new?template=apps-catalog:minecraft")
    assert moved.headers.get("HX-Redirect") == "/apps/marketplace/apps-catalog:minecraft/install"


def test_admin_installs_a_udp_game(world):  # noqa: F811
    admin, panel, nodes, _ = world  # noqa: F811
    job, app, spec = install(world, "valheim", field_SERVER_NAME="Wyspa  Ani", field_WORLD_NAME="Midgard", field_SERVER_PASS="tajne-haslo")
    assert spec.env == {"SERVER_NAME": "Wyspa Ani", "WORLD_NAME": "Midgard", "SERVER_PASS": "tajne-haslo", "SERVER_PUBLIC": "true"}
    assert spec.host_port == 2456 and spec.domains == [] and app["site_id"] is None and app["play_address"].endswith(":2456")
    assert set(yaml.safe_load(spec.source.compose)["services"]["valheim"]["ports"]) == {"2456:2456/udp", "2457:2457/udp"}
    assert "tajne-haslo" not in "\n".join(job.lines) and app["play_address"] in admin.get(f"/apps/{app['id']}").text


def test_game_too_big_for_the_node_does_not_start(world):  # noqa: F811
    admin, panel, nodes, _ = world  # noqa: F811
    response = admin.post("/apps/marketplace/apps-catalog:palworld/install", data={"name": "Pal", "node_id": "1"})
    job = wait_job(panel, job_of(response))
    assert job.status == "error" and "16384" in job.error and "/api/apps/deploy" not in nodes[1].jobs()


def test_second_game_on_the_node_gets_free_ports(world):  # noqa: F811
    first = install(world, "satisfactory")[2]
    job, app, spec = install(world, "satisfactory", slug="druga")
    ports = yaml.safe_load(spec.source.compose)["services"]["satisfactory"]["ports"]
    assert first.host_port == 7777 and spec.host_port != 7777 and f"{spec.host_port}:7777/udp" in ports  # TCP i UDP pod jednym numerem
    assert "8888:8888/tcp" not in ports and app["play_address"].endswith(f":{spec.host_port}")
    assert any(str(spec.host_port) in line for line in job.lines)


def test_missing_or_wrong_fields_stop_the_install(world):  # noqa: F811
    admin, panel, *_ = world

    def refused(name, **form):
        response = admin.post(f"/apps/marketplace/apps-catalog:{name}/install", data={"name": name, "node_id": "1", **form})
        assert response.status_code == 400 and not panel.db.all("apps")
        return response.headers["HX-Trigger"].encode().decode("unicode_escape")

    assert "EULA" in refused("minecraft")
    assert "Steam" in refused("cs2")  # tokenu nie da się wylosować
    assert "5" in refused("valheim", field_SERVER_PASS="abc")
    assert "nie domena" in refused("terraria", domains="nie domena")


def test_minecraft_needs_consent_and_pairs_itself(world):  # noqa: F811
    admin, panel, *_ = world
    _, app, spec = install(world, "minecraft", field_EULA="1")
    assert spec.env["EULA"] == "TRUE" and spec.host_port == 25565 and spec.env["DEPLOYRA_PAIR_CODE"] != "auto"
    assert "EULA: ${EULA}" in spec.source.compose
    assert panel.db.fetchone("SELECT id FROM minecraft_servers WHERE app_id = ?", [app["id"]])


def test_account_game_respects_memory_limit_and_fields(friend, panel):  # noqa: F811
    client, user = friend
    page = client.get("/servers/new").text
    assert "Terraria" in page and 'name="field_WORLD_NAME"' in page and 'name="field_EULA"' in page
    form = {"name": "Gra", "addr": "port", "template": "apps-catalog:palworld"}
    response = client.post("/servers/new", data=form)
    assert response.status_code == 400 and "16384" in response.headers["HX-Trigger"] and not panel.db.all("apps")
    response = client.post("/servers/new", data={**form, "template": "apps-catalog:terraria", "field_PASSWORD": "", "field_WORLD_NAME": "Moj swiat"})
    assert response.status_code == 204, response.headers.get("HX-Trigger")
    spec = deploy.load(panel, panel.db.fetchone("SELECT * FROM apps"))[0]
    assert spec.env["WORLD_NAME"] == "Moj swiat" and spec.env["PASSWORD"] == "" and spec.env["WORLD_SIZE"] == "2"
    assert yaml.safe_load(spec.source.compose)["services"]["terraria"]["mem_limit"] == "1024m"
