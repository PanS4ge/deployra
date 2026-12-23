"""MongoDB w przeglądarce baz: te same operacje co dla SQL, tylko tabelą jest kolekcja, a wierszem dokument.

Kolumny to pola dokumentów z oglądanej strony. Konsola przyjmuje polecenia zapisane jak w mongosh, np.
`db.users.find({wiek: {$gt: 18}}).sort({imie: 1}).limit(20)`, ale nie wykonuje JavaScriptu: wartości i nazwy metod
czyta własny parser, więc zmienne, pętle i funkcje kończą się zrozumiałym błędem.
"""

from __future__ import annotations

import base64
import binascii
import datetime as dt
import json
import re
import time
import uuid
from collections.abc import Callable
from decimal import Decimal, InvalidOperation
from typing import Any

from deployra_common.i18n import tr

from . import mongowire
from .dbbrowse import MAX_PER_PAGE, MAX_ROWS, Browser, DbError, cell
from .mongowire import Code, Edge, Int64, MongoError, ObjectId, Regex, Timestamp

SYSTEM = {"admin", "config", "local"}
SAMPLE = 100  # z tylu dokumentów poznajemy pola kolekcji
MAX_COLUMNS = 80
MAX_COUNTED = 60  # w tylu bazach i kolekcjach liczymy zawartość, reszta ma „—”
INSERT_BATCH = 1000


# --- wartości jako tekst ------------------------------------------------------------------------------


def _iso(value: dt.datetime) -> str:
    return value.astimezone(mongowire.UTC).strftime("%Y-%m-%dT%H:%M:%S.") + f"{value.microsecond // 1000:03d}Z"


def show(value: Any) -> str:
    """Wartość zapisana tak, jak przyjmuje ją konsola i mongosh."""
    if isinstance(value, dict):
        return "{" + ", ".join(f"{json.dumps(key, ensure_ascii=False)}: {show(item)}" for key, item in value.items()) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(map(show, value)) + "]"
    if isinstance(value, ObjectId):
        return f'ObjectId("{value.hex}")'
    if isinstance(value, dt.datetime):
        return f'ISODate("{_iso(value)}")'
    if isinstance(value, uuid.UUID):
        return f'UUID("{value}")'
    if isinstance(value, Decimal):
        return f'NumberDecimal("{value}")'
    if isinstance(value, (bytes, bytearray)):
        return f'BinData(0, "{base64.b64encode(value).decode()}")'
    if isinstance(value, Regex):
        return f"/{re.sub(r'(?<!\\)/', r'\/', value.pattern)}/{value.options}"
    if isinstance(value, Timestamp):
        return f"Timestamp({value.time}, {value.inc})"
    if isinstance(value, Int64):
        return f'NumberLong("{value.value}")'
    if isinstance(value, Code):
        return value.code
    if isinstance(value, Edge):
        return f"{value.name}()"
    return json.dumps(value, ensure_ascii=False)


def flat(value: Any) -> Any:
    """Wartość pola do komórki: proste typy zostają, daty i identyfikatory jako sam tekst, a zagnieżdżone jako zapis konsoli."""
    if isinstance(value, ObjectId):
        return value.hex
    if isinstance(value, dt.datetime):
        return _iso(value)
    if isinstance(value, (uuid.UUID, Decimal)):
        return str(value)
    if value is None or isinstance(value, (bool, int, float, str, bytes)):
        return value
    return show(value)


def kind_of(value: Any) -> str:
    names = ((bool, "bool"), (str, "string"), ((int, Int64), "int"), (float, "double"), (dict, "object"), ((list, tuple), "array"), (ObjectId, "objectId"),
             (dt.datetime, "date"), (Decimal, "decimal"), ((bytes, uuid.UUID), "binData"), (Regex, "regex"), (Timestamp, "timestamp"))  # fmt: skip
    return next((name for types, name in names if isinstance(value, types)), "null" if value is None else "other")


# --- konsola: czytanie poleceń ---------------------------------------------------------------------------


class SyntaxProblem(DbError):
    pass


NAME = re.compile(r"[A-Za-z_$][\w$]*")
NUMBER = re.compile(r"[-+]?(0[xX][0-9A-Fa-f]+|(\d+\.?\d*|\.\d+)([eE][-+]?\d+)?)")
SPACE = re.compile(r"(?:\s+|//[^\n]*|/\*.*?\*/)+", re.S)
ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "v": "\v", "0": "\0"}
SHOW = {"dbs", "databases", "collections", "tables", "users"}


def _date(args: list[Any]) -> dt.datetime:
    if not args:
        return dt.datetime.now(mongowire.UTC)
    if isinstance(args[0], (int, float)) and len(args) == 1:
        return mongowire.EPOCH + dt.timedelta(milliseconds=args[0])
    value = dt.datetime.fromisoformat(str(args[0]).strip())
    return value if value.tzinfo else value.replace(tzinfo=mongowire.UTC)


def _object_id(args: list[Any]) -> ObjectId:
    if not args:
        return ObjectId.new()
    if not re.fullmatch(r"[0-9A-Fa-f]{24}", str(args[0])):
        raise ValueError(str(args[0]))
    return ObjectId(str(args[0]).lower())


CONSTRUCTORS: dict[str, Callable[[list[Any]], Any]] = {
    "ObjectId": _object_id, "ISODate": _date, "Date": _date,
    "NumberLong": lambda a: Int64(int(a[0])), "Long": lambda a: Int64(int(a[0])), "NumberInt": lambda a: int(a[0]), "Int32": lambda a: int(a[0]),
    "NumberDecimal": lambda a: Decimal(str(a[0])), "Decimal128": lambda a: Decimal(str(a[0])), "Double": lambda a: float(a[0]),
    "UUID": lambda a: uuid.UUID(str(a[0])) if a else uuid.uuid4(), "BinData": lambda a: base64.b64decode(a[1], validate=True),
    "Timestamp": lambda a: Timestamp(int(a[0]), int(a[1])), "RegExp": lambda a: Regex(str(a[0]), str(a[1]) if len(a) > 1 else ""),
    "MinKey": lambda a: mongowire.MIN_KEY, "MaxKey": lambda a: mongowire.MAX_KEY,
}  # fmt: skip
EXTENDED: dict[str, Callable[[Any], Any]] = {  # zapis z mongoexport: {"$oid": "…"}
    "$oid": lambda v: _object_id([v]), "$date": lambda v: _date([int(v.value) if isinstance(v, Int64) else v]), "$numberLong": lambda v: Int64(int(v)),
    "$numberInt": lambda v: int(v), "$numberDouble": lambda v: float(v), "$numberDecimal": lambda v: Decimal(str(v)), "$uuid": lambda v: uuid.UUID(str(v)),
}  # fmt: skip
WORDS = {"true": True, "false": False, "null": None, "undefined": None, "NaN": float("nan"), "Infinity": float("inf")}


class Parser:
    """Ciąg poleceń: `show …`, `use baza`, `db.….metoda(…)` albo samo `{polecenie: …}`."""

    def __init__(self, text: str) -> None:
        self.text, self.at = text, 0

    def fail(self) -> SyntaxProblem:
        line = self.text.count("\n", 0, self.at) + 1
        near = self.text[self.at : self.at + 30].split("\n")[0].strip()
        return SyntaxProblem(tr("node.db.mongo_syntax", line=line, near=near or "…"))

    def space(self) -> None:
        if found := SPACE.match(self.text, self.at):
            self.at = found.end()

    def peek(self) -> str:
        self.space()
        return self.text[self.at : self.at + 1]

    def take(self, char: str) -> bool:
        if self.peek() != char:
            return False
        self.at += 1
        return True

    def need(self, char: str) -> None:
        if not self.take(char):
            raise self.fail()

    def name(self) -> str:
        self.space()
        found = NAME.match(self.text, self.at)
        if not found:
            raise self.fail()
        self.at = found.end()
        return found.group()

    def statement(self) -> tuple[str, Any] | None:
        while self.take(";"):
            pass
        if not self.peek():
            return None
        if self.peek() == "{":
            return "command", self.value()
        start, word = self.at, self.name()
        if word in ("show", "use"):
            self.space()
            found = re.compile(r"[^\s;]+").match(self.text, self.at)
            if not found or word == "show" and found.group() not in SHOW:
                raise self.fail()
            self.at = found.end()
            return word, found.group().strip("\"'")
        if word != "db":
            self.at = start
            raise self.fail()
        chain: list[tuple[str, Any]] = []
        while True:
            if self.take("."):
                chain.append(("name", self.name()))
            elif self.take("["):
                key = self.value()
                if not isinstance(key, str):
                    raise self.fail()
                chain.append(("name", key))
                self.need("]")
            elif chain and chain[-1][0] == "name" and self.take("("):
                chain.append(("call", self.items(")")))
            else:
                break
        if not chain or chain[-1][0] != "call":
            raise self.fail()
        return "chain", chain

    def items(self, end: str, depth: int = 0) -> list[Any]:
        out: list[Any] = []
        while not self.take(end):
            out.append(self.value(depth))
            if not self.take(","):
                self.need(end)
                break
        return out

    def value(self, depth: int = 0) -> Any:
        if depth > mongowire.MAX_DEPTH:
            raise self.fail()
        char = self.peek()
        if char == "{":
            return self.document(depth + 1)
        if char == "[":
            self.at += 1
            return self.items("]", depth + 1)
        if char and char in "\"'`":
            return self.string()
        if char == "/":
            return self.regex()
        if found := NUMBER.match(self.text, self.at):
            self.at = found.end()
            raw = found.group()
            if re.search(r"[xX]", raw):
                return int(raw, 16)
            return float(raw) if re.search(r"[.eE]", raw) else int(raw)
        start, word = self.at, self.name()
        if word == "new":
            word = self.name()
        if word in WORDS:
            return WORDS[word]
        if word not in CONSTRUCTORS or not self.take("("):
            self.at = start
            raise self.fail()
        return self.convert(CONSTRUCTORS[word], self.items(")", depth + 1), start)

    def convert(self, make: Callable[[Any], Any], given: Any, start: int) -> Any:
        try:
            return make(given)
        except (ValueError, IndexError, TypeError, OverflowError, InvalidOperation, binascii.Error):
            self.at = start
            raise self.fail() from None

    def document(self, depth: int) -> Any:
        start = self.at
        self.need("{")
        out: dict[str, Any] = {}
        while not self.take("}"):
            char = self.peek()
            if char and char in "\"'`":
                key = self.string()
            elif char.isdigit():
                key = NUMBER.match(self.text, self.at).group()  # type: ignore[union-attr]
                self.at += len(key)
            else:
                key = self.name()
            self.need(":")
            out[key] = self.value(depth)
            if not self.take(","):
                self.need("}")
                break
        if len(out) == 1 and (key := next(iter(out))) in EXTENDED:
            return self.convert(EXTENDED[key], out[key], start)
        return out

    def string(self) -> str:
        quote, out, start = self.text[self.at], [], self.at
        self.at += 1
        while self.at < len(self.text):
            char = self.text[self.at]
            self.at += 1
            if char == quote:
                return "".join(out)
            if char == "\n" and quote != "`":
                break
            if char != "\\":
                out.append(char)
                continue
            code = self.text[self.at : self.at + 1]
            self.at += 1
            if code in ("u", "x"):
                size = 4 if code == "u" else 2
                digits = self.text[self.at : self.at + size]
                if not re.fullmatch(rf"[0-9A-Fa-f]{{{size}}}", digits):
                    raise self.fail()
                out.append(chr(int(digits, 16)))
                self.at += size
            elif code != "\n":
                out.append(ESCAPES.get(code, code))
        self.at = start
        raise self.fail()

    def regex(self) -> Regex:
        found = re.compile(r"/((?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\\n\[])+)/([a-z]*)").match(self.text, self.at)
        if not found:
            raise self.fail()
        self.at = found.end()
        return Regex(found.group(1).replace("\\/", "/"), "".join(c for c in found.group(2) if c in "imsxu"))


# --- operacje --------------------------------------------------------------------------------------------


def _columns(documents: list[dict[str, Any]], *more: str | None) -> list[str]:
    seen = dict.fromkeys(key for doc in documents for key in doc)
    names = (["_id"] if "_id" in seen else []) + [key for key in seen if key != "_id"]
    names = names[:MAX_COLUMNS]
    return names + [key for key in more if key and key not in names]


def _index_name(keys: dict[str, Any]) -> str:
    return "_".join(f"{key}_{flat(way)}" for key, way in keys.items())


def _affected(count: Any) -> dict[str, Any]:
    return {"columns": [], "rows": [], "affected": int(count or 0), "truncated": False, "total": None}


def _table(documents: list[dict[str, Any]], max_rows: int, cell_limit: int, total: int | None = None) -> dict[str, Any]:
    names, shown = _columns(documents[:max_rows]), documents[:max_rows]
    return {"columns": names, "rows": [[cell(flat(doc.get(name)), cell_limit) for name in names] for doc in shown], "affected": None,
            "truncated": len(documents) > max_rows, "total": total if len(documents) > max_rows else len(documents)}  # fmt: skip


def _reply(reply: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in reply.items() if key not in ("ok", "$clusterTime", "operationTime", "electionId", "opTime")}


class MongoBrowser(Browser):
    dialect = "mongodb"
    conn: mongowire.Connection

    def _error(self, exc: Exception) -> DbError:
        return exc if isinstance(exc, DbError) else DbError(str(exc) or type(exc).__name__)

    def _ask(self, db: str, command: dict[str, Any]) -> dict[str, Any]:
        try:
            return self.conn.command(db, command)
        except (MongoError, OSError) as exc:
            raise self._error(exc) from exc

    def _documents(self, db: str, command: dict[str, Any], limit: int) -> list[dict[str, Any]]:
        try:
            return list(self.conn.documents(db, command, limit))
        except (MongoError, OSError) as exc:
            raise self._error(exc) from exc

    @property
    def _limit_ms(self) -> int:
        """Przerwane zapytanie nie zostaje na serwerze."""
        return max(1, int(self.conn.timeout) - 2) * 1000

    # --- podgląd ---------------------------------------------------------------------------------------

    def server(self) -> dict[str, Any]:
        version = self._ask("admin", {"buildInfo": 1}).get("version")
        info = self._ask("admin", {"connectionStatus": 1}).get("authInfo") or {}
        users = [f"{u.get('user')}@{u.get('db')}" for u in info.get("authenticatedUsers") or []]
        return {"version": f"MongoDB {version}", "user": ", ".join(users) or "—", "dialect": self.dialect}

    def databases(self) -> list[dict[str, Any]]:
        found = {item["name"]: int(item.get("sizeOnDisk") or 0) for item in
                 self._ask("admin", {"listDatabases": 1, "authorizedDatabases": True}).get("databases") or []}  # fmt: skip
        if self.default_db:
            found.setdefault(self.default_db, 0)  # baza powstaje dopiero z pierwszym dokumentem
        out = []
        for index, name in enumerate(sorted(found)):
            try:
                count = len(self._names(name)) if index < MAX_COUNTED else None
            except DbError:  # konto widzi bazę, ale nie jej zawartość
                count = None
            out.append({"name": name, "tables": count, "size": found[name], "system": name in SYSTEM})
        return out

    def _names(self, db: str) -> dict[str, str]:
        """Kolekcje bazy: nazwa → rodzaj, bez wewnętrznych."""
        items = self._documents(db, {"listCollections": 1, "nameOnly": True, "authorizedCollections": True}, 10_000)
        return {str(c["name"]): str(c.get("type") or "collection") for c in items if not str(c["name"]).startswith("system.")}

    def tables(self, db: str) -> list[dict[str, Any]]:
        out = []
        for index, (name, kind) in enumerate(sorted(self._names(db).items())):
            stats: dict[str, Any] = {}
            if kind != "view" and index < MAX_COUNTED:
                try:
                    stats = self._ask(db, {"collStats": name})
                except DbError:
                    pass
            out.append({"name": name, "view": kind == "view", "engine": "", "rows": None if stats.get("count") is None else int(stats["count"]),
                        "size": int(stats.get("storageSize") or 0) + int(stats.get("totalIndexSize") or 0), "collation": "", "comment": ""})  # fmt: skip
        return out

    def _sample(self, db: str, table: str) -> list[dict[str, Any]]:
        return self._documents(db, {"find": table, "limit": SAMPLE, "maxTimeMS": self._limit_ms}, SAMPLE)

    def columns(self, db: str, table: str) -> list[dict[str, Any]]:
        documents = self._sample(db, table)
        if not documents and table not in self._names(db):
            raise DbError(tr("node.db.no_collection", name=table))
        return self._describe(db, table, documents, _columns(documents) or ["_id"])

    def _describe(self, db: str, table: str, documents: list[dict[str, Any]], names: list[str]) -> list[dict[str, Any]]:
        keys = {"_id": "PRI"}
        for index in self.indexes(db, table):
            if index["name"] != "PRIMARY" and index["columns"]:
                first = index["columns"][0].removesuffix(" (-1)")
                keys.setdefault(first, "UNI" if index["unique"] and len(index["columns"]) == 1 else "MUL")
        out = []
        for name in names:
            values = [doc[name] for doc in documents if name in doc]
            share = round(100 * len(values) / len(documents)) if documents else 100
            out.append({"name": name, "type": " | ".join(dict.fromkeys(map(kind_of, values))), "null": share < 100 or None in values, "key": keys.get(name, ""),
                        "default": None, "extra": "" if share == 100 else tr("node.db.mongo_share", percent=share), "comment": ""})  # fmt: skip
        return out

    def indexes(self, db: str, table: str) -> list[dict[str, Any]]:
        try:
            items = self._documents(db, {"listIndexes": table}, 200)
        except DbError:  # widoki nie mają indeksów
            return []
        out = []
        for item in items:
            keys = item.get("key") or {}
            kinds = {str(way).upper() for way in keys.values() if isinstance(way, str)} or {"BTREE"}
            columns = [name if way == 1 or isinstance(way, str) else f"{name} (-1)" for name, way in keys.items()]
            primary = list(keys) == ["_id"]
            out.append({"name": "PRIMARY" if primary else str(item.get("name")), "unique": primary or bool(item.get("unique")), "type": ", ".join(sorted(kinds)),
                        "columns": columns})  # fmt: skip
        return out

    def create_sql(self, db: str, table: str) -> str:
        """Opcje kolekcji (reguły sprawdzania, definicja widoku), jeśli jakieś ma."""
        items = self._documents(db, {"listCollections": 1, "filter": {"name": table}}, 1)
        options = (items[0].get("options") if items else None) or {}
        return f"db.createCollection({json.dumps(table, ensure_ascii=False)}, {show(options)})" if options else ""

    @staticmethod
    def _filter(fields: list[str], text: str) -> dict[str, Any]:
        """Dokumenty, w których któreś z pól zawiera tekst; liczby, daty i identyfikatory porównywane jako tekst."""
        pattern, options = re.escape(text), []
        for name in fields:
            options.append({name: Regex(pattern, "i")})  # także tekst w tablicy
            if "." not in name and "$" not in name:
                as_text = {"$convert": {"input": f"${name}", "to": "string", "onError": "", "onNull": ""}}
                options.append({"$expr": {"$regexMatch": {"input": as_text, "regex": pattern, "options": "i"}}})
        return {"$or": options}

    def rows(self, db: str, table: str, page: int = 1, per_page: int = 50, order: str | None = None, desc: bool = False,
             column: str | None = None, search: str | None = None, cell_limit: int = 300) -> dict[str, Any]:  # fmt: skip
        per_page, page = max(1, min(int(per_page or 50), MAX_PER_PAGE)), max(1, int(page or 1))
        column, order = (None if key and key.startswith("$") else key for key in (column, order))
        sample: list[dict[str, Any]] = []
        where: dict[str, Any] = {}
        if search:
            sample = self._sample(db, table)
            where = self._filter([column] if column else _columns(sample) or ["_id"], search)
        find: dict[str, Any] = {"find": table, "filter": where, "skip": (page - 1) * per_page, "limit": per_page, "maxTimeMS": self._limit_ms}
        if order:
            find["sort"] = {order: -1 if desc else 1}
        documents = self._documents(db, find, per_page)
        if not documents and table not in self._names(db):
            raise DbError(tr("node.db.no_collection", name=table))
        total = int(self._ask(db, {"count": table, **({"query": where} if where else {}), "maxTimeMS": self._limit_ms}).get("n") or 0)
        columns = self._describe(db, table, documents or sample, _columns(documents or sample, column, order) or ["_id"])
        return {"columns": columns, "rows": [[cell(flat(doc.get(c["name"])), cell_limit) for c in columns] for doc in documents], "total": total,
                "approx": False, "page": page, "per_page": per_page, "primary": ["_id"]}  # fmt: skip

    # --- konsola ---------------------------------------------------------------------------------------

    def query(self, sql: str, max_rows: int = 500, cell_limit: int = 2000) -> dict[str, Any]:
        max_rows, started = max(1, min(int(max_rows or 500), MAX_ROWS)), time.monotonic()
        results: list[dict[str, Any]] = []
        error, parser, shell = None, Parser(sql), Shell(self, max_rows, cell_limit)
        try:
            statements = list(iter(parser.statement, None))  # literówka na końcu: nie wykona się nic
            for statement in statements:
                results.append(shell.run(*statement))
        except (DbError, MongoError, OSError) as exc:
            error = str(self._error(exc))
        return {"results": results, "error": error, "aborted": False, "elapsed": round(time.monotonic() - started, 3)}


def _document(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise DbError(tr("node.db.mongo_document", value=show(value)[:80]))
    return value


class Shell:
    """Wykonuje polecenia konsoli po kolei; `use` zmienia bazę dla następnych."""

    def __init__(self, browser: MongoBrowser, max_rows: int, cell_limit: int) -> None:
        self.browser, self.conn, self.max_rows, self.cell_limit = browser, browser.conn, max_rows, cell_limit
        self.db = browser.default_db or "test"

    def table(self, documents: list[dict[str, Any]], total: int | None = None) -> dict[str, Any]:
        return _table(documents, self.max_rows, self.cell_limit, total)

    def names(self, title: str, values: list[Any]) -> dict[str, Any]:
        return self.table([{title: value} for value in values])

    def answer(self, reply: dict[str, Any]) -> dict[str, Any]:
        rest = _reply(reply)
        return self.table([rest]) if rest else _affected(0)

    def run(self, kind: str, what: Any) -> dict[str, Any]:
        if kind == "use":
            self.db = what
            return self.names("db", [what])
        if kind == "show":
            if what in ("dbs", "databases"):
                return self.table([{"name": d["name"], "size": d["size"], "collections": d["tables"]} for d in self.browser.databases()])
            if what == "users":
                return self.table(self._users(self.db))
            return self.names("collection", sorted(self.browser._names(self.db)))
        if kind == "command":
            return self._command(self.db, what)
        db, path, chain = self.db, [], list(what)
        while chain:
            _, name = chain.pop(0)
            if not chain or chain[0][0] != "call":
                path.append(name)
                continue
            args = chain.pop(0)[1]
            if not path and name in ("getSiblingDB", "getCollection") and chain and args:
                if name == "getSiblingDB":
                    db = str(args[0])
                else:
                    path = [str(args[0])]
                continue
            modifiers = [(chain[i][1], chain[i + 1][1]) for i in range(0, len(chain) - 1, 2) if chain[i + 1][0] == "call"]
            if len(modifiers) * 2 != len(chain):
                raise self._unknown(name)
            method = getattr(self, f"{'c' if path else 'd'}_{name}", None)
            if method is None:
                raise self._unknown(name)
            if modifiers and name not in ("find", "aggregate"):
                raise self._unknown(modifiers[0][0])
            try:
                return method(db, ".".join(path), args, modifiers) if name in ("find", "aggregate") and path else \
                    method(db, ".".join(path), *args) if path else method(db, *args)  # fmt: skip
            except TypeError as exc:
                if "positional argument" not in str(exc):
                    raise
                raise DbError(tr("node.db.mongo_args", name=name)) from exc
        raise self._unknown("db")

    @staticmethod
    def _unknown(name: str) -> DbError:
        return DbError(tr("node.db.mongo_unknown", name=name))

    def _command(self, db: str, command: Any) -> dict[str, Any]:
        document = _document(command)
        if not document:
            raise DbError(tr("node.db.mongo_document", value="{}"))
        reply = self.conn.command(db, document)
        cursor = reply.get("cursor")
        if isinstance(cursor, dict) and isinstance(cursor.get("firstBatch"), list):
            if cursor.get("id"):
                self.conn.command(db, {"killCursors": str(cursor.get("ns") or "").partition(".")[2], "cursors": [Int64(cursor["id"])]})
            return self.table(cursor["firstBatch"])
        return self.answer(reply)

    def _users(self, db: str) -> list[dict[str, Any]]:
        users = self.conn.command(db, {"usersInfo": 1}).get("users") or []
        return [{"user": u.get("user"), "db": u.get("db"), "roles": ", ".join(f"{r.get('role')}@{r.get('db')}" for r in u.get("roles") or [])} for u in users]

    # --- metody bazy (d_) --------------------------------------------------------------------------------

    def d_runCommand(self, db: str, command: Any) -> dict[str, Any]:
        return self._command(db, {command: 1} if isinstance(command, str) else command)

    def d_adminCommand(self, db: str, command: Any) -> dict[str, Any]:
        return self.d_runCommand("admin", command)

    def d_getName(self, db: str) -> dict[str, Any]:
        return self.names("db", [db])

    def d_version(self, db: str) -> dict[str, Any]:
        return self.names("version", [self.conn.command("admin", {"buildInfo": 1}).get("version")])

    def d_stats(self, db: str) -> dict[str, Any]:
        return self._command(db, {"dbStats": 1})

    def d_getCollectionNames(self, db: str) -> dict[str, Any]:
        return self.names("collection", sorted(self.browser._names(db)))

    def d_createCollection(self, db: str, name: Any, options: Any = None) -> dict[str, Any]:
        return self._command(db, {"create": str(name), **_document(options)})

    def d_createView(self, db: str, name: Any, source: Any, pipeline: Any = None) -> dict[str, Any]:
        return self._command(db, {"create": str(name), "viewOn": str(source), "pipeline": pipeline or []})

    def d_dropDatabase(self, db: str) -> dict[str, Any]:
        return self._command(db, {"dropDatabase": 1})

    def d_getUsers(self, db: str) -> dict[str, Any]:
        return self.table(self._users(db))

    def d_createUser(self, db: str, user: Any) -> dict[str, Any]:
        data = dict(_document(user))
        return self._command(db, {"createUser": data.pop("user", ""), **data})

    def d_updateUser(self, db: str, name: Any, changes: Any) -> dict[str, Any]:
        return self._command(db, {"updateUser": str(name), **_document(changes)})

    def d_changeUserPassword(self, db: str, name: Any, password: Any) -> dict[str, Any]:
        return self._command(db, {"updateUser": str(name), "pwd": str(password)})

    def d_grantRolesToUser(self, db: str, name: Any, roles: Any) -> dict[str, Any]:
        return self._command(db, {"grantRolesToUser": str(name), "roles": roles})

    def d_dropUser(self, db: str, name: Any) -> dict[str, Any]:
        return self._command(db, {"dropUser": str(name)})

    # --- metody kolekcji (c_) ----------------------------------------------------------------------------

    def c_find(self, db: str, table: str, args: list[Any], modifiers: list[tuple[str, list[Any]]]) -> dict[str, Any]:
        command: dict[str, Any] = {"find": table, "filter": _document(args[0]) if args else {}, "maxTimeMS": self.browser._limit_ms}
        if len(args) > 1 and args[1]:
            command["projection"] = _document(args[1])
        counting = False
        for name, given in modifiers:
            if name in ("sort", "projection", "project", "hint", "collation", "min", "max") and given:
                command["projection" if name == "project" else name] = given[0]
            elif name in ("limit", "skip") and given and isinstance(given[0], int):
                command[name] = abs(given[0])
            elif name in ("count", "itcount", "size"):
                counting = True
            elif name not in ("pretty", "toArray", "batchSize", "maxTimeMS", "allowDiskUse", "comment"):
                raise self._unknown(name)
        counted = {"count": table, "query": command["filter"], "maxTimeMS": self.browser._limit_ms, **{k: command[k] for k in ("limit", "skip") if command.get(k)}}
        if counting:
            return self.names("count", [self.conn.command(db, counted).get("n")])
        asked = command.get("limit") or 0
        command["limit"] = min(asked or self.max_rows + 1, self.max_rows + 1)
        documents = list(self.conn.documents(db, command, command["limit"]))
        total = int(self.conn.command(db, counted).get("n") or 0) if len(documents) > self.max_rows else None
        return self.table(documents, total)

    def c_findOne(self, db: str, table: str, where: Any = None, projection: Any = None) -> dict[str, Any]:
        command = {"find": table, "filter": _document(where), "limit": 1, **({"projection": _document(projection)} if projection else {})}
        return self.table(list(self.conn.documents(db, command, 1)))

    def c_aggregate(self, db: str, table: str, args: list[Any], modifiers: list[tuple[str, list[Any]]]) -> dict[str, Any]:
        for name, _ in modifiers:
            if name not in ("toArray", "pretty"):
                raise self._unknown(name)
        stages = args[0] if args and isinstance(args[0], list) else args
        options = _document(args[1]) if len(args) > 1 and stages is args[0] else {}
        command = {"aggregate": table, "pipeline": [_document(s) for s in stages], "cursor": {}, "maxTimeMS": self.browser._limit_ms, **options}
        documents = list(self.conn.documents(db, command, self.max_rows + 1))
        if len(documents) <= self.max_rows:
            return self.table(documents)
        counted = list(self.conn.documents(db, {**command, "pipeline": [*command["pipeline"], {"$count": "n"}]}, 1))
        return self.table(documents, int(counted[0]["n"]) if counted else None)

    def c_countDocuments(self, db: str, table: str, where: Any = None, options: Any = None) -> dict[str, Any]:
        command = {"count": table, "query": _document(where), "maxTimeMS": self.browser._limit_ms, **_document(options)}
        return self.names("count", [self.conn.command(db, command).get("n")])

    c_count = c_countDocuments

    def c_estimatedDocumentCount(self, db: str, table: str) -> dict[str, Any]:
        return self.names("count", [self.conn.command(db, {"count": table}).get("n")])

    def c_distinct(self, db: str, table: str, field: Any, where: Any = None) -> dict[str, Any]:
        reply = self.conn.command(db, {"distinct": table, "key": str(field), "query": _document(where), "maxTimeMS": self.browser._limit_ms})
        return self.names(str(field), reply.get("values") or [])

    def c_insertMany(self, db: str, table: str, documents: Any, options: Any = None) -> dict[str, Any]:
        items = [d if "_id" in _document(d) else {"_id": ObjectId.new(), **d} for d in (documents if isinstance(documents, list) else [documents])]
        done = 0
        for at in range(0, len(items), INSERT_BATCH):
            done += int(self.conn.command(db, {"insert": table, "documents": items[at : at + INSERT_BATCH], **_document(options)}).get("n") or 0)
        return _affected(done)

    c_insert = c_insertMany

    def c_insertOne(self, db: str, table: str, document: Any) -> dict[str, Any]:
        return self.c_insertMany(db, table, [_document(document)])

    def _update(self, db: str, table: str, where: Any, change: Any, options: Any, many: bool, replace: bool | None) -> dict[str, Any]:
        operators = isinstance(change, list) or bool(change) and all(str(key).startswith("$") for key in _document(change))
        if replace is not None and operators == replace:  # mongosh też to rozdziela: bez $set zniknęłyby pozostałe pola
            raise DbError(tr("node.db.mongo_replace" if replace else "node.db.mongo_operators"))
        extra = {key: value for key, value in _document(options).items() if key in ("upsert", "arrayFilters", "collation", "hint")}
        entry = {"q": _document(where), "u": change, "multi": many, **extra}
        reply = self.conn.command(db, {"update": table, "updates": [entry]})
        return _affected(int(reply.get("nModified") or 0) + len(reply.get("upserted") or []))

    def c_updateOne(self, db: str, table: str, where: Any, change: Any, options: Any = None) -> dict[str, Any]:
        return self._update(db, table, where, change, options, False, False)

    def c_updateMany(self, db: str, table: str, where: Any, change: Any, options: Any = None) -> dict[str, Any]:
        return self._update(db, table, where, change, options, True, False)

    def c_replaceOne(self, db: str, table: str, where: Any, change: Any, options: Any = None) -> dict[str, Any]:
        return self._update(db, table, where, change, options, False, True)

    def c_update(self, db: str, table: str, where: Any, change: Any, options: Any = None) -> dict[str, Any]:
        return self._update(db, table, where, change, options, bool(_document(options).get("multi")), None)

    def c_deleteOne(self, db: str, table: str, where: Any) -> dict[str, Any]:
        return _affected(self.conn.command(db, {"delete": table, "deletes": [{"q": _document(where), "limit": 1}]}).get("n"))

    def c_deleteMany(self, db: str, table: str, where: Any) -> dict[str, Any]:
        return _affected(self.conn.command(db, {"delete": table, "deletes": [{"q": _document(where), "limit": 0}]}).get("n"))

    c_remove = c_deleteMany

    def c_getIndexes(self, db: str, table: str) -> dict[str, Any]:
        return self.table(list(self.conn.documents(db, {"listIndexes": table}, 200)))

    def c_createIndex(self, db: str, table: str, keys: Any, options: Any = None) -> dict[str, Any]:
        index = {"key": _document(keys), "name": _index_name(_document(keys)), **_document(options)}
        self.conn.command(db, {"createIndexes": table, "indexes": [index]})
        return self.names("index", [index["name"]])

    def c_dropIndex(self, db: str, table: str, index: Any) -> dict[str, Any]:
        return self._command(db, {"dropIndexes": table, "index": index})

    def c_dropIndexes(self, db: str, table: str) -> dict[str, Any]:
        return self._command(db, {"dropIndexes": table, "index": "*"})

    def c_drop(self, db: str, table: str) -> dict[str, Any]:
        return self._command(db, {"drop": table})

    def c_renameCollection(self, db: str, table: str, name: Any, drop: Any = False) -> dict[str, Any]:
        return self._command("admin", {"renameCollection": f"{db}.{table}", "to": f"{db}.{name}", "dropTarget": bool(drop)})

    def c_stats(self, db: str, table: str) -> dict[str, Any]:
        return self._command(db, {"collStats": table})
