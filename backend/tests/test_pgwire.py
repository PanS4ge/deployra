"""PostgreSQL w przeglądarce baz: protokół na prawdziwym gnieździe (atrapa serwera), SCRAM z wektora RFC 7677, operacje katalogu."""

import base64
import hashlib
import hmac
import socket
import struct
import threading

import pytest
from deployra_backend.services import dbbrowse, pgwire


def msg(kind, body=b""):
    return kind + struct.pack("!I", len(body) + 4) + body


def cstr(*parts):
    return b"".join(p.encode() + b"\0" for p in parts)


def described(*columns):
    return msg(b"T", struct.pack("!H", len(columns)) + b"".join(cstr(name) + struct.pack("!IHIhiH", 0, 0, oid, -1, -1, 0) for name, oid in columns))


def data_row(*values):
    return msg(b"D", struct.pack("!H", len(values)) + b"".join(struct.pack("!i", -1) if v is None else struct.pack("!I", len(v)) + v for v in values))


def error(code, text):
    return msg(b"E", b"SERROR\0" + f"C{code}\0M{text}\0".encode() + b"\0")


READY = msg(b"Z", b"I")


class FakeServer:
    """Jedno połączenie na raz; `answers`: funkcja tekst zapytania → bajty odpowiedzi (bez ReadyForQuery)."""

    def __init__(self, auth="scram", password="pencil", answers=None):
        self.auth, self.password, self.answers, self.queries, self.params = auth, password, answers or (lambda sql: msg(b"C", b"SET\0")), [], {}
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                try:
                    self._talk(conn, conn.makefile("rb"))
                except (OSError, struct.error, ValueError):
                    pass

    def _read(self, stream):
        kind = stream.read(1)
        return kind, stream.read(struct.unpack("!I", stream.read(4))[0] - 4)

    def _talk(self, conn, stream):
        size = struct.unpack("!I", stream.read(4))[0]
        items = stream.read(size - 4)[4:].split(b"\0")
        self.params = {items[i].decode(): items[i + 1].decode() for i in range(0, len(items) - 2, 2)}
        if not self._login(conn, stream):
            conn.sendall(error("28P01", "password authentication failed"))
            return
        conn.sendall(msg(b"R", struct.pack("!I", 0)) + msg(b"S", cstr("server_version", "17.2")) + msg(b"K", b"\0" * 8) + READY)
        while True:
            kind, body = self._read(stream)
            if kind == b"X" or not kind:
                return
            if kind == b"Q":
                sql = body[:-1].decode()
                self.queries.append(sql)
                conn.sendall(self.answers(sql) + READY)

    def _login(self, conn, stream):
        if self.auth == "trust":
            return True
        if self.auth == "plain":
            conn.sendall(msg(b"R", struct.pack("!I", 3)))
            return self._read(stream)[1] == cstr(self.password)
        if self.auth == "md5":
            conn.sendall(msg(b"R", struct.pack("!I", 5) + b"solk"))
            inner = hashlib.md5((self.password + self.params["user"]).encode()).hexdigest().encode()
            return self._read(stream)[1] == b"md5" + hashlib.md5(inner + b"solk").hexdigest().encode() + b"\0"
        conn.sendall(msg(b"R", struct.pack("!I", 10) + cstr("SCRAM-SHA-256-PLUS", "SCRAM-SHA-256") + b"\0"))
        first = self._read(stream)[1].split(b"\0", 1)[1][4:].decode()
        assert first.startswith("n,,")
        bare, nonce, salt = first[3:], first.split("r=")[1] + "serwer", b"0123456789abcdef"
        server_first = f"r={nonce},s={base64.b64encode(salt).decode()},i=4096"
        conn.sendall(msg(b"R", struct.pack("!I", 11) + server_first.encode()))
        final = self._read(stream)[1].decode()
        without, proof = final.rsplit(",p=", 1)
        salted = hashlib.pbkdf2_hmac("sha256", self.password.encode(), salt, 4096)
        stored = hashlib.sha256(hmac.digest(salted, b"Client Key", "sha256")).digest()
        text = f"{bare},{server_first},{without}".encode()
        client_key = bytes(a ^ b for a, b in zip(base64.b64decode(proof), hmac.digest(stored, text, "sha256")))
        if hashlib.sha256(client_key).digest() != stored:
            return False
        signature = base64.b64encode(hmac.digest(hmac.digest(salted, b"Server Key", "sha256"), text, "sha256"))
        conn.sendall(msg(b"R", struct.pack("!I", 12) + b"v=" + (b"AAAA" if self.auth == "impostor" else signature)))
        return True


@pytest.fixture
def server():
    made = []

    def start(**kwargs):
        made.append(FakeServer(**kwargs))
        return made[-1]

    yield start
    for one in made:
        one.sock.close()


def connect(server, password="pencil"):
    return pgwire.Connection("127.0.0.1", server.port, "ada", password, "sklep", None, 5, 5)


def test_scram_matches_the_rfc_example():
    final, signature = pgwire.scram_client("pencil", "n=user,r=rOprNGfwEbeRWgbNEkqO",
                                           "r=rOprNGfwEbeRWgbNEkqO%hvYDpWUa2RaTCAfuxFIlj)hNlF$k0,s=W22ZaJ0SNY7soEsUEjb6gQ==,i=4096")  # fmt: skip
    assert final == "c=biws,r=rOprNGfwEbeRWgbNEkqO%hvYDpWUa2RaTCAfuxFIlj)hNlF$k0,p=dHzbZapWIk4jUhN+Ute9ytag9zjfMHgsqmmiz7AndVQ="
    assert signature == "6rriTRBi23WpRR/wtup+mMhUZUn/dB5nLTJRsjl95G4="


@pytest.mark.parametrize("auth", ["scram", "md5", "plain", "trust"])
def test_login(server, auth):
    fake = server(auth=auth)
    conn = connect(fake)
    assert fake.params["user"] == "ada" and fake.params["database"] == "sklep"
    conn.close()
    if auth != "trust":
        with pytest.raises(pgwire.PgError) as caught:
            connect(fake, "zle")
        assert caught.value.code == "28P01"


def test_server_that_does_not_know_the_password_is_refused(server):
    with pytest.raises(pgwire.PgError, match="signature"):
        connect(server(auth="impostor"))


def test_other_service_on_the_port_is_reported(server):
    listener = socket.create_server(("127.0.0.1", 0))

    def greet():
        conn, _ = listener.accept()
        conn.recv(1000)  # bez tego zamknięcie zrywa połączenie, zanim klient przeczyta odpowiedź
        conn.sendall(b"J\0\0\0\x0a8.0.36\0 to jest MySQL, nie PostgreSQL")
        conn.close()

    threading.Thread(target=greet, daemon=True).start()
    with pytest.raises(pgwire.PgError):
        pgwire.Connection("127.0.0.1", listener.getsockname()[1], "a", "b", "c", None, 5, 5)
    listener.close()


def test_values_and_several_statements(server):
    def answers(sql):
        first = described(("id", 23), ("ok", 16), ("plik", 17), ("nazwa", 25)) + data_row(b"7", b"t", b"\\x89504e47", "zażółć".encode()) + data_row(b"8", b"f", None, None)
        return first + msg(b"C", b"SELECT 2\0") + msg(b"C", b"UPDATE 5\0") + msg(b"I")

    cur = connect(server(answers=answers)).cursor()
    cur.execute("…")
    assert [d[0] for d in cur.description] == ["id", "ok", "plik", "nazwa"]
    assert cur.fetchmany(1) == [(7, True, b"\x89PNG", "zażółć")]  # reszta wierszy do pominięcia przez nextset
    assert cur.nextset() and cur.description is None and cur.rowcount == 5
    assert not cur.nextset()
    cur.execute("jeszcze raz")
    assert len(cur.fetchall()) == 2


def test_error_leaves_the_connection_usable(server):
    conn = connect(server(answers=lambda sql: error("42P01", 'relation "x" does not exist') if "x" in sql else msg(b"C", b"SELECT 0\0")))
    cur = conn.cursor()
    with pytest.raises(pgwire.PgError, match="42P01"):
        cur.execute("SELECT * FROM x")
    cur.execute("SELECT 1")
    cur.close()


@pytest.mark.parametrize("value, literal", [("o'k", "'o''k'"), ("a\\'b", " E'a\\\\''b'"), (5, "5"), (None, "NULL"), (True, "TRUE"), ("a\0b", "'ab'")])
def test_literals(value, literal):
    assert pgwire.quote(value) == literal


def test_parameters_cannot_break_out(server):
    fake = server()
    connect(fake).cursor().execute("SELECT %s, '100%%'", ("'; DROP TABLE x; --",))
    assert fake.queries == ["SELECT '''; DROP TABLE x; --', '100%'"]


# --- przeglądarka ---------------------------------------------------------------------------------------------


def catalog(sql):
    if "FROM pg_database" in sql:
        rows = [(b"postgres", b"7000000", b"f"), (b"sklep", b"9000000", b"t")]
        return described(("a", 19), ("b", 20), ("c", 16)) + b"".join(data_row(*r) for r in rows) + msg(b"C", b"SELECT 2\0")
    if "pg_total_relation_size" in sql:
        rows = [(b"public", b"zamowienia", b"r", b"120", b"8192", b"Zakupy"), (b"cms", b"wpisy", b"v", b"-1", b"0", None)]
        return described(("n", 19), ("r", 19), ("k", 25), ("c", 20), ("s", 20), ("d", 25)) + b"".join(data_row(*r) for r in rows) + msg(b"C", b"SELECT 2\0")
    if "relkind::text FROM pg_class" in sql:
        if "'nie_ma'" in sql:
            return described(("o", 26)) + msg(b"C", b"SELECT 0\0")
        return described(("o", 26), ("n", 19), ("r", 19), ("k", 25)) + data_row(b"501", b"public", b"zamowienia", b"r") + msg(b"C", b"SELECT 1\0")
    if "FROM pg_attribute" in sql:
        rows = [(b"id", b"integer", b"t", None, b"d", None, b"P"), (b"100% \"x\"", b"text", b"f", b"'a'::text", b"", b"opis", None)]
        return described(*[(c, 25) for c in "ab"], ("nn", 16), *[(c, 25) for c in "cdef"]) + b"".join(data_row(*r) for r in rows) + msg(b"C", b"SELECT 2\0")
    if "count(*)" in sql.lower():
        return described(("n", 20)) + data_row(b"2") + msg(b"C", b"SELECT 1\0")
    if "reltuples::bigint FROM pg_class WHERE" in sql:
        return described(("n", 20)) + data_row(b"-1") + msg(b"C", b"SELECT 1\0")
    if "server_version" in sql:
        return described(("v", 25), ("u", 19)) + data_row(b"17.2", b"ada") + msg(b"C", b"SELECT 1\0")
    if " LIMIT 50 " in sql:
        return described(("id", 23), ("x", 25)) + data_row(b"1", b"tekst") + msg(b"C", b"SELECT 1\0")
    return msg(b"C", b"SET\0")


def target(server, **more):
    return dbbrowse.Target(host="127.0.0.1", port=server.port, user="ada", password="pencil", database="sklep", engine="postgres", **more)


def test_browsing(server, ctx):
    fake = server(answers=catalog)
    with dbbrowse.open_session(ctx, target(fake), viewed="sklep") as session:
        over = session.overview()
        assert over["dialect"] == "postgres" and over["version"] == "PostgreSQL 17.2" and over["default_db"] == "sklep"
        assert [(d["name"], d["tables"], d["system"]) for d in over["databases"]] == [("postgres", None, True), ("sklep", 2, False)]
        assert [(x["name"], x["view"], x["rows"]) for x in session.tables("sklep")] == [("zamowienia", False, 120), ("cms.wpisy", True, None)]
        page = session.rows("sklep", "zamowienia", order='100% "x"', desc=True, column='100% "x"', search="50%'")
        assert page["primary"] == ["id"] and page["rows"] == [[1, "tekst"]] and page["total"] == 2
        column = '"100% ""x"""'
        assert fake.queries[-1] == (f'SELECT "id", {column} FROM "public"."zamowienia" WHERE CAST({column} AS TEXT) ILIKE \'%50!%\'\'%\' ESCAPE \'!\' '
                                    f"ORDER BY {column} DESC LIMIT 50 OFFSET 0")  # fmt: skip
        with pytest.raises(dbbrowse.DbError, match="nie_ma"):
            session.structure("sklep", "nie_ma")
    assert any(q.startswith("SET statement_timeout") for q in fake.queries)


def test_connects_to_the_viewed_database(server, ctx):
    fake = server(answers=catalog)
    with dbbrowse.open_session(ctx, target(fake), viewed="inna"):
        assert fake.params["database"] == "inna"


def test_console_says_when_everything_was_rolled_back(server, ctx):
    fake = server(answers=lambda sql: msg(b"C", b"SET\0") if sql.startswith("SET") else msg(b"C", b"INSERT 0 3\0") + error("42601", "syntax error"))
    with dbbrowse.open_session(ctx, target(fake), multi=True) as session:
        out = session.query("INSERT …; blad")
        assert out["results"][0]["affected"] == 3 and "42601" in out["error"] and "transakcj" in out["error"]
        assert "transakcj" not in session.query("INSERT …; COMMIT; blad")["error"]


@pytest.mark.parametrize("image, env, engine", [
    ("postgres:17-alpine", {}, "postgres"), ("bitnami/postgresql:16", {}, "postgres"), ("registry.example.com:5000/postgis/postgis", {}, "postgres"),
    ("pgvector/pgvector:pg17", {}, "postgres"), ("mariadb:11", {}, "mysql"), ("moja/baza:1", {"POSTGRES_USER": "a"}, "postgres"),
    ("moja/baza:1", {"MYSQL_USER": "a"}, "mysql"), ("prodrigestivill/postgres-backup-local", {}, "postgres"),
])  # fmt: skip
def test_engine_of_a_container(image, env, engine):
    info = {"Config": {"Image": image, "Env": [f"{k}={v}" for k, v in env.items()]}}
    assert dbbrowse.container_engine(info) == engine


def test_postgres_container_login():
    login = lambda **env: dbbrowse.container_login(env, None, "postgres")  # noqa: E731
    assert login(POSTGRES_PASSWORD="x") == ("postgres", "x") and login(POSTGRES_USER="ada", POSTGRES_PASSWORD="y") == ("ada", "y")
    assert login(POSTGRESQL_USERNAME="u", POSTGRESQL_PASSWORD="z", POSTGRESQL_POSTGRES_PASSWORD="adm") == ("postgres", "adm")
    assert dbbrowse.container_database({"POSTGRES_USER": "ada"}, "postgres") == "ada"
    info = {"Config": {"Env": []}, "NetworkSettings": {"Networks": {"deployra": {"IPAddress": "172.30.0.7"}}}}
    assert dbbrowse.container_addresses(info, engine="postgres") == [("172.30.0.7", 5432)]
