"""Zmiana pojedynczych wierszy z podglądu tabeli: baza demo (SQLite), SQL dla MySQL i PostgreSQL, trasy węzła."""

from datetime import timedelta

import pytest
from test_pgwire import catalog, data_row, described, error, msg, server, target  # noqa: F401

from deployra_backend.services import dbbrowse

WP = ("wordpress", "wp_options")


@pytest.fixture
def demo():
    return dbbrowse.DemoBrowser(dbbrowse._DemoConn(dbbrowse._seed_demo()))


def value(demo, column="option_value", key=1):
    return demo._all(f"SELECT {column} FROM wordpress.wp_options WHERE option_id = %s", [key])[0][0]


def test_rows_carry_full_keys(demo):
    page = demo.rows("nextcloud", "oc_appconfig")
    assert page["keys"][0] == {"appid": "core", "configkey": "installedat"} and len(page["keys"]) == len(page["rows"])
    assert demo.rows("wordpress", "wp_published")["keys"][0] is None  # widok nie ma klucza
    long_key = "k" * 5000
    demo._run("CREATE TABLE wordpress.dlugie (id TEXT PRIMARY KEY)")
    demo._run("INSERT INTO wordpress.dlugie VALUES (%s)", [long_key])
    page = demo.rows("wordpress", "dlugie")
    assert page["rows"][0][0]["len"] == 5000 and page["keys"][0] == {"id": long_key}
    assert demo.row_delete("wordpress", "dlugie", {"id": long_key}) == {"deleted": 1}


def test_one_value_changes_in_one_row(demo):
    before = demo.rows(*WP)["rows"]
    evil = "x'; DROP TABLE wp_options; -- %s \\ \"`"
    assert demo.row_update(*WP, {"option_id": 1}, "option_value", evil) == {"value": evil}
    assert value(demo) == evil and demo.rows(*WP)["rows"][1:] == before[1:]
    assert demo.row_update(*WP, {"option_id": 1}, "option_value", "") == {"value": ""} and value(demo) == ""
    assert demo.row_update(*WP, {"option_id": 1}, "option_value", None) == {"value": None} and value(demo) is None
    assert demo.row_update(*WP, {"option_id": 1}, "option_id", "900") == {"reload": True} and value(demo, "option_name", 900) == "siteurl"
    long = "a" * 5000
    assert demo.row_update(*WP, {"option_id": 2}, "option_value", long)["value"] == {"text": "a" * 300, "len": 5000}
    assert demo.row_get(*WP, {"option_id": 2}, "option_value")["value"] == long  # do edycji idzie całość, nie podgląd


def test_reading_a_value_for_editing(demo, monkeypatch):
    post = ("wordpress", "wp_posts")
    full = demo.row_get(*post, {"ID": 4}, "post_content")
    assert full["length"] > 1000 and len(full["value"]) == full["length"] and full["column"]["name"] == "post_content"
    assert demo.row_get(*post, {"ID": 3}, "thumbnail") | {"column": 0} == {"column": 0, "value": None, "binary": True, "length": 5}
    assert demo.row_get(*post, {"ID": 4}, "thumbnail")["value"] is None and "binary" not in demo.row_get(*post, {"ID": 4}, "thumbnail")
    monkeypatch.setattr(dbbrowse, "EDIT_LIMIT", 100)
    assert demo.row_get(*post, {"ID": 4}, "post_content")["too_long"]


@pytest.mark.parametrize("db, table, key, column, text, message", [
    ("wordpress", "wp_posts", {"ID": 3}, "thumbnail", "x", "binarnych"),
    ("wordpress", "wp_posts", {"ID": 3}, "post_title", None, "NULL"),
    ("wordpress", "wp_posts", {"ID": 9999}, "post_title", "x", "już nie ma"),
    ("wordpress", "wp_posts", {"ID": 3}, "post_title` = 'x', `post_status", "x", "kolumny"),
    ("wordpress", "wp_posts", {"ID` = 1 OR `ID": 3}, "post_title", "x", "wskazać wiersza"),
    ("wordpress", "wp_posts", {"post_status": "publish"}, "post_title", "x", "wskazać wiersza"),
    ("wordpress", "wp_posts", {"ID": None}, "post_title", "x", "wskazać wiersza"),
    ("wordpress", "wp_posts", {"ID": {"hex": "zz"}}, "post_title", "x", "wskazać wiersza"),
    ("wordpress", "wp_posts", {"ID": [1, 2]}, "post_title", "x", "wskazać wiersza"),
    ("nextcloud", "oc_appconfig", {"appid": "core"}, "configvalue", "x", "wskazać wiersza"),  # część klucza to wiele wierszy
    ("wordpress", "wp_posts` SET post_title = 'x'; --", {"ID": 3}, "post_title", "x", "Nie ma tabeli"),
    ("wordpress", "sqlite_master", {"name": "wp_posts"}, "sql", "x", "Nie ma tabeli"),
    ("wordpress", "wp_published", {"ID": 1}, "post_title", "x", "widok"),
    ("mysql", "user", {"User": "root"}, "Host", "x", "samego serwera"),
    ("nie_ma", "x", {"id": 1}, "x", "x", "nie_ma"),
])  # fmt: skip
def test_refused_changes(demo, db, table, key, column, text, message):
    everything = [demo.rows(d, x)["rows"] for d, x in (("wordpress", "wp_posts"), ("nextcloud", "oc_appconfig"))]
    with pytest.raises(dbbrowse.DbError, match=message):
        demo.row_update(db, table, key, column, text)
    with pytest.raises(dbbrowse.DbError):
        demo.row_delete(db, table, {**key, "nie_ma": 1})
    assert [demo.rows(d, x)["rows"] for d, x in (("wordpress", "wp_posts"), ("nextcloud", "oc_appconfig"))] == everything


def test_table_without_a_key(demo):
    demo._run("CREATE TABLE wordpress.log (at TEXT, what TEXT)")
    demo._run("INSERT INTO wordpress.log VALUES ('1', 'a'), ('1', 'a')")
    assert demo.rows("wordpress", "log")["keys"] == [None, None]
    for call in (lambda: demo.row_update("wordpress", "log", {"at": "1"}, "what", "b"), lambda: demo.row_delete("wordpress", "log", {"at": "1"})):
        with pytest.raises(dbbrowse.DbError, match="klucza głównego"):
            call()
    assert demo.row_insert("wordpress", "log", {"what": "nowy"}) == {"inserted": 1}  # dodać wiersz można i tak
    assert demo._all("SELECT at, what FROM wordpress.log ORDER BY rowid")[-1] == (None, "nowy")


def test_insert_and_delete(demo):
    assert demo.row_insert(*WP, {"option_name": "nowa", "option_value": None}) == {"inserted": 1}
    new = demo._all("SELECT option_id, option_value, autoload FROM wordpress.wp_options WHERE option_name = 'nowa'")[0]
    assert new[1:] == (None, "yes")  # pominięta kolumna dostała wartość domyślną
    with pytest.raises(dbbrowse.DbError, match="UNIQUE"):
        demo.row_insert(*WP, {"option_name": "nowa"})
    with pytest.raises(dbbrowse.DbError, match="NULL"):
        demo.row_insert(*WP, {"option_name": None})
    with pytest.raises(dbbrowse.DbError, match="kolumny"):
        demo.row_insert(*WP, {"option_name`) SELECT 1; --": "x"})
    with pytest.raises(dbbrowse.DbError, match="widok"):
        demo.row_insert("wordpress", "wp_published", {"post_title": "x"})
    assert demo.row_delete(*WP, {"option_id": new[0]}) == {"deleted": 1}
    with pytest.raises(dbbrowse.DbError, match="już nie ma"):
        demo.row_delete(*WP, {"option_id": new[0]})
    demo._run("CREATE TABLE wordpress.licznik (id INTEGER PRIMARY KEY, n INTEGER DEFAULT 7)")
    demo.row_insert("wordpress", "licznik", {})
    assert demo._all("SELECT id, n FROM wordpress.licznik") == [(1, 7)]


def test_change_that_hits_more_rows_is_rolled_back(demo, monkeypatch):
    real = demo._run

    def run(sql, args=()):
        return real(sql, args) + (1 if sql.startswith(("UPDATE", "DELETE")) else 0)

    monkeypatch.setattr(demo, "_run", run)
    before = value(demo)
    with pytest.raises(dbbrowse.DbError, match="cofnięto"):
        demo.row_update(*WP, {"option_id": 1}, "option_value", "x")
    with pytest.raises(dbbrowse.DbError, match="cofnięto"):
        demo.row_delete(*WP, {"option_id": 1})
    assert value(demo) == before


def test_time_columns_keep_the_mysql_format():
    assert dbbrowse.cell(timedelta(hours=26, minutes=5), 0) == "26:05:00"
    assert dbbrowse.cell(-timedelta(hours=1, seconds=1), 0) == "-01:00:01" and dbbrowse.cell(timedelta(seconds=1.5), 0) == "00:00:01.5"
    assert dbbrowse.key_cell(b"\x01\xff") == {"hex": "01ff"} and dbbrowse.key_cell("tekst" * 200) == "tekst" * 200


# --- MySQL: dokładny SQL i zachowanie przy błędach ---------------------------------------------------------


class MySqlConn:
    """Połączenie w stylu PyMySQL: zapisuje zapytania z parametrami, odpowiada według treści."""

    def __init__(self, current=(("stara",),), changed=1):
        self.ran, self.current, self.changed, self.rowcount = [], list(current), changed, -1

    def cursor(self):
        return self

    def close(self):
        pass

    def execute(self, sql, args):
        self.ran.append((sql % tuple(f"<{a!r}>" for a in args), args))
        self.rowcount = self.changed if sql.startswith(("UPDATE", "DELETE", "INSERT")) else 0
        if isinstance(self.changed, Exception) and sql.startswith("UPDATE"):
            raise self.changed
        if "information_schema.TABLES" in sql:
            self.rows = [("t%`x", "BASE TABLE", "InnoDB", 1, 1, 1, "utf8mb4", "")]
        elif "information_schema.COLUMNS" in sql:
            self.rows = [("i`d", "binary(2)", "NO", "PRI", None, "", ""), ("na%me", "varchar(9)", "YES", "", None, "", "")]
        else:
            self.rows = self.current if sql.startswith("SELECT") else []

    def fetchall(self):
        return self.rows

    @property
    def changes(self):
        return [sql for sql, _ in self.ran if "information_schema" not in sql]


def test_mysql_statements():
    conn = MySqlConn()
    out = dbbrowse.Browser(conn).row_update("sklep", "t%`x", {"i`d": {"hex": "01ff"}}, "na%me", "nowa %s '")
    assert out == {"value": "stara"}
    where = "WHERE `i``d` = <b'\\x01\\xff'>"
    assert conn.changes == [
        "SET SESSION sql_mode = CONCAT(@@sql_mode, ',STRICT_ALL_TABLES'), innodb_lock_wait_timeout = 10", "BEGIN",
        f"SELECT `na%me` FROM `sklep`.`t%``x` {where} FOR UPDATE", f"UPDATE `sklep`.`t%``x` SET `na%me` = <\"nowa %s '\"> {where}",
        f"SELECT `na%me` FROM `sklep`.`t%``x` {where}", "COMMIT",
    ]  # fmt: skip
    conn = MySqlConn(changed=0)  # ta sama wartość: MySQL mówi „0 zmienionych”, a wiersz istnieje
    assert dbbrowse.Browser(conn).row_update("sklep", "t%`x", {"i`d": {"hex": "01"}}, "na%me", "stara") and conn.changes[-1] == "COMMIT"
    conn = MySqlConn()
    dbbrowse.Browser(conn).row_insert("sklep", "t%`x", {})
    assert conn.changes[-2:] == ["INSERT INTO `sklep`.`t%``x` () VALUES ()", "COMMIT"]


@pytest.mark.parametrize("conn", [MySqlConn(current=[]), MySqlConn(current=[("a",), ("b",)]), MySqlConn(changed=2), MySqlConn(current=[(b"\x89PNG\0",)]),
                                  MySqlConn(changed=Exception(1406, "Data too long for column 'na%me'"))])  # fmt: skip
def test_mysql_rolls_back(conn):
    with pytest.raises(dbbrowse.DbError):
        dbbrowse.Browser(conn).row_update("sklep", "t%`x", {"i`d": {"hex": "01"}}, "na%me", "nowa")
    assert conn.changes[-1] == "ROLLBACK" and "COMMIT" not in conn.changes


# --- PostgreSQL ----------------------------------------------------------------------------------------------


def pg_answers(sql):
    if sql.startswith("UPDATE"):
        return error("22P02", "invalid input syntax") if "zla" in sql else msg(b"C", b"UPDATE 1\0")
    if sql.startswith(("DELETE", "INSERT")):
        return msg(b"C", b"DELETE 1\0" if sql.startswith("DELETE") else b"INSERT 0 1\0")
    if sql in ("BEGIN", "COMMIT", "ROLLBACK"):
        return msg(b"C", sql.encode() + b"\0")
    if sql.startswith('SELECT "'):
        return described(("x", 25)) + data_row(b"tekst") + msg(b"C", b"SELECT 1\0")
    return catalog(sql)


def test_postgres_statements(server, ctx):  # noqa: F811
    fake = server(answers=pg_answers)
    with dbbrowse.open_session(ctx, target(fake), viewed="sklep") as session:
        column = '100% "x"'
        assert session.row_update("sklep", "zamowienia", {"id": 5}, column, "it's \\ 100%") == {"value": "tekst"}
        sent = fake.queries[fake.queries.index("BEGIN") :]
        assert sent == [
            "BEGIN", "SET LOCAL lock_timeout = '10s'",
            'SELECT "100% ""x""" FROM "public"."zamowienia" WHERE "id" = 5 FOR UPDATE',
            'UPDATE "public"."zamowienia" SET "100% ""x""" =  E\'it\'\'s \\\\ 100%\' WHERE "id" = 5',
            'SELECT "100% ""x""" FROM "public"."zamowienia" WHERE "id" = 5', "COMMIT",
        ]  # fmt: skip
        with pytest.raises(dbbrowse.DbError, match="22P02"):
            session.row_update("sklep", "zamowienia", {"id": "5"}, column, "zla")
        assert fake.queries[-1] == "ROLLBACK"
        session.row_insert("sklep", "zamowienia", {})
        assert fake.queries[-2] == 'INSERT INTO "public"."zamowienia" DEFAULT VALUES'
        assert session.row_delete("sklep", "zamowienia", {"id": 5}) == {"deleted": 1}
        for table, message in (("cms.wpisy", "widok"), ("pg_catalog.pg_class", "Nie ma tabeli"), ("nie_ma", "Nie ma tabeli")):
            with pytest.raises(dbbrowse.DbError, match=message):
                session.row_delete("sklep", table, {"id": 5})


# --- trasy ------------------------------------------------------------------------------------------------------


def test_api(api, ctx, monkeypatch):
    monkeypatch.setattr(ctx.config, "fake_docker", True)
    monkeypatch.setattr(dbbrowse, "_demo", None)
    base = {"container": "x", "db": "wordpress", "table": "wp_users"}

    def call(op, **body):
        return api.request("POST", f"/api/db/row/{op}", json={**base, **body})

    row = {"key": {"ID": 2}, "column": "user_email"}
    assert call("get", **row).json()["value"] is None
    assert call("update", **row, value="a@example.com").json() == {"value": "a@example.com"}
    assert call("update", **row).status_code == 422 and call("get", **row).json()["value"] == "a@example.com"  # brak wartości to nie NULL
    assert call("update", **row, value="x", null=True).status_code == 422
    assert call("update", **row, null=True).json() == {"value": None}
    assert call("insert", values={"user_login": "nowy", "user_email": None}).json() == {"inserted": 1}
    assert call("delete", key={"ID": 3}).json() == {"deleted": 1} and call("delete", key={"ID": 3}).status_code == 400
    assert call("delete", key={}).status_code == 422
    assert call("update", key={"ID": 1}, column="user_login", null=True).status_code == 400
