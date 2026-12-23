"""Szybka baza: węzeł i rodzaj wybiera człowiek, resztę losuje Deployra, a dane logowania trafiają do banku danych."""

import pytest
from test_guest import friend  # noqa: F401
from test_resources import nodes, wait_job  # noqa: F401

from deployra_common.schemas import AppSpec
from deployra_panel.services import databases, deploy, guest, quick_db


@pytest.fixture
def ready(admin, nodes):  # noqa: F811
    panel = admin.app.state.panel
    for node_id in nodes:
        panel.db.update("nodes", node_id, info={"version": "5.2.0"})
    return admin, panel, list(nodes)


def make(admin, panel, node_id, **form):
    response = admin.post("/databases/quick", data={"node_id": str(node_id), "engine": "mariadb", **form})
    assert response.status_code == 204, response.text
    conn = panel.db.fetchone("SELECT * FROM db_connections ORDER BY id DESC LIMIT 1")
    app = panel.db.get("apps", conn["app_id"])
    wait_job(panel, app["last_job"])
    return response, conn, app, deploy.load(panel, app)[0]


@pytest.mark.parametrize("engine, image, port, keys", [
    ("mariadb", "mariadb:", 3306, ("MARIADB_USER", "MARIADB_PASSWORD", "MARIADB_DATABASE")),
    ("mysql", "mysql:", 3306, ("MYSQL_USER", "MYSQL_PASSWORD", "MYSQL_DATABASE")),
    ("postgres", "postgres:", 5432, ("POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB")),
    ("mongodb", "mongo:", 27017, ("MONGO_INITDB_ROOT_USERNAME", "MONGO_INITDB_ROOT_PASSWORD", "MONGO_INITDB_DATABASE")),
])  # fmt: skip
def test_database_gets_random_login_and_lands_in_the_bank(ready, engine, image, port, keys):
    admin, panel, (node_id, _) = ready
    response, conn, app, spec = make(admin, panel, node_id, engine=engine, name="Sklep")
    assert response.headers["HX-Redirect"] == f"/databases?login={conn['id']}#c{conn['id']}"
    user, password, dbname = (spec.env[key] for key in keys)
    assert spec.source.image.startswith(image) and spec.container_port == port and dbname == "sklep" and app["slug"] == "db-sklep"
    assert user.startswith("u_") and len(password) >= 32 and len({user, password, *spec.env.values()}) == len(spec.env)
    assert spec.internal and not spec.network and spec.volumes[0].source == "deployra-db-sklep-data"  # nie zajmuje portu węzła
    assert (conn["container"], conn["port"], conn["username"], conn["dbname"], conn["node_id"]) == ("app-db-sklep", port, user, dbname, node_id)
    assert conn["engine"] == (engine if engine in ("postgres", "mongodb") else "mysql") and password not in conn["password"]
    shown = admin.post(f"/databases/connections/{conn['id']}/login").text
    assert password in shown and user in shown and f"@app-db-sklep:{port}/sklep" in shown
    assert ("authSource=admin" in shown) == (engine == "mongodb")
    page = admin.get("/databases", headers={"HX-Request": ""}).text
    assert "app-db-sklep" in page and "/databases/quick" in page and password not in page


def test_every_database_is_different(ready):
    admin, panel, (node_id, _) = ready
    specs = [make(admin, panel, node_id, name=name)[3] for name in ("Baza", "Baza", "", "", "mysql", "Żółw i spółka 2026 z bardzo długą nazwą")]
    assert len({s.slug for s in specs}) == len(specs) and len({s.env["MARIADB_PASSWORD"] for s in specs}) == len(specs)
    names = [s.env["MARIADB_DATABASE"] for s in specs]
    assert all(n[0].isalpha() and len(n) <= 31 and n.replace("_", "a").isalnum() and n.isascii() for n in names) and "mysql" not in names


def test_options(ready, friend):  # noqa: F811
    admin, panel, (node_id, _) = ready
    client, user = friend
    _, conn, _, spec = make(admin, panel, node_id, owner_id=str(user["id"]), memory_mb="1024", outside="1", backup="1")
    assert conn["owner_id"] == user["id"] and spec.network == guest.network(user["id"]) and spec.memory_mb == 1024 and not spec.internal
    assert spec.volumes[0].source.startswith(spec.network)
    schedule = panel.db.fetchone("SELECT * FROM db_backup_schedules")
    assert (schedule["container"], schedule["verify"], schedule["enabled"]) == (conn["container"], 1, 1)
    assert conn["container"] in client.get("/bank").text  # właściciel widzi ją u siebie
    assert client.post("/databases/quick", data={"node_id": str(node_id), "engine": "mariadb"}).status_code in (303, 403, 404, 204)
    assert panel.db.scalar("SELECT COUNT(*) FROM db_connections") == 1


@pytest.mark.parametrize("form", [{"engine": "oracle"}, {"node_id": "999"}, {"memory_mb": "16"}, {"owner_id": "999"}])
def test_bad_forms(ready, form):
    admin, panel, (node_id, _) = ready
    assert admin.post("/databases/quick", data={"node_id": str(node_id), "engine": "mariadb", **form}).status_code == 400
    assert not panel.db.fetchall("SELECT id FROM apps") and not panel.db.fetchall("SELECT id FROM db_connections")


def test_old_node_is_named(ready):
    admin, panel, (node_id, _) = ready
    panel.db.update("nodes", node_id, info={"version": "5.1.0"})
    response = admin.post("/databases/quick", data={"node_id": str(node_id), "engine": "postgres"})
    assert response.status_code == 400 and "5.2.0" in response.headers["HX-Trigger"]


def test_mongodb_is_refused_where_it_cannot_start(ready):
    """MongoDB od 5.0 potrzebuje AVX; węzeł, który nie podaje cech procesora, może spróbować."""
    admin, panel, (node_id, _) = ready
    panel.db.update("nodes", node_id, info={"version": "5.2.0", "hardware": {"mongodb": False}})
    response = admin.post("/databases/quick", data={"node_id": str(node_id), "engine": "mongodb"})
    assert response.status_code == 400 and "AVX" in response.headers["HX-Trigger"] and not panel.db.fetchall("SELECT id FROM apps")
    make(admin, panel, node_id, engine="mariadb")
    panel.db.update("nodes", node_id, info={"version": "5.2.0", "hardware": {"mongodb": None}})
    assert make(admin, panel, node_id, engine="mongodb", name="config")[3].env["MONGO_INITDB_DATABASE"] == "db_config"  # nazwa zajęta przez serwer


def test_removing_the_app_with_data_removes_the_entry(ready):
    admin, panel, (node_id, _) = ready
    kept, gone = make(admin, panel, node_id, name="a"), make(admin, panel, node_id, name="b")
    outside = databases.create(panel, {"name": "obca", "app_id": gone[2]["id"], "node_id": node_id, "host": "db.example.com", "port": 3306})
    databases.forget_app(panel, kept[2]["id"], kept[2]["slug"], with_data=False)
    databases.forget_app(panel, gone[2]["id"], gone[2]["slug"], with_data=True)
    left = {row["id"]: row["app_id"] for row in panel.db.fetchall("SELECT id, app_id FROM db_connections")}
    assert left == {kept[1]["id"]: None, outside: None}


def test_database_from_the_catalog_is_remembered(ready):
    _, panel, (node_id, _) = ready

    def remember(slug, image, env, **more):
        spec = AppSpec.model_validate({"slug": slug, "source": {"kind": "image", "image": image}, "container_port": 5432 if "postgres" in image else 3306, "env": env, **more})
        found = quick_db.remember(panel, deploy.create_app_row(panel, slug, node_id, spec, {}), node_id, spec)
        return found and panel.db.get("db_connections", found)

    pg = remember("pg", "postgres:17", {"POSTGRES_PASSWORD": "tajne", "POSTGRES_DB": "x"})
    assert (pg["username"], pg["dbname"], pg["engine"], panel.sealer.unseal(pg["password"])) == ("postgres", "x", "postgres", "tajne")
    root = remember("my", "mysql:8", {"MYSQL_ROOT_PASSWORD": "tajne"})
    assert root["username"] == "root" and not root["dbname"]
    mongo = remember("mo", "bitnami/mongodb:7.0", {"MONGODB_ROOT_PASSWORD": "tajne", "MONGODB_USERNAME": "x", "MONGODB_PASSWORD": "inne", "MONGODB_DATABASE": "y"})
    assert (mongo["username"], mongo["dbname"], mongo["engine"], panel.sealer.unseal(mongo["password"])) == ("root", "y", "mongodb", "tajne")
    assert remember("mb", "mongo:8", {}) is None and remember("me", "mongo-express:1", {"MONGO_INITDB_ROOT_PASSWORD": "x"}) is None
    assert remember("bez", "mysql:8", {"MYSQL_ALLOW_EMPTY_PASSWORD": "1"}) is None
    assert remember("www", "nginx:alpine", {}) is None


def test_catalog_databases_get_random_logins(ready):
    _, panel, _ = ready
    for key in ("apps-catalog:postgres", "apps-catalog:mariadb", "apps-catalog:mysql", "apps-catalog:mongodb"):
        first, second = (panel.plugins.app_template(key)["env"] for _ in range(2))
        logins = [next(line for line in env.splitlines() if "USER" in line.split("=")[0]) for env in (first, second)]
        assert logins[0] != logins[1] and "${" not in first, key
