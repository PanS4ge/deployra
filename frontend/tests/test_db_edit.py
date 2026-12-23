"""Bank danych: jedna baza dla kilku aplikacji oraz zmiana, dodawanie i usuwanie wierszy z podglądu tabeli."""

import copy
import json
import re

import pytest
from test_bank import _key, dns, world  # noqa: F401
from test_databases import VIEW, FakeDbNode, add_app, add_node, toast_of
from test_guest import friend  # noqa: F401
from test_resources import nodes  # noqa: F401

from deployra_common.client import RemoteError
from deployra_common.schemas import AppSpec
from deployra_panel.permissions import Permission
from deployra_panel.security import SESSION_COOKIE
from deployra_panel.services import bank, databases, deploy


def links(panel):
    return {(row["connection_id"], row["app_id"]) for row in panel.db.fetchall("SELECT * FROM db_connection_apps")}


# --- jedna baza dla kilku aplikacji ---------------------------------------------------------------------------


@pytest.fixture
def shop(admin, monkeypatch):
    panel = admin.app.state.panel
    node_id = add_node(panel)
    panel.db.update("nodes", node_id, info={"version": "5.2.0"})
    fake = FakeDbNode()
    monkeypatch.setattr(panel, "node_client", lambda node: fake)
    base, blog, store = (add_app(panel, node_id, slug=slug) for slug in ("db-sklep", "blog", "sklep"))
    conn = databases.create(panel, {"name": "Sklep", "node_id": node_id, "app_id": base, "container": "app-db-sklep", "endpoint": "local", "port": 3306,
                                    "username": "u", "password": panel.sealer.seal("tajne"), "dbname": "sklep", "ssl": ""})  # fmt: skip
    return admin, panel, node_id, fake, base, blog, store, conn


def test_one_database_for_several_apps(shop):
    admin, panel, node_id, _, base, blog, store, conn = shop
    form = {"kind": "container", "node_id": node_id, "container": "app-db-sklep", "username": "u", "name": "Sklep", "dbname": "sklep", "apps_shown": "1"}
    page = admin.get("/databases", headers={"HX-Request": ""}).text
    assert page.count('name="app_ids"') == 6 and "app_id\"" not in re.sub(r'name="app_ids"', "", page)  # nowe połączenie i edycja, po 3 aplikacje
    assert admin.post(f"/databases/connections/{conn}", data={**form, "app_ids": [blog, store]}).status_code == 204
    assert links(panel) == {(conn, base), (conn, blog), (conn, store)}
    row = panel.db.get("db_connections", conn)
    assert row["app_id"] == base and panel.sealer.unseal(row["password"]) == "tajne"  # aplikacji, w której działa baza, nie da się odznaczyć
    page = admin.get("/databases", headers={"HX-Request": ""}).text
    assert all(f'<a href="/apps/{app_id}">' in page for app_id in (base, blog, store))
    for app_id in (blog, store):  # przycisk „Baza danych” w każdej aplikacji prowadzi do tej samej bazy
        assert admin.get(f"/apps/{app_id}/database").headers["HX-Redirect"] == f"/databases/c{conn}?app={app_id}"
    admin.post(f"/databases/connections/{conn}", data={**form, "app_ids": [store]})
    assert links(panel) == {(conn, base), (conn, store)}
    assert admin.post(f"/databases/connections/{conn}", data={**form, "app_ids": [999]}).status_code == 400


def test_link_and_unlink_from_the_app(shop):
    admin, panel, _, _, base, blog, store, conn = shop
    page = admin.get(f"/apps/{blog}/database", headers={"HX-Request": ""}).text
    assert f'<option value="{conn}"' in page and "Sklep · app-db-sklep / sklep" in page
    for app_id in (blog, store, store):
        response = admin.post(f"/databases/connections/{conn}/link", data={"app_id": app_id, "next": f"/apps/{app_id}/database?manage=1"})
        assert response.headers["HX-Redirect"] == f"/apps/{app_id}/database?manage=1"
    assert links(panel) == {(conn, base), (conn, blog), (conn, store)}
    page = admin.get(f"/apps/{blog}/database?manage=1", headers={"HX-Request": ""}).text
    assert f"/databases/connections/{conn}/unlink" in page and "wspólna z" in page
    assert "/unlink" not in admin.get(f"/apps/{base}/database?manage=1", headers={"HX-Request": ""}).text
    assert admin.post(f"/databases/connections/{conn}/unlink", data={"app_id": blog}).status_code == 204
    assert links(panel) == {(conn, base), (conn, store)} and panel.db.get("db_connections", conn)["password"]  # wpis zostaje
    assert admin.post(f"/databases/connections/{conn}/unlink", data={"app_id": base}).status_code == 400
    assert admin.post(f"/databases/connections/{conn}/link", data={"app_id": 999}).status_code == 400
    assert admin.post("/databases/connections/999/link", data={"app_id": blog}).status_code == 409


def test_removing_apps_keeps_the_shared_database(shop):
    _, panel, node_id, _, base, blog, store, conn = shop
    outside = databases.create(panel, {"name": "obca", "app_id": blog, "node_id": node_id, "host": "db.example.com", "port": 3306})
    for app_id in (blog, store):
        databases.link(panel, conn, app_id)
    databases.link(panel, outside, store)
    databases.forget_app(panel, blog, "blog", with_data=True)
    assert links(panel) == {(conn, base), (conn, store), (outside, store)} and panel.db.get("db_connections", outside)["app_id"] is None
    assert [c["id"] for c in databases.connections(panel, store)] == [conn, outside]
    databases.forget_app(panel, base, "db-sklep", with_data=True)  # znika sama baza z danymi
    assert not panel.db.get("db_connections", conn) and links(panel) == {(outside, store)}
    databases.delete(panel, outside)
    assert not links(panel)


def test_app_that_cannot_reach_the_database_is_told_why(shop):
    admin, panel, node_id, _, base, blog, store, conn = shop
    far = add_app(panel, add_node(panel, "drugi"), slug="daleko")
    spec = {"slug": "goscia", "source": {"kind": "image", "image": "nginx:alpine"}, "container_port": 80, "network": "deployra-u7"}
    guest = deploy.create_app_row(panel, "goscia", node_id, AppSpec.model_validate(spec), {})
    stack = AppSpec.model_validate({"slug": "stos", "source": {"kind": "compose", "compose": "services: {web: {image: nginx}}"}, "container_port": 80})
    stack = deploy.create_app_row(panel, "stos", node_id, stack, {})
    messages = {}
    for app_id in (far, guest, stack, blog):
        response = admin.post(f"/databases/connections/{conn}/link", data={"app_id": app_id})
        assert response.status_code == 204
        messages[app_id] = databases.unreachable(panel, panel.db.get("db_connections", conn), panel.db.get("apps", app_id))
    assert "innym węźle" in messages[far] and "sieci" in messages[guest] and "compose" in messages[stack] and not messages[blog]
    assert messages[far] in admin.get("/databases", headers={"HX-Request": ""}).text
    remote = databases.create(panel, {"name": "obca", "app_ids": [far, guest], "node_id": node_id, "host": "db.example.com", "port": 3306})
    assert not databases.unreachable(panel, panel.db.get("db_connections", remote), panel.db.get("apps", far))


def test_app_page_finds_the_database_already_in_the_bank(shop):
    admin, panel, _, fake, base, blog, store, conn = shop
    fake.containers = [{"id": "a", "name": "app-blog", "image": "wordpress:6", "state": "running", "app": "blog", "ports": []},
                       {"id": "b", "name": "app-db-sklep", "image": "mariadb:11", "state": "running", "app": "db-sklep", "ports": []}]  # fmt: skip
    fake.info = {"Config": {"Env": ["DB_HOST=app-db-sklep", "DB_USER=u", "DB_PASSWORD=x", "DB_NAME=sklep"]}}
    page = admin.get(f"/apps/{blog}/database", headers={"HX-Request": ""}).text
    assert "już w banku danych" in page and f'<option value="{conn}" selected' in page
    fake.info["Config"]["Env"][-1] = "DB_NAME=inna"
    assert "już w banku danych" not in admin.get(f"/apps/{blog}/database", headers={"HX-Request": ""}).text


def test_account_edit_does_not_touch_links(world, admin):  # noqa: F811
    client, user, panel, _, node_id, mine, _ = world
    conn = databases.create(panel, {"name": "x", "node_id": node_id, "app_ids": [mine], "app_id": mine, "host": "93.184.216.34", "port": 3306, "username": "u",
                                    "owner_id": user["id"], "endpoint": "local", "ssl": ""})  # fmt: skip
    form = {"host": "93.184.216.34", "port": "3306", "username": "u2", "app_ids": "999", "apps_shown": "1"}
    assert client.post(f"/bank/connections/{conn}", data=form).status_code == 204
    assert links(panel) == {(conn, mine)} and panel.db.get("db_connections", conn)["username"] == "u2"
    assert client.post(f"/databases/connections/{conn}/link", data={"app_id": mine}).status_code == 403


# --- zmiana wierszy ----------------------------------------------------------------------------------------------


class RowNode(FakeDbNode):
    answers = {"get": {"column": {"name": "post_title", "type": "text", "null": True}, "value": "stara", "length": 5},
               "update": {"value": "nowa <b>"}, "insert": {"inserted": 1}, "delete": {"deleted": 1}}  # fmt: skip

    async def post(self, path, json=None, **kwargs):
        if "/row/" not in path or self.fail:
            return await super().post(path, json, **kwargs)
        self.posts.append((path, json))
        return self.answers[path.rsplit("/", 1)[-1]]


@pytest.fixture
def rows(admin, monkeypatch):
    panel = admin.app.state.panel
    node_id = add_node(panel)
    panel.db.update("nodes", node_id, info={"version": "5.2.0"})
    view = copy.deepcopy(VIEW)
    view["rows"]["keys"] = [{"ID": 1}, {"ID": {"hex": "01ff"}}]
    fake = RowNode(view=view)
    fake.answers = copy.deepcopy(RowNode.answers)
    monkeypatch.setattr(panel, "node_client", lambda node: fake)
    return admin, panel, node_id, fake, f"/databases/n{node_id}~local~wp-db"


WHERE = {"db": "wp", "table": "wp_posts"}


def test_table_offers_editing_only_where_it_is_possible(rows):
    admin, panel, node_id, fake, base = rows

    def page():
        return admin.get(f"{base}?db=wp&table=wp_posts", headers={"HX-Request": ""}).text

    text = page()
    assert text.count("data-key=") == 2 and "&#34;ID&#34;: 1}" in text and f'hx-post="{base}/row/delete"' in text and f'hx-post="{base}/row/insert"' in text
    assert 'id="row-editor"' in text and text.count('data-col="') == 6 and "ID = 0x01ff" in text
    fake.view["rows"].update(primary=[], keys=[None, None])
    text = page()
    assert "klucza głównego" in text and "data-key" not in text and "/row/delete" not in text and "/row/insert" in text  # dodać wiersz nadal można
    fake.view["tables"][0]["view"] = True
    text = page()
    assert "widok" in text and "/row/" not in text
    fake.view["overview"]["databases"][1]["system"] = True
    assert "/row/" not in page()
    fake.view["overview"]["databases"][1]["system"], fake.view["tables"][0]["view"] = False, False
    fake.view["overview"]["dialect"] = "mongodb"
    assert "/row/" not in page()
    fake.view["overview"]["dialect"] = "postgres"
    assert "/row/insert" in page()
    panel.db.update("nodes", node_id, info={"version": "5.1.0"})
    text = page()
    assert "5.2.0" in text and "/row/" not in text
    for op in ("form", "update", "insert", "delete"):
        assert admin.post(f"{base}/row/{op}", data=WHERE).status_code == 400
    assert not [path for path, _ in fake.posts if "/row/" in path]


def test_edit_window_shows_the_full_value(rows):
    admin, _, _, fake, base = rows
    cell = {**WHERE, "key": '{"ID": 1}', "column": "post_title"}
    fake.answers["get"]["value"] = "\n<script>" + "ż" * 900
    text = admin.post(f"{base}/row/form", data=cell).text
    assert fake.posts[-1] == ("/api/db/row/get", {"container": "wp-db", "ep": "local", **WHERE, "key": {"ID": 1}, "column": "post_title"})
    assert ">\n\n&lt;script&gt;" + "ż" * 900 + "</textarea>" in text and 'name="null"' in text and f'hx-post="{base}/row/update"' in text and 'name="crlf"' not in text
    fake.answers["get"]["value"] = "a\r\nb"
    assert 'name="crlf"' in admin.post(f"{base}/row/form", data=cell).text
    fake.answers["get"].update(value=None, column={"name": "post_title", "type": "text", "null": False})
    text = admin.post(f"{base}/row/form", data=cell).text
    assert "isNull: true" in text and 'name="null"' not in text
    for state in ({"binary": True}, {"too_long": True}):  # tylko do odczytu: nie ma czego wysłać
        fake.answers["get"] = {"column": {"name": "x", "type": "blob", "null": True}, "value": None, "length": 5000, **state}
        text = admin.post(f"{base}/row/form", data=cell).text
        assert "<textarea" not in text and 'name="value"' not in text and "5" in text


def test_saving_one_value(rows):
    admin, panel, _, fake, base = rows
    cell = {**WHERE, "key": '{"ID": 1}', "column": "post_title"}

    def sent(**form):
        response = admin.post(f"{base}/row/update", data={**cell, **form})
        assert response.status_code in (200, 204), response.text
        body = fake.posts[-1][1]
        return response, body.get("value"), body["null"]

    response, value, null = sent(value="nowa")
    assert (value, null) == ("nowa", False) and response.text.strip() == "nowa &lt;b&gt;" and toast_of(response)["level"] == "ok"
    assert sent(value="")[1:] == ("", False) and sent(value="reszta", null="1")[1:] == (None, True)  # pusty tekst to nie NULL
    assert sent(value="a\r\nb\nc")[1] == "a\nb\nc" and sent(value="a\nb", crlf="1")[1] == "a\r\nb"
    fake.answers["update"] = {"reload": True}
    assert sent(value="5")[0].headers["HX-Refresh"] == "true"
    before = len(fake.posts)
    for bad in ({}, {"value": "x", "key": "nie json"}, {"value": "x", "key": "[]"}, {"value": "x", "key": ""}):
        assert admin.post(f"{base}/row/update", data={**cell, **bad}).status_code == 400
    assert len(fake.posts) == before
    assert admin.post(f"{base}/row/drop", data=cell).status_code == 404
    fake.fail = RemoteError(400, "(1406) Data too long")
    failed = admin.post(f"{base}/row/update", data={**cell, "value": "x"})
    assert failed.status_code == 400 and "1406" in toast_of(failed)["message"]


def test_adding_and_deleting_rows(rows):
    admin, _, _, fake, base = rows
    form = {**WHERE, "column": ["ID", "post_title", "thumb"], "mode": ["default", "value", "null"], "value": ["", "Tytuł", "śmieć"], "next": f"{base}?db=wp&table=wp_posts"}
    response = admin.post(f"{base}/row/insert", data=form)
    assert response.headers["HX-Redirect"] == f"{base}?db=wp&table=wp_posts"
    assert fake.posts[-1] == ("/api/db/row/insert", {"container": "wp-db", "ep": "local", **WHERE, "values": {"post_title": "Tytuł", "thumb": None}})
    assert admin.post(f"{base}/row/insert", data={**form, "next": "https://zly.example"}).headers["HX-Redirect"] == base
    for bad in ({"mode": ["value"]}, {"mode": ["default", "sql", "null"]}):
        assert admin.post(f"{base}/row/insert", data={**form, **bad}).status_code == 400
    response = admin.post(f"{base}/row/delete", data={**WHERE, "key": '{"ID": {"hex": "01ff"}}'})
    assert response.status_code == 200 and not response.text and fake.posts[-1][1]["key"] == {"ID": {"hex": "01ff"}}  # 200: wiersz znika z tabeli


def test_editing_needs_the_write_permission(rows, client):
    _, panel, _, fake, base = rows
    user_id = panel.db.insert("users", email="v@example.com", password_hash="x", name="V", permissions=Permission.ALLOW_DATABASES.value)
    sid, csrf = panel.sessions.create(user_id, "127.0.0.1", "pytest")
    client.cookies.clear()
    client.cookies.set(SESSION_COOKIE, sid)
    client.headers.update({"X-CSRF-Token": csrf, "HX-Request": "true"})
    text = client.get(f"{base}?db=wp&table=wp_posts", headers={"HX-Request": ""}).text
    assert "Witaj" in text and "/row/" not in text and "data-key" not in text
    for op in ("form", "update", "insert", "delete"):
        assert client.post(f"{base}/row/{op}", data={**WHERE, "key": '{"ID": 1}', "column": "post_title", "value": "x"}).status_code == 403
    assert not [path for path, _ in fake.posts if "/row/" in path]


def test_audit_log_has_changes_without_values(rows):
    admin, panel, _, _, base = rows
    cell = {**WHERE, "key": '{"ID": 1}', "column": "post_title", "value": "sekretna-wartosc"}
    for op in ("form", "update", "delete"):
        admin.post(f"{base}/row/{op}", data=cell)
    log = panel.db.fetchall("SELECT * FROM audit_log ORDER BY id")
    paths = [row["path"] for row in log if "/row/" in (row["path"] or "")]
    assert paths == [f"{base}/row/update", f"{base}/row/delete"] and "sekretna" not in json.dumps(log, default=str)


def test_account_changes_only_its_own_database(world, monkeypatch):  # noqa: F811
    client, user, panel, _, node_id, mine, _ = world
    fake = RowNode()
    monkeypatch.setattr(panel, "node_client", lambda node: fake)
    panel.db.update("nodes", node_id, info={"version": "5.2.0"})
    values = {"name": "x", "node_id": node_id, "host": "sql.hosting.example", "port": 3306, "username": "u", "endpoint": "local", "ssl": ""}
    own, foreign = databases.create(panel, {**values, "owner_id": user["id"]}), databases.create(panel, {**values, "owner_id": 1})
    cell = {**WHERE, "key": '{"ID": 1}', "column": "post_title", "value": "x"}
    assert client.post(f"/bank/c{own}/row/update", data=cell).status_code == 200
    assert fake.posts[-1][0] == "/api/db/row/update" and fake.posts[-1][1]["host"] == "93.184.216.34"  # sprawdzony adres, nie nazwa
    assert client.post(f"/bank/c{own}/row/insert", data={**WHERE, "next": ""}).headers["HX-Redirect"] == f"/bank/c{own}"
    assert f"/bank/c{own}/row/form" in client.get(f"/bank/c{own}?db=wp&table=wp_posts").text.replace("&quot;", '"')
    count = len(fake.posts)
    for key in (f"c{foreign}", "c999", _key(node_id, "cudza-db-1")):
        for op in ("form", "update", "insert", "delete"):
            assert client.post(f"/bank/{key}/row/{op}", data=cell).status_code == 404, (key, op)
    assert client.post(f"/databases/c{own}/row/update", data=cell).status_code == 403 and len(fake.posts) == count
    assert bank.own_connections(panel, user)[0]["id"] == own
