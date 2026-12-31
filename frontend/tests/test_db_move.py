"""Przenoszenie bazy panelu: kopia, przejście w locie, wycofanie. Prawdziwy MySQL tylko z DEPLOYRA_TEST_MYSQL (GitHub Actions)."""

import json
import os
import re
import time

import pytest

from deployra_panel.config import Config
from deployra_panel.context import Panel
from deployra_panel.db import Database, mysql_args
from deployra_panel.migrations import MIGRATIONS
from deployra_panel.services import db_move, panel_backup, sso

MYSQL = os.environ.get("DEPLOYRA_TEST_MYSQL", "")  # np. mysql://root:root@127.0.0.1:3306
# słowa zastrzeżone w MySQL 8 i MariaDB, które wyglądają jak zwykłe nazwy kolumn (bez apostrofów wywracają CREATE TABLE)
RESERVED = set("""ACCESSIBLE ANALYZE BETWEEN BOTH CALL CHANGE CHECK COLUMN CONDITION CONSTRAINT CROSS CUBE CURSOR DATABASE DATABASES DESC DESCRIBE DUAL EACH EMPTY ENCLOSED
EXCEPT EXIT EXPLAIN FETCH FOR FORCE FOREIGN FROM FUNCTION GENERATED GET GRANT GROUP GROUPING GROUPS IGNORE IN INFILE INOUT INTERVAL INTO ITERATE KEY KEYS KILL LAG LATERAL LEAD
LEADING LEAVE LEFT LIKE LIMIT LINEAR LINES LOAD LOCALTIME LOCK LOOP MATCH MOD NATURAL OF OPTIMIZE OPTION OUT OUTER OUTFILE OVER PARTITION PROCEDURE PURGE RANGE RANK READ
READS RECURSIVE REFERENCES RELEASE RENAME REPEAT REPLACE REQUIRE RESIGNAL RESTRICT RETURN REVOKE RIGHT ROW ROWS SCHEMA SCHEMAS SELECT SENSITIVE SEPARATOR SHOW SIGNAL SPATIAL SQL
SSL STARTING STORED SYSTEM TERMINATED TO TRAILING TRIGGER UNDO UNION UNLOCK USAGE USE USING VALUES VARYING VIRTUAL WHEN WHERE WHILE WINDOW WRITE""".split())


def _fill(panel):
    panel.db.insert("users", email="ada@example.com", password_hash="x", permissions="0", created_at="2026-01-01")
    panel.db.set_setting("base_domain", "przykład.pl")
    panel.db.insert("sites", kind="proxy", domains=["a.example.com", "b.example.com"], target={"type": "node", "port": 1}, created_at="x")
    panel.db.insert("audit_log", at=time.time(), action="t" * 180, ok=1)
    for n in range(1203):
        panel.db.insert("node_samples", node_id=1, ts=float(n), cpu=n / 7)
    panel.db.execute("DELETE FROM node_samples WHERE id = 5")


def _check(panel):
    assert panel.db.scalar("SELECT email FROM users WHERE id = 1") == "ada@example.com"
    assert panel.db.setting("base_domain") == "przykład.pl"
    assert panel.db.get("sites", 1)["domains"] == ["a.example.com", "b.example.com"]
    assert panel.db.scalar("SELECT COUNT(*) FROM node_samples") == 1202
    assert panel.db.fetchone("SELECT ts FROM node_samples WHERE id = 6")["ts"] == 5.0
    assert panel.db.insert("users", email="nowy@example.com", password_hash="x") == 2


@pytest.mark.parametrize("dialect", ["mysql", "sqlite"])
def test_column_names_are_not_reserved_words(dialect):
    for number, statements in MIGRATIONS:
        for sql in statements(dialect):
            if body := re.match(r"\s*CREATE TABLE \w+ \((.*)\)", sql, re.DOTALL):
                names = [part.split()[0] for part in re.split(r",(?![^()]*\))", body.group(1)) if part.split()]
            else:
                names = re.findall(r"ADD COLUMN (\S+)", sql)
            bad = [n for n in names if n.upper() in RESERVED - {"PRIMARY"}]
            assert dialect == "sqlite" or not bad, (number, bad)


def test_overview_page_and_validation(admin):
    page = admin.get("/settings/database", headers={"HX-Request": ""}).text
    assert "deployra.sqlite" in page and "/settings/database/move" in page
    good = {"host": "127.0.0.1", "port": "1", "username": "u", "password": "tajne-haslo", "dbname": "deployra"}
    for change in ({"host": "a b"}, {"host": "169.254.169.254"}, {"port": "0"}, {"username": ""}, {"dbname": "x`; DROP"}, {"dbname": ""}):
        assert admin.post("/settings/database/test", data={**good, **change}).status_code == 400, change
    refused = admin.post("/settings/database/test", data=good)
    assert refused.status_code == 400 and "tajne-haslo" not in refused.headers["HX-Trigger"]


def test_failed_move_keeps_the_old_database(admin, panel):
    response = admin.post("/settings/database/move", data={"host": "127.0.0.1", "port": "1", "username": "u", "password": "p", "dbname": "deployra"})
    job = panel.jobs.get(response.headers["HX-Redirect"].rsplit("/", 1)[1])
    for _ in range(300):
        if job.done:
            break
        time.sleep(0.05)
    assert job.status == "error" and panel.db.dialect == "sqlite" and panel.has_users()
    assert not (panel.config.data_dir / db_move.FILE).exists()


def test_env_wins_over_stored_address(config, monkeypatch):
    monkeypatch.setenv("DEPLOYRA_DB", f"sqlite:///{(config.data_dir / 'inna.sqlite').as_posix()}")
    config.ensure_dirs()
    (config.data_dir / db_move.FILE).write_text(json.dumps({"url": "v1:nie-do-odczytania"}))
    panel = Panel(Config())
    assert panel.db.url.endswith("inna.sqlite") and panel.config.db_pinned


def test_copy_and_live_switch(config, tmp_path):
    """Ta sama kopia co do MySQL, tylko z SQLite do SQLite: obiekty trzymające `panel.db` widzą nową bazę bez restartu."""
    panel = Panel(config)
    _fill(panel)
    held, target = panel.sessions.db, Database(f"sqlite:///{(tmp_path / 'nowa.sqlite').as_posix()}")
    db_move._swap(panel, target, "mysql://u:sekret@h/x")
    assert held is panel.db and panel.db.url.endswith("nowa.sqlite")
    stored = (config.data_dir / db_move.FILE).read_text()
    assert "sekret" not in stored and db_move._stored(config, panel.sealer) == "mysql://u:sekret@h/x"
    _check(panel)


def test_target_with_deployra_tables_is_refused(tmp_path):
    url = f"sqlite:///{(tmp_path / 'zajeta.sqlite').as_posix()}"
    Database(url).migrate()
    with pytest.raises(ValueError):
        db_move.connect(url)


def test_mysql_address():
    form = {"host": "db.example.com", "port": "3307", "username": "u@x", "password": "p:/?#ż", "dbname": "moja-baza", "ssl": "require"}
    args = mysql_args(db_move.url_from_form(form))
    assert (args["host"], args["port"], args["user"], args["password"], args["database"]) == ("db.example.com", 3307, "u@x", "p:/?#ż", "moja-baza")
    assert args["ssl"].check_hostname is False and "p:" not in db_move.place(db_move.url_from_form(form))


# --- prawdziwy MySQL ----------------------------------------------------------------------------------


@pytest.fixture
def mysql_url():
    if not MYSQL:
        pytest.skip("bez DEPLOYRA_TEST_MYSQL")
    import pymysql

    name = f"dpl_{os.getpid()}_{time.monotonic_ns()}"
    root = pymysql.connect(**{**mysql_args(MYSQL + "/x"), "database": None})
    root.cursor().execute(f"CREATE DATABASE `{name}` CHARACTER SET utf8mb4")
    yield f"{MYSQL}/{name}"
    root.cursor().execute(f"DROP DATABASE `{name}`")
    root.close()


class Log:
    def __init__(self):
        self.lines = []

    def log(self, text):
        self.lines.append(str(text))


def test_mysql_there_and_back(config, mysql_url):
    panel = Panel(config)
    _fill(panel)
    panel.db.execute("UPDATE audit_log SET action = ?", ["długi" * 80])  # ponad 190 znaków: kolumna ma się poszerzyć
    panel.db.execute("INSERT INTO monitor_hourly (monitor_id, hour, checks) VALUES (1, 1, ?)", [2**40])
    db_move.to_mysql(panel, Log(), mysql_url)
    assert panel.db.dialect == "mysql" and panel.db.scalar("SELECT checks FROM monitor_hourly") == 2**40
    assert len(panel.db.scalar("SELECT action FROM audit_log")) == 400
    _check(panel)
    again = Panel(Config())  # po restarcie panel sam wraca do MySQL
    assert again.db.dialect == "mysql" and again.db.scalar("SELECT COUNT(*) FROM users") == 2
    again.db.close()
    db_move.to_sqlite(panel, Log())
    assert panel.db.dialect == "sqlite" and panel.db.scalar("SELECT COUNT(*) FROM users") == 2 and not (config.data_dir / db_move.FILE).exists()


def test_failed_copy_leaves_mysql_clean(config, mysql_url, monkeypatch):
    panel = Panel(config)
    _fill(panel)
    monkeypatch.setattr(db_move, "_widen", lambda src, dst, table: (_ for _ in ()).throw(RuntimeError("bum")) if table == "users" else None)
    with pytest.raises(Exception, match="bum"):
        db_move.to_mysql(panel, Log(), mysql_url)
    assert panel.db.dialect == "sqlite" and panel.has_users()
    db = Database(mysql_url)
    assert not db_move._names(db)
    db.close()


def test_full_backup_and_outside_accounts_on_mysql(config, mysql_url):
    """Pełna kopia wraca na MySQL, a konta zewnętrzne różniące się tylko wielkością liter to dalej dwie osoby."""
    panel = Panel(config)
    _fill(panel)
    db_move.to_mysql(panel, Log(), mysql_url)
    panel.db.set_setting("cloudflare_token", panel.sealer.seal("cf-token"))
    provider = panel.db.insert("sso_providers", kind="oidc", name="SSO", client_id="a", client_secret="b", created_at="x")
    row = {"id": provider, "name": "SSO", "allow_panel": 1, "match_email": 0}
    bob = panel.db.insert("users", email="bob@example.com", password_hash="x")
    sso.link(panel, row, sso.Identity("Ab1"), 1)
    sso.link(panel, row, sso.Identity("aB1"), bob)
    panel.db.insert("stacks", node_id=1, ep="local", name="sklep", git={"url": "https://example.com/r.git", "path": "a/compose.yml"}, created_at="x")
    raw = panel_backup.create(panel, "haslo-do-kopii")
    for table in ("users", "sites", "stacks", "sso_identities"):
        panel.db.execute(f"DELETE FROM {table}")
    panel_backup.restore(panel, raw, "haslo-do-kopii")
    assert panel.db.get("sites", 1)["domains"] == ["a.example.com", "b.example.com"]
    assert sso.user_for(panel, row, sso.Identity("Ab1"))["id"] == 1 and sso.user_for(panel, row, sso.Identity("aB1"))["id"] == bob
    assert panel.db.fetchone("SELECT * FROM stacks")["git"]["path"] == "a/compose.yml"
    assert panel.sealer.unseal(panel.db.setting("cloudflare_token")) == "cf-token"
    panel.db.close()


def test_panel_works_on_mysql(mysql_url, monkeypatch, tmp_path):
    """Panel od zera na MySQL: konfiguracja, logowanie, wszystkie główne strony i historia zadań po restarcie."""
    from fastapi.testclient import TestClient

    from conftest import csrf_of
    from deployra_panel.app import create_app
    from test_pages import PAGES

    for key, value in {"DATA": str(tmp_path / "d"), "DB": mysql_url, "WG": "off", "MONITORING": "off", "UPDATE_CHECKS": "off", "VULN_CHECKS": "off",
                       "IMAGE_CHECKS": "off", "UPDATE_DIR": str(tmp_path / "u")}.items():  # fmt: skip
        monkeypatch.setenv(f"DEPLOYRA_{key}", value)
    app = create_app(Config())
    with TestClient(app, follow_redirects=False) as client:
        panel = app.state.panel
        done = client.post("/setup", data={"setup_code": panel.setup_code(), "name": "Ada", "surname": "L", "email": "a@example.com", "password": "bardzo-tajne",
                                           "password_repeat": "bardzo-tajne", "base_domain": "example.com", "panel_domain": "p.example.com"}, headers={"HX-Request": "true"})  # fmt: skip
        assert done.status_code == 204
        client.headers.update({"X-CSRF-Token": csrf_of(client)})
        for path in PAGES:
            assert client.get(path).status_code < 400, path

        async def work(job):
            job.log("linia")

        job = client.portal.call(lambda: panel.jobs.start("test", "Test", work))
        for _ in range(100):
            if job.done:
                break
            time.sleep(0.05)
        assert "linia" in panel.db.scalar("SELECT `lines` FROM jobs WHERE id = ?", [job.id])
