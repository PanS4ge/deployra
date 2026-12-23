"""Bank danych: administrator widzi wszystkie bazy, konto tylko swoje; adresy z zewnątrz nie wejdą do sieci wewnętrznej."""

import pytest
from test_databases import FakeDbNode, add_app, add_node, toast_of
from test_guest import friend  # noqa: F401
from test_resources import host, nodes  # noqa: F401

from deployra_panel.services import access, bank, databases

FORM = {"host": "sql.hosting.example", "port": "3306", "username": "u1", "password": "haslo-z-hostingu", "dbname": "sklep"}
WEB = {"/bank", "/bank/discovered"}


@pytest.fixture
def dns(monkeypatch):
    names = {"sql.hosting.example": {"93.184.216.34"}, "wewn.example": {"10.8.0.1"}, "mieszany.example": {"93.184.216.34", "127.0.0.1"}, "nasz.example": {"93.184.216.99"}}
    monkeypatch.setattr(bank, "_addresses", lambda h: names.get(h, {h} if h.replace(".", "").isdigit() or ":" in h else set()))
    return names


@pytest.fixture
def world(friend, dns, monkeypatch):  # noqa: F811
    client, user = friend
    panel = client.app.state.panel
    node_id = panel.db.fetchone("SELECT id FROM nodes ORDER BY id")["id"]
    mine, other = add_app(panel, node_id, slug="moja"), add_app(panel, node_id, slug="cudza")
    fake = FakeDbNode(containers=[
        {"id": "a", "name": "moja-db-1", "image": "mariadb:11", "state": "running", "app": "moja", "stack": "moja"},
        {"id": "b", "name": "cudza-db-1", "image": "mysql:8", "state": "running", "app": "cudza", "stack": "cudza"},
        {"id": "c", "name": "wolna", "image": "mysql:8", "state": "running"},
    ])  # fmt: skip
    monkeypatch.setattr(panel, "node_client", lambda node: fake)
    panel.db.execute("DELETE FROM db_connections")
    return client, user, panel, fake, node_id, mine, other


def _key(node_id, name):
    return databases.local_key(node_id, "local", name)


def test_account_sees_only_databases_of_its_apps(world):
    client, user, panel, _, node_id, mine, _ = world
    assert "moja-db-1" not in client.get("/bank/discovered").text
    grant = access.add(panel, user["id"], "app", "PL", app_id=mine)
    assert "moja-db-1" not in client.get("/bank/discovered").text  # bez konsoli nie ma wejścia do bazy
    panel.db.update("grants", grant, perms="PLC")
    page = client.get("/bank/discovered").text
    assert "moja-db-1" in page and "cudza-db-1" not in page and "wolna" not in page
    assert client.get(f"/bank/{_key(node_id, 'moja-db-1')}?db=wp&table=wp_posts").status_code == 200
    assert client.post(f"/bank/{_key(node_id, 'moja-db-1')}/sql", data={"sql": "SELECT 1"}).status_code == 200
    for name in ("cudza-db-1", "wolna", "nie-ma"):
        assert client.get(f"/bank/{_key(node_id, name)}").status_code == 404
        assert client.post(f"/bank/{_key(node_id, name)}/sql", data={"sql": "SELECT 1"}).status_code == 404
    access.add(panel, user["id"], "container", "C", node_id=node_id, container="wolna")
    assert "wolna" in client.get("/bank/discovered").text


def test_scoped_account_cannot_open_the_admin_list(world):
    client, *_ = world
    for path in ("/databases", "/databases/discovered", "/databases/c1"):
        assert client.get(path, headers={"HX-Request": ""}).headers.get("location") == "/servers", path
    assert 'href="/bank"' in client.get("/servers").text


def test_own_hosting_database(world, admin):
    client, user, panel, fake, node_id, *_ = world
    assert client.post("/bank/connections/test", data=FORM).status_code == 200
    assert fake.posts[-1][1]["host"] == "93.184.216.34"  # do węzła idzie sprawdzony adres, nie nazwa
    done = client.post("/bank/connections", data={**FORM, "kind": "container", "container": "cudza-db-1", "app_id": "2", "owner_id": "1", "ssl": "verify"})
    conn = panel.db.fetchone("SELECT * FROM db_connections")
    assert done.headers["HX-Redirect"] == f"/bank/c{conn['id']}"
    assert (conn["owner_id"], conn["container"], conn["app_id"], conn["ssl"]) == (user["id"], None, None, "require") and "haslo" not in conn["password"]
    page = client.get(f"/bank/c{conn['id']}").text
    assert "sql.hosting.example" in page and "93.184.216.34" not in page
    assert "haslo-z-hostingu" in client.post(f"/bank/connections/{conn['id']}/login").text
    assert "kolega@example.com" in admin.get("/databases", headers={"HX-Request": ""}).text  # administrator widzi wszystko
    panel.db.update("db_connections", conn["id"], owner_id=1)
    for method, path in (("get", f"/bank/c{conn['id']}"), ("post", f"/bank/connections/{conn['id']}"), ("post", f"/bank/connections/{conn['id']}/delete"),
                         ("post", f"/bank/connections/{conn['id']}/login"), ("post", f"/bank/c{conn['id']}/sql")):  # fmt: skip
        assert getattr(client, method)(path, **({"data": FORM} if method == "post" else {})).status_code == 404, path
    assert panel.db.get("db_connections", conn["id"])


def test_internal_addresses_are_refused(world, dns):
    client, _, panel, fake, node_id, *_ = world
    panel.db.update("nodes", node_id, transport="direct", api_url="https://nasz.example:8443")
    before = len(fake.posts)
    for bad in ("wewn.example", "mieszany.example", "nasz.example", "127.0.0.1", "192.168.1.5", "::1", "169.254.169.254", "::ffff:10.0.0.1", "nie-ma.example"):
        assert client.post("/bank/connections", data={**FORM, "host": bad}).status_code == 400, bad
        assert client.post("/bank/connections/test", data={**FORM, "host": bad}).status_code == 400, bad
    assert len(fake.posts) == before and not panel.db.fetchall("SELECT id FROM db_connections")
    client.post("/bank/connections", data=FORM)
    conn = panel.db.scalar("SELECT id FROM db_connections")
    dns["sql.hosting.example"] = {"10.0.0.5"}  # nazwa po zapisaniu wskazuje sieć wewnętrzną
    assert client.get(f"/bank/c{conn}").status_code == 400 and len(fake.posts) == before


def test_admin_creates_a_database_for_an_account(world, admin):
    client, user, panel, fake, node_id, *_ = world
    ran = []

    async def post(path, json=None, **kwargs):
        if not path.endswith("/overview"):  # sam odczyt rodzaju serwera
            ran.append(json)
        return {"results": [], "error": fake.error if "GRANT" in json.get("sql", "") else None, **fake.view}

    fake.post, fake.error = post, None
    key = _key(node_id, "wolna")
    for bad in ("", "1a", "a b", "a`b", "mysql", "x" * 32):
        assert admin.post(f"/databases/{key}/create", data={"name": bad}).status_code == 400, bad
    assert admin.post(f"/databases/{key}/create", data={"name": "sklep_1", "owner_id": str(user["id"])}).status_code == 204
    assert [r["sql"].split()[0] for r in ran] == ["CREATE", "CREATE", "GRANT"] and "`sklep\\_1`.*" in ran[2]["sql"]
    conn = panel.db.fetchone("SELECT * FROM db_connections")
    assert conn["owner_id"] == user["id"] and conn["username"] == "sklep_1" and conn["container"] == "wolna"
    assert "sklep_1" in client.get("/bank").text and client.get(f"/bank/c{conn['id']}").status_code == 200
    assert ran[-1]["user"] == "sklep_1" and ran[-1]["password"]  # konto wchodzi swoim użytkownikiem, nie rootem
    assert client.post(f"/bank/connections/{conn['id']}", data=FORM).status_code == 400
    assert client.post(f"/bank/connections/{conn['id']}/delete").status_code == 400
    fake.error, count = "(1044) Access denied", len(ran)
    failed = admin.post(f"/databases/{key}/create", data={"name": "inna"})
    assert failed.status_code == 400 and "1044" in toast_of(failed)["message"] and "DROP DATABASE" in ran[-1]["sql"] and len(ran) == count + 4
    assert admin.post(f"/settings/users/{user['id']}/delete").status_code == 204
    assert panel.db.get("db_connections", conn["id"])["owner_id"] is None


def test_admin_creates_a_postgres_database(world, admin):
    _, user, panel, fake, node_id, *_ = world
    panel.db.update("nodes", node_id, info={"version": "5.2.0"})
    conn_id = databases.create(panel, {"name": "PG", "node_id": node_id, "container": "wolna", "engine": "postgres", "port": 5432, "endpoint": "local"})
    ran = []

    async def post(path, json=None, **kwargs):
        if "sql" in json:
            ran.append(json)
        return {"results": [], "error": "(42501) permission denied" if fake.broken and "REVOKE" in json.get("sql", "") else None, **fake.view}

    fake.post, fake.broken = post, False
    assert admin.post(f"/databases/c{conn_id}/create", data={"name": "Sklep", "owner_id": str(user["id"])}).status_code == 204
    assert [r["sql"].split()[0] for r in ran] == ["CREATE", "CREATE", "REVOKE"] and all(r["engine"] == "postgres" for r in ran)
    assert 'ROLE "sklep"' in ran[0]["sql"] and 'OWNER "sklep"' in ran[1]["sql"]
    conn = panel.db.fetchone("SELECT * FROM db_connections WHERE username = 'sklep'")
    assert (conn["engine"], conn["dbname"], conn["owner_id"]) == ("postgres", "sklep", user["id"])
    assert f"postgresql://sklep:{panel.sealer.unseal(conn['password'])}@wolna:5432/sklep" in admin.post(f"/databases/connections/{conn['id']}/login").text
    fake.broken = True
    assert admin.post(f"/databases/c{conn_id}/create", data={"name": "druga"}).status_code == 400
    assert [r["sql"] for r in ran[-2:]] == ['DROP DATABASE "druga"', 'DROP ROLE "druga"']  # każde osobno, poza transakcją


def test_admin_creates_a_mongodb_database(world, admin):
    _, user, panel, fake, node_id, *_ = world
    panel.db.update("nodes", node_id, info={"version": "5.2.0"})
    base = {"name": "Mongo", "node_id": node_id, "engine": "mongodb", "port": 27017, "endpoint": "local"}
    inside, outside = databases.create(panel, {**base, "container": "wolna"}), databases.create(panel, {**base, "host": "db.example.com", "ssl": "require"})
    ran = []

    async def post(path, json=None, **kwargs):
        if path.endswith("/overview"):
            return {"dialect": "mongodb", "databases": [{"name": "admin"}, {"name": "zajeta"}]}
        ran.append(json)
        return {"results": [], "error": "(51003) User already exists" if fake.broken else None}

    fake.post, fake.broken = post, False
    for name in ("Zajeta", "config"):  # serwer nie zgłosiłby, że taka baza już jest
        assert admin.post(f"/databases/c{inside}/create", data={"name": name}).status_code == 400 and not ran
    for source, name, home, tail in ((inside, "sklep", "admin", "@wolna:27017/sklep?authSource=admin"), (outside, "blog", "blog", "@db.example.com:27017/blog?tls=true")):
        assert admin.post(f"/databases/c{source}/create", data={"name": name, "owner_id": str(user["id"])}).status_code == 204
        assert ran[-1]["sql"].startswith(f'db.getSiblingDB("{home}").createUser(') and f'role: "readWrite", db: "{name}"' in ran[-1]["sql"]
        conn = panel.db.fetchone("SELECT * FROM db_connections WHERE username = ?", [name])
        assert (conn["engine"], conn["dbname"], conn["owner_id"]) == ("mongodb", name, user["id"])
        password = panel.sealer.unseal(conn["password"])
        assert password in ran[-1]["sql"] and f"mongodb://{name}:{password}{tail}" in admin.post(f"/databases/connections/{conn['id']}/login").text
    fake.broken = True
    refused = admin.post(f"/databases/c{inside}/create", data={"name": "druga"})
    assert refused.status_code == 400 and "51003" in toast_of(refused)["message"] and len(ran) == 3


def test_admin_goes_to_the_full_list(admin):
    assert admin.get("/bank", headers={"HX-Request": ""}).headers["location"] == "/databases"
    add_node(admin.app.state.panel)
    assert "databases/connections" in admin.get("/databases", headers={"HX-Request": ""}).text
