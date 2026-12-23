"""MongoDB w przeglądarce baz: BSON, protokół na prawdziwym gnieździe (atrapa serwera), konsola i podgląd kolekcji."""

import base64
import datetime as dt
import hashlib
import hmac
import re
import socket
import struct
import threading
import uuid
from decimal import Decimal

import pytest
from deployra_backend.services import dbbrowse, mongobrowse, mongowire
from deployra_backend.services.mongowire import Int64, MongoError, ObjectId, Regex, Timestamp

OID = ObjectId("65a1b2c3d4e5f60718293a4b")
DAY = dt.datetime(2026, 3, 4, 5, 6, 7, 890000, tzinfo=dt.timezone.utc)

# --- BSON ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("document, raw", [  # przykłady ze specyfikacji bsonspec.org
    ({"hello": "world"}, b"\x16\x00\x00\x00\x02hello\x00\x06\x00\x00\x00world\x00\x00"),
    ({"BSON": ["awesome", 5.05, 1986]},
     b"\x31\x00\x00\x00\x04BSON\x00\x26\x00\x00\x00\x020\x00\x08\x00\x00\x00awesome\x00\x011\x00\x33\x33\x33\x33\x33\x33\x14\x40\x102\x00\xc2\x07\x00\x00\x00\x00"),
])  # fmt: skip
def test_bson_matches_the_specification(document, raw):
    assert mongowire.encode(document) == raw and mongowire.decode(raw) == document


def test_bson_keeps_every_type():
    document = {"_id": OID, "a": 1, "b": 2**40, "c": -1.5, "d": None, "e": True, "f": {"g": [1, {"h": "ą"}]}, "i": DAY, "j": b"\0\1", "k": uuid.UUID(int=7),
                "l": Regex("^a", "i"), "m": Timestamp(5, 6), "n": Decimal("-12.340"), "o": mongowire.MIN_KEY, "p": Decimal("1E+6000"), "r": mongowire.Code("x")}  # fmt: skip
    assert mongowire.decode(mongowire.encode(document)) == document
    assert mongowire.encode({"a": Int64(1)})[4:5] == b"\x12" and mongowire.encode({"a": 1})[4:5] == b"\x10"
    # Decimal128: wzorzec z testów specyfikacji (0.1 i nieskończoność)
    assert mongowire._decimal_bytes(Decimal("0.1")).hex() == "01000000000000000000000000003e30"
    assert mongowire._decimal(bytes.fromhex("00000000000000000000000000000078")) == Decimal("Infinity")
    assert mongowire._decimal_bytes(Decimal("NaN")).hex() == "0000000000000000000000000000007c"
    for bad in ({"a": 2**70}, {"a\0b": 1}, {"a": Decimal("1" * 40)}, {"a": object()}):
        with pytest.raises(MongoError):
            mongowire.encode(bad)
    deep = {}
    for _ in range(200):
        deep = {"a": deep}
    with pytest.raises(MongoError):
        mongowire.encode(deep)


# --- atrapa serwera -------------------------------------------------------------------------------------


class FakeMongo:
    """Jedno połączenie na raz: logowanie SCRAM i bardzo prosta baza w pamięci."""

    def __init__(self, user="ada", password="pencil", source="admin", mechanism="SCRAM-SHA-256", batch=101, old=False, impostor=False):
        self.user, self.password, self.source, self.mechanism, self.batch, self.old, self.impostor = user, password, source, mechanism, batch, old, impostor
        self.commands, self.cursors, self.data = [], {}, {"sklep": {"klienci": [], "puste": []}, "admin": {"system.users": []}}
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
                except (OSError, struct.error):
                    pass

    def _talk(self, conn, stream):
        self.logged = not self.user
        while True:
            size, number, _, opcode = struct.unpack("<iiii", stream.read(16))
            body = stream.read(size - 16)
            assert opcode == 2013 and body[:5] == b"\0" * 5
            command = mongowire.decode(body, 5)
            db = command.pop("$db")
            name = next(iter(command))
            self.commands.append((db, command))
            reply = self._answer(db, name, command)
            raw = b"\0" * 5 + mongowire.encode(reply)
            conn.sendall(struct.pack("<iiii", len(raw) + 16, 1, number, 2013) + raw)

    def _answer(self, db, name, command):
        fail = lambda code, text: {"ok": 0.0, "errmsg": text, "code": code}  # noqa: E731
        if name in ("hello", "isMaster"):
            if self.old and name == "hello":
                return fail(59, "no such command: 'hello'")
            known = command.get("saslSupportedMechs") == f"{self.source}.{self.user}"
            return {"ok": 1.0, "maxWireVersion": 21, **({"saslSupportedMechs": [self.mechanism]} if known else {})}
        if name in ("saslStart", "saslContinue"):
            return self._login(db, name, command) or fail(18, "Authentication failed.")
        if not self.logged:
            return fail(13, f"Command {name} requires authentication")
        handler = getattr(self, f"_{name}", None)
        return handler(db, command) if handler else fail(59, f"no such command: '{name}'")

    def _login(self, db, name, command):
        digest = "sha256" if self.mechanism.endswith("256") else "sha1"
        payload = command["payload"].decode()
        if name == "saslStart":
            if db != self.source or command["mechanism"] != self.mechanism or not payload.startswith(f"n,,n={self.user},"):
                return None
            self.first = f"r={payload.split('r=')[1]}serwer,s={base64.b64encode(b'0123456789abcdef').decode()},i=4096"
            self.bare = payload[3:]
            return {"ok": 1.0, "conversationId": 1, "done": False, "payload": self.first.encode()}
        if not payload:
            return {"ok": 1.0, "conversationId": 1, "done": True, "payload": b""}
        without, proof = payload.rsplit(",p=", 1)
        secret = self.password if digest == "sha256" else hashlib.md5(f"{self.user}:mongo:{self.password}".encode()).hexdigest()
        salted = hashlib.pbkdf2_hmac(digest, secret.encode(), b"0123456789abcdef", 4096)
        stored = hashlib.new(digest, hmac.digest(salted, b"Client Key", digest)).digest()
        text = f"{self.bare},{self.first},{without}".encode()
        key = bytes(a ^ b for a, b in zip(base64.b64decode(proof), hmac.digest(stored, text, digest)))
        if hashlib.new(digest, key).digest() != stored:
            return None
        self.logged = True
        signature = base64.b64encode(hmac.digest(hmac.digest(salted, b"Server Key", digest), text, digest))
        return {"ok": 1.0, "conversationId": 1, "done": digest == "sha256", "payload": b"v=" + (b"AAAA" if self.impostor else signature)}

    # polecenia
    def _cursor(self, db, table, items):
        rest = items[self.batch :]
        number = len(self.cursors) + 1 if rest else 0
        if rest:
            self.cursors[number] = rest
        return {"ok": 1.0, "cursor": {"id": Int64(number), "ns": f"{db}.{table}", "firstBatch": items[: self.batch]}}

    def _getMore(self, db, command):
        number = command["getMore"]
        items = self.cursors.pop(number)
        size = command["batchSize"]
        if items[size:]:
            self.cursors[number] = items[size:]
        return {"ok": 1.0, "cursor": {"id": Int64(number if items[size:] else 0), "ns": f"{db}.{command['collection']}", "nextBatch": items[:size]}}

    def _killCursors(self, db, command):
        for number in command["cursors"]:
            self.cursors.pop(number, None)
        return {"ok": 1.0}

    def _buildInfo(self, db, command):
        return {"ok": 1.0, "version": "8.0.4"}

    def _connectionStatus(self, db, command):
        return {"ok": 1.0, "authInfo": {"authenticatedUsers": [{"user": self.user, "db": self.source}] if self.user else []}}

    def _listDatabases(self, db, command):
        return {"ok": 1.0, "databases": [{"name": name, "sizeOnDisk": 4096.0, "empty": False} for name in self.data]}

    def _listCollections(self, db, command):
        wanted = (command.get("filter") or {}).get("name")
        items = [{"name": name, "type": "collection", "options": {"capped": True} if name == "klienci" else {}} for name in self.data.get(db, {}) if wanted in (None, name)]
        return self._cursor(db, "$cmd.listCollections", items)

    def _collStats(self, db, command):
        return {"ok": 1.0, "count": len(self.data[db][command["collStats"]]), "storageSize": 8192, "totalIndexSize": 4096}

    def _listIndexes(self, db, command):
        return self._cursor(db, command["listIndexes"], [{"v": 2, "key": {"_id": 1}, "name": "_id_"}, {"v": 2, "key": {"email": 1}, "name": "email_1", "unique": True},
                                                         {"v": 2, "key": {"miasto": 1, "wiek": -1}, "name": "miasto_1_wiek_-1"}])  # fmt: skip

    def _match(self, item, where):
        for key, wanted in where.items():
            if key == "$or":
                if not any(self._match(item, option) for option in wanted):
                    return False
            elif key == "$expr":
                rule = wanted["$regexMatch"]
                value = item.get(rule["input"]["$convert"]["input"][1:])
                text = "" if value is None or isinstance(value, (dict, list)) else str(mongobrowse.flat(value))
                if not re.search(rule["regex"], text, re.I):
                    return False
            elif isinstance(wanted, Regex):
                if not isinstance(item.get(key), str) or not re.search(wanted.pattern, item[key], re.I if "i" in wanted.options else 0):
                    return False
            elif isinstance(wanted, dict) and "$gt" in wanted:
                if not (item.get(key) or 0) > wanted["$gt"]:
                    return False
            elif item.get(key) != wanted:
                return False
        return True

    def _found(self, db, table, where):
        return [item for item in self.data.get(db, {}).get(table, []) if self._match(item, where or {})]

    def _find(self, db, command):
        items = self._found(db, command["find"], command.get("filter"))
        for key, way in (command.get("sort") or {}).items():
            items = sorted(items, key=lambda d: (d.get(key) is None, d.get(key)), reverse=way == -1)
        items = items[command.get("skip", 0) :]
        return self._cursor(db, command["find"], items[: command["limit"]] if command.get("limit") else items)

    def _count(self, db, command):
        count = len(self._found(db, command["count"], command.get("query"))) - command.get("skip", 0)
        return {"ok": 1.0, "n": min(count, command["limit"]) if command.get("limit") else count}

    def _aggregate(self, db, command):
        items = self._found(db, command["aggregate"], {})
        if command["pipeline"][-1:] == [{"$count": "n"}]:
            items = [{"n": len(items)}]
        return self._cursor(db, command["aggregate"], items)

    def _distinct(self, db, command):
        return {"ok": 1.0, "values": sorted({d[command["key"]] for d in self._found(db, command["distinct"], command["query"]) if command["key"] in d})}

    def _insert(self, db, command):
        table = self.data.setdefault(db, {}).setdefault(command["insert"], [])
        for index, item in enumerate(command["documents"]):
            if any(d["_id"] == item["_id"] for d in table):
                return {"ok": 1.0, "n": index, "writeErrors": [{"index": index, "code": 11000, "errmsg": "E11000 duplicate key error"}]}
            table.append(item)
        return {"ok": 1.0, "n": len(command["documents"])}

    def _update(self, db, command):
        rule, changed = command["updates"][0], 0
        for item in self._found(db, command["update"], rule["q"])[: None if rule["multi"] else 1]:
            item.update(rule["u"]["$set"])
            changed += 1
        return {"ok": 1.0, "n": changed, "nModified": changed}

    def _delete(self, db, command):
        rule = command["deletes"][0]
        gone = self._found(db, command["delete"], rule["q"])[: rule["limit"] or None]
        self.data[db][command["delete"]] = [d for d in self.data[db][command["delete"]] if d not in gone]
        return {"ok": 1.0, "n": len(gone)}

    def _drop(self, db, command):
        if not self.data.get(db, {}).pop(command["drop"], None):
            return {"ok": 0.0, "errmsg": "ns not found", "code": 26}
        return {"ok": 1.0, "ns": f"{db}.{command['drop']}"}

    def _createUser(self, db, command):
        return {"ok": 1.0}

    def _createIndexes(self, db, command):
        return {"ok": 1.0, "numIndexesBefore": 1, "numIndexesAfter": 2}


@pytest.fixture
def server():
    made = []

    def start(**kwargs):
        made.append(FakeMongo(**kwargs))
        return made[-1]

    yield start
    for one in made:
        one.sock.close()


def connect(server, password="pencil", sources=("admin",), user="ada"):
    return mongowire.Connection("127.0.0.1", server.port, user, password, sources, None, 5, 5)


@pytest.fixture
def shop(server):
    fake = server(batch=3)
    fake.data["sklep"]["klienci"] = [
        {"_id": ObjectId(f"{i:024x}"), "imie": name, "wiek": 20 + i, "adres": {"miasto": "Łódź"}, **({"email": f"{i}@example.com"} if i % 2 else {})}
        for i, name in enumerate(("Ala", "Bartek", "Celina", "Daria", "Edek", "Franek", "Gosia"))
    ]
    conn = connect(fake)
    yield fake, mongobrowse.MongoBrowser(conn, default_db="sklep")
    conn.close()


# --- logowanie --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("options", [{}, {"mechanism": "SCRAM-SHA-1"}, {"old": True}, {"source": "sklep"}, {"user": "a=b,c"}])
def test_login(server, options):
    if "user" in options:  # znaki sterujące SCRAM w nazwie konta
        fake = server()
        fake.user = "a=3Db=2Cc"
        with pytest.raises(MongoError):  # atrapa nie zna takiego konta w saslSupportedMechs, ale dostaje poprawnie zapisaną nazwę
            connect(fake, "zle", user="a=b,c")
        assert any(c.get("payload", b"").startswith(b"n,,n=a=3Db=2Cc,r=") for _, c in fake.commands)
        return
    fake = server(**options)
    conn = connect(fake, sources=("admin", "sklep"))
    assert conn.command("admin", {"buildInfo": 1})["version"] == "8.0.4"
    conn.close()
    with pytest.raises(MongoError) as caught:
        connect(fake, "zle", sources=("admin", "sklep"))
    assert caught.value.code == 18 and "zle" not in str(caught.value) and caught.value.code in dbbrowse.REFUSED


def test_replica_member_answers_reads(server, monkeypatch):
    fake = server()
    answer = FakeMongo._answer
    monkeypatch.setattr(FakeMongo, "_answer", lambda self, db, name, command: {**answer(self, db, name, command), **({"setName": "rs0"} if name == "hello" else {})})
    connect(fake).command("admin", {"buildInfo": 1})
    assert fake.commands[-1] == ("admin", {"buildInfo": 1, "$readPreference": {"mode": "primaryPreferred"}})


def test_server_without_login_and_impostor(server):
    conn = connect(server(user=""), user="")
    assert conn.command("admin", {"buildInfo": 1})
    conn.close()
    with pytest.raises(MongoError, match="signature"):
        connect(server(impostor=True))


def test_other_server_is_recognised():
    listener = socket.create_server(("127.0.0.1", 0))

    def answer():
        conn, _ = listener.accept()
        with conn:
            conn.recv(1000)
            conn.sendall(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n")

    threading.Thread(target=answer, daemon=True).start()
    with pytest.raises(MongoError, match="not a MongoDB"):
        mongowire.Connection("127.0.0.1", listener.getsockname()[1], "a", "b", ("admin",), None, 5, 5)
    listener.close()


def test_cursor_is_read_in_parts_and_closed(shop):
    fake, browser = shop
    assert len(list(browser.conn.documents("sklep", {"find": "klienci"}, 100))) == 7 and not fake.cursors
    assert len(list(browser.conn.documents("sklep", {"find": "klienci"}, 4))) == 4 and not fake.cursors
    assert any("killCursors" in command for _, command in fake.commands)


# --- podgląd ----------------------------------------------------------------------------------------------


def test_overview_and_collections(shop):
    _, browser = shop
    overview = browser.overview()
    assert overview["version"] == "MongoDB 8.0.4" and overview["user"] == "ada@admin" and overview["dialect"] == "mongodb"
    assert [(d["name"], d["tables"], d["system"]) for d in overview["databases"]] == [("admin", 0, True), ("sklep", 2, False)]
    browser.default_db = "nowa"
    assert {"name": "nowa", "tables": 0, "size": 0, "system": False} in browser.databases()  # bez dokumentów serwer jej nie wymienia
    tables = {t["name"]: t for t in browser.tables("sklep")}
    assert tables["klienci"]["rows"] == 7 and tables["klienci"]["size"] == 12288 and tables["puste"]["rows"] == 0


def test_rows_become_a_table(shop):
    _, browser = shop
    page = browser.rows("sklep", "klienci", page=1, per_page=2, order="wiek", desc=True)
    names = [c["name"] for c in page["columns"]]
    assert names[:4] == ["_id", "imie", "wiek", "adres"] and page["total"] == 7 and page["primary"] == ["_id"]
    row = dict(zip(names, page["rows"][0]))
    assert row["_id"] == f"{6:024x}" and row["imie"] == "Gosia" and row["adres"] == '{"miasto": "Łódź"}'
    columns = {c["name"]: c for c in browser.rows("sklep", "klienci")["columns"]}
    assert columns["_id"]["key"] == "PRI" and columns["email"]["key"] == "UNI" and columns["email"]["null"] and "43" in columns["email"]["extra"]
    assert columns["_id"]["type"] == "objectId" and columns["adres"]["type"] == "object" and not columns["imie"]["null"]
    assert browser.rows("sklep", "puste")["rows"] == []
    with pytest.raises(dbbrowse.DbError, match="nieznana"):
        browser.rows("sklep", "nieznana")


@pytest.mark.parametrize("column, text, found", [
    (None, "bart", ["Bartek"]), (None, "24", ["Edek"]), ("imie", "a", ["Ala", "Bartek", "Celina", "Daria", "Franek", "Gosia"]), ("email", "1@", ["Bartek"]),
    ("_id", f"{3:024x}", ["Daria"]), (None, ".*", []),
])  # fmt: skip
def test_search_also_matches_numbers_and_ids(shop, column, text, found):
    _, browser = shop
    page = browser.rows("sklep", "klienci", column=column, search=text)
    index = [c["name"] for c in page["columns"]].index("imie")
    assert [row[index] for row in page["rows"]] == found and page["total"] == len(found)


def test_structure(shop):
    _, browser = shop
    structure = browser.structure("sklep", "klienci")
    assert [c["name"] for c in structure["columns"]] == ["_id", "imie", "wiek", "adres", "email"]
    assert structure["indexes"][0] == {"name": "PRIMARY", "unique": True, "type": "BTREE", "columns": ["_id"]}
    assert structure["indexes"][2]["columns"] == ["miasto", "wiek (-1)"] and structure["create"] == 'db.createCollection("klienci", {"capped": true})'
    assert browser.structure("sklep", "puste")["create"] == ""


# --- konsola ------------------------------------------------------------------------------------------------


def test_values_are_read_like_in_mongosh():
    text = r"""{ _id: ObjectId("65a1b2c3d4e5f60718293a4b"), 'a b': 'it\'s', "c": [1, -2.5, 1e3, 0x10,], d: new Date("2026-03-04T05:06:07.890Z"), // uwaga
        e: ISODate("2026-03-04"), f: NumberLong("5"), g: NumberDecimal("1.50"), h: /^a\/b[/]/i, i: null, j: true, k: UUID("00000000-0000-0000-0000-000000000007"),
        /* tak */ $l: {$oid: "65a1b2c3d4e5f60718293a4b"}, m: {"$date": {"$numberLong": "0"}}, n: "\u0105\n", 5: undefined, }"""
    value = mongobrowse.Parser(text).value()
    assert value["_id"] == OID == value["$l"] and value["a b"] == "it's" and value["c"] == [1, -2.5, 1000.0, 16] and value["d"] == DAY
    assert value["e"].isoformat() == "2026-03-04T00:00:00+00:00" and value["f"] == Int64(5) and value["g"] == Decimal("1.50") and value["h"] == Regex("^a/b[/]", "i")
    assert value["i"] is None and value["j"] is True and value["k"] == uuid.UUID(int=7) and value["m"] == mongowire.EPOCH and value["n"] == "ą\n" and value["5"] is None
    shown = mongobrowse.show(value)
    assert mongobrowse.show(mongobrowse.Parser(shown).value()) == shown  # to, co pokazujemy, da się wkleić z powrotem


@pytest.mark.parametrize("text", [
    "var a = 1", "for (;;) {}", "db", "db.users", "db.users.find({a: b})", "db.users.find({a: 1)", "db.users.find({a: 'x})", "show wszystko", "db.x.insertOne({_id: ObjectId('zle')})",
    "db.x.find(function () {})", "SELECT * FROM x", "db.x.insertOne({a: " + "[" * 300, "db.x.find({d: ISODate('kiedyś')})",
])  # fmt: skip
def test_unreadable_commands_change_nothing(shop, text):
    fake, browser = shop
    result = browser.query("db.klienci.deleteMany({})\n" + text)
    assert "2" in result["error"] and not result["results"] and len(fake.data["sklep"]["klienci"]) == 7


def run(browser, text, **more):
    result = browser.query(text, **more)
    assert not result["error"], result["error"]
    return result["results"]


def test_console_reads(shop):
    fake, browser = shop
    dbs, tables, found, chosen, count, names = run(browser, """
        show dbs; show collections
        db.klienci.find({wiek: {$gt: 23}}, {imie: 1})
          .sort({wiek: -1})
          .limit(2);
        db.getSiblingDB("sklep").getCollection("klienci").findOne({imie: "Ala"})
        db.klienci.find({wiek: {$gt: 23}}).count()
        db.klienci.distinct("imie", {wiek: {$gt: 24}})""")  # fmt: skip
    assert dbs["columns"] == ["name", "size", "collections"] and tables["rows"] == [["klienci"], ["puste"]]
    assert [row[1] for row in found["rows"]] == ["Gosia", "Franek"] and not found["truncated"]
    assert next(c for _, c in fake.commands if c.get("find") and c.get("projection"))["projection"] == {"imie": 1}
    assert chosen["rows"][0][1] == "Ala" and count["rows"] == [[3]] and names["rows"] == [["Franek"], ["Gosia"]]
    big = run(browser, "db.klienci.find()\ndb.klienci.aggregate([{$match: {}}])", max_rows=2)
    assert all(r["truncated"] and r["total"] == 7 and len(r["rows"]) == 2 for r in big) and not fake.cursors
    assert run(browser, "use nowa\nshow collections")[1]["rows"] == []
    assert run(browser, "{listDatabases: 1}")[0]["columns"] == ["databases"] and run(browser, 'db.adminCommand("buildInfo")')[0]["rows"] == [["8.0.4"]]


def test_console_writes(shop):
    fake, browser = shop
    one, many, changed, gone, index = run(browser, """
        db.puste.insertOne({nazwa: "x"})
        db.puste.insertMany([{_id: 1}, {_id: 2}])
        db.klienci.updateMany({wiek: {$gt: 23}}, {$set: {vip: true}})
        db.klienci.deleteOne({imie: "Ala"})
        db.klienci.createIndex({miasto: 1, wiek: -1}, {unique: true})""")  # fmt: skip
    assert (one["affected"], many["affected"], changed["affected"], gone["affected"]) == (1, 2, 3, 1) and index["rows"] == [["miasto_1_wiek_-1"]]
    assert isinstance(fake.data["sklep"]["puste"][0]["_id"], ObjectId) and len(fake.data["sklep"]["klienci"]) == 6
    result = browser.query("db.puste.insertOne({_id: 1})\ndb.puste.drop()")
    assert "11000" in result["error"] and "puste" in fake.data["sklep"]  # po błędzie dalsze polecenia nie ruszają
    assert run(browser, "db.puste.drop()")[0]["rows"] == [["sklep.puste"]]


@pytest.mark.parametrize("text", [
    "db.klienci.deleteMany()", "db.klienci.updateOne({}, {imie: 'x'})", "db.klienci.replaceOne({}, {$set: {a: 1}})", "db.klienci.wymyslona()", "db.wymyslona()",
    "db.klienci.find().forEach()", "db.klienci.insertOne(5)", "db.klienci.findOne().limit(1)", "db.runCommand({})", "db.klienci.__init__()",
])  # fmt: skip
def test_console_refuses(shop, text):
    fake, browser = shop
    assert browser.query(text)["error"] and len(fake.data["sklep"]["klienci"]) == 7


# --- kontener ------------------------------------------------------------------------------------------------


def info(image, *env):
    return {"Config": {"Image": image, "Env": list(env)}}


@pytest.mark.parametrize("image, env, engine", [
    ("mongo:8", (), "mongodb"), ("bitnami/mongodb:7.0", (), "mongodb"), ("mongodb/mongodb-community-server:7.0-ubi8", (), "mongodb"),
    ("percona/percona-server-mongodb:7", (), "mongodb"), ("rejestr.example.com:5000/moje/baza", ("MONGO_INITDB_ROOT_USERNAME=a",), "mongodb"),
    ("mongo-express:1", (), "mysql"), ("postgres:17", (), "postgres"), ("mariadb:11", (), "mysql"),
])  # fmt: skip
def test_container_engine(image, env, engine):
    assert dbbrowse.container_engine(info(image, *env)) == engine


def test_container_login_and_address():
    env = {"MONGO_INITDB_ROOT_USERNAME": "u", "MONGO_INITDB_ROOT_PASSWORD_FILE": "/run/p", "MONGO_INITDB_DATABASE": "sklep"}
    assert dbbrowse.container_login(env, lambda path: "tajne\n" if path == "/run/p" else None, "mongodb") == ("u", "tajne")
    assert dbbrowse.container_login({"MONGODB_ROOT_PASSWORD": "x"}, None, "mongodb") == ("root", "x")
    assert dbbrowse.container_login({}, None, "mongodb") == ("", "") and dbbrowse.container_database(env, "mongodb") == "sklep"
    network = {"NetworkSettings": {"Networks": {"n": {"IPAddress": "172.18.0.5"}}}}
    assert dbbrowse.container_addresses({**info("mongo:8"), **network}, None, "mongodb") == [("172.18.0.5", 27017)]
    assert dbbrowse.container_addresses({**info("bitnami/mongodb", "MONGODB_PORT_NUMBER=27018"), **network}, None, "mongodb") == [("172.18.0.5", 27018)]


def test_api_reaches_the_container(api, ctx, server, monkeypatch):
    fake = server(source="sklep")
    fake.data["sklep"]["klienci"] = [{"_id": 1, "imie": "Ala"}]
    monkeypatch.setattr(ctx.config, "fake_docker", False, raising=False)
    docker = ctx.docker_for("local")
    cid = docker.api.create_container("mongo:8", name="app-db-sklep", environment={"MONGO_INITDB_ROOT_USERNAME": "ada", "MONGO_INITDB_ROOT_PASSWORD": "pencil",
                                                                                "MONGO_INITDB_DATABASE": "sklep"})["Id"]  # fmt: skip
    docker.api.start(cid)
    monkeypatch.setattr(dbbrowse, "container_addresses", lambda *a: [("127.0.0.1", fake.port)])
    body = {"container": "app-db-sklep", "engine": "mongodb"}
    response = api.request("POST", "/api/db/view", json={**body, "db": "sklep", "table": "klienci"})
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["overview"]["default_db"] == "sklep" and data["rows"]["rows"] == [[1, "Ala"]] and "error" not in data
    answer = api.request("POST", "/api/db/query", json={**body, "db": "sklep", "sql": "db.klienci.find()"}).json()
    assert answer["results"][0]["rows"] == [[1, "Ala"]]
    fake.password = "inne"
    refused = api.request("POST", "/api/db/overview", json=body)
    assert refused.status_code == 400 and "Authentication failed" in refused.text and "pencil" not in refused.text
