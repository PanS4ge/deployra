"""Przeglądarka baz MySQL/MariaDB, PostgreSQL i MongoDB (jak phpMyAdmin): kontener bazy na węźle albo zewnętrzny serwer.

Łączy się węzeł, nie panel — to on ma sieć aplikacji. Kontener bazy: po adresie IP w sieci Dockera (backend
działa w `network_mode: host`) albo przez opublikowany port; dane logowania ze zmiennych kontenera
(MYSQL_ROOT_PASSWORD, MARIADB_USER, POSTGRES_USER…, także warianty `_FILE`), o ile panel nie podał własnych.
Zewnętrzny serwer: host:port jak w aplikacji, opcjonalnie z SSL.

PostgreSQL (`PgBrowser`) widzi w jednym połączeniu tylko jedną bazę, więc łączymy się od razu z tą, którą ktoś ogląda.
Tabele spoza schematu `public` mają nazwę `schemat.tabela`. MongoDB obsługuje `mongobrowse.py`.

Komórki wyników idą jako JSON: tekst, liczba albo None; binaria jako `{"bin": rozmiar, "hex": początek}`,
długie teksty jako `{"text": początek, "len": długość}`. W trybie atrapy Dockera (dev) zamiast serwera
odpowiada demonstracyjna baza SQLite z tym samym API.
"""

from __future__ import annotations

import datetime as dt
import re
import sqlite3
import ssl as ssllib
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from deployra_common.i18n import tr

SYSTEM_DATABASES = {"information_schema", "mysql", "performance_schema", "sys"}
CONNECT_TIMEOUT = 5
CANDIDATE_TIMEOUT = 3  # kontener: kolejne adresy (sieci Dockera, opublikowany port) próbujemy szybciej
MAX_ROWS = 1000
MAX_PER_PAGE = 200
EXACT_COUNT_LIMIT = 200_000  # większe tabele bez filtra: liczba wierszy z information_schema (szacunek)
DRAIN_LIMIT = 200_000  # konsola: tyle wierszy ponad pokazane liczymy; dalej wynik jest przerywany
EDIT_LIMIT = 1_000_000  # znaków w jednej komórce zmienianej z podglądu tabeli
PORTS = {"mysql": 3306, "postgres": 5432, "mongodb": 27017}
# zły login, brak uprawnień albo bazy — inny adres tego samego kontenera nic nie zmieni
REFUSED = {1044, 1045, 1049, "28P01", "28000", "3D000", "42501", 13, 18}  # 13 i 18: MongoDB
_PLACEHOLDER = re.compile(r"%(s|%)")


class DbError(Exception):
    """Błąd połączenia albo zapytania — treść idzie do panelu jako komunikat."""


@dataclass
class Target:
    container: str | None = None
    ep: str = "local"
    host: str | None = None
    port: int = 3306
    user: str | None = None
    password: str | None = None
    database: str | None = None
    ssl: str = ""  # "" | "require" (szyfrowanie bez weryfikacji) | "verify" (certyfikat i nazwa hosta)
    engine: str = ""  # "mysql" | "postgres" | "mongodb"; "" = rozpoznanie po kontenerze, a dla hosta MySQL


def ident(name: str) -> str:
    """Nazwa w odwrotnych apostrofach; `%` podwojony, bo wewnętrzne zapytania zawsze idą z parametrami (%s)."""
    return "`" + str(name).replace("`", "``").replace("%", "%%") + "`"


def _s(value: Any) -> str:
    """Tekst z katalogu serwera — część wersji MySQL/MariaDB zwraca kolumny information_schema jako bajty."""
    if value is None:
        return ""
    return value.decode("utf-8", "replace") if isinstance(value, (bytes, bytearray)) else str(value)


def like_pattern(text: str) -> str:
    """Wzorzec „zawiera” z ucieczką `!` (ESCAPE '!' działa tak samo w MySQL i SQLite)."""
    return "%" + text.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"


def _printable(text: str) -> bool:
    return all(ch.isprintable() or ch in "\t\n\r" for ch in text)


def _duration(value: dt.timedelta) -> str:
    """Kolumna TIME tak, jak zapisuje ją MySQL (`-838:59:59.5`); str() z Pythona dałby „1 day, 2:00:00”."""
    micros = abs(value) // dt.timedelta(microseconds=1)
    seconds, micros = divmod(micros, 1_000_000)
    text = f"{'-' if value < dt.timedelta(0) else ''}{seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}"
    return f"{text}.{micros:06d}".rstrip("0") if micros else text


def cell(value: Any, limit: int) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if value == value and abs(value) != float("inf") else str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = None
        if text is None or not _printable(text):
            return {"bin": len(raw), "hex": raw[:16].hex()}
    elif isinstance(value, (set, frozenset)):  # kolumna SET
        text = ",".join(sorted(value))
    elif isinstance(value, dt.timedelta):
        text = _duration(value)
    elif isinstance(value, (Decimal, dt.date, dt.time)):
        text = str(value)
    else:
        text = str(value)
    if limit and len(text) > limit:
        return {"text": text[:limit], "len": len(text)}
    return text


def key_cell(value: Any) -> Any:
    """Pełna wartość klucza głównego do wskazania wiersza (bajty szesnastkowo); None, gdy wiersza nie da się nią wskazać."""
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"hex": bytes(value).hex()}
    return cell(value, 0)


# --- dane logowania i adres kontenera bazy -------------------------------------------------------


def _env(info: dict) -> dict[str, str]:
    out = {}
    for item in (info.get("Config") or {}).get("Env") or []:
        key, sep, value = item.partition("=")
        if sep:
            out[key] = value
    return out


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "yes", "true", "on")


POSTGRES_IMAGE = re.compile(r"(^|[/-])(postgres|postgresql|postgis|pgvector|timescaledb)(-|$)")
MONGO_IMAGE = re.compile(r"(^|[/-])(mongo|mongodb)(-(community|enterprise)-server)?$")


def container_engine(info: dict) -> str:
    """Rodzaj serwera w kontenerze: po obrazie, a dla własnych obrazów po zmiennych."""
    image = str((info.get("Config") or {}).get("Image") or "").split("@", 1)[0].lower()
    repo = image.rsplit(":", 1)[0] if ":" in image.rsplit("/", 1)[-1] else image
    if POSTGRES_IMAGE.search(repo):
        return "postgres"
    env = _env(info)
    if MONGO_IMAGE.search(repo) or any(key.startswith(("MONGO_INITDB_", "MONGODB_ROOT_")) for key in env):
        return "mongodb"
    mysql = any(key.startswith(("MYSQL_", "MARIADB_")) for key in env)
    return "postgres" if not mysql and any(key.startswith(("POSTGRES_", "POSTGRESQL_")) for key in env) else "mysql"


def container_login(env: dict[str, str], read_file: Any = None, engine: str = "mysql") -> tuple[str, str]:
    """(użytkownik, hasło) z konwencji obrazów mysql, mariadb, postgres, mongo i bitnami — root, gdy jego hasło jest znane."""

    def value(*keys: str) -> str | None:
        for key in keys:
            if env.get(key):
                return env[key]
            path = env.get(f"{key}_FILE")
            if path and read_file:
                secret = read_file(path)
                if secret:
                    return secret.strip()
        return None

    if engine == "mongodb":  # bez tych zmiennych serwer nie pyta o logowanie
        password = value("MONGO_INITDB_ROOT_PASSWORD", "MONGODB_ROOT_PASSWORD") or ""
        return value("MONGO_INITDB_ROOT_USERNAME", "MONGODB_ROOT_USER") or ("root" if password else ""), password
    if engine == "postgres":
        admin = value("POSTGRESQL_POSTGRES_PASSWORD")  # bitnami: osobne hasło administratora
        if admin:
            return "postgres", admin
        return value("POSTGRES_USER", "POSTGRESQL_USERNAME") or "postgres", value("POSTGRES_PASSWORD", "POSTGRESQL_PASSWORD") or ""
    root = value("MYSQL_ROOT_PASSWORD", "MARIADB_ROOT_PASSWORD")
    if root:
        return "root", root
    if any(_truthy(env.get(k)) for k in ("MYSQL_ALLOW_EMPTY_PASSWORD", "MARIADB_ALLOW_EMPTY_ROOT_PASSWORD", "ALLOW_EMPTY_PASSWORD")):
        return "root", ""
    user = value("MYSQL_USER", "MARIADB_USER")
    if user:
        return user, value("MYSQL_PASSWORD", "MARIADB_PASSWORD") or ""
    return "root", ""


def container_database(env: dict[str, str], engine: str = "mysql") -> str | None:
    if engine == "postgres":
        return env.get("POSTGRES_DB") or env.get("POSTGRESQL_DATABASE") or env.get("POSTGRES_USER") or None
    if engine == "mongodb":
        return env.get("MONGO_INITDB_DATABASE") or env.get("MONGODB_DATABASE") or None
    return env.get("MYSQL_DATABASE") or env.get("MARIADB_DATABASE") or None


def container_addresses(info: dict, endpoint_ip: str | None = None, engine: str = "mysql") -> list[tuple[str, int]]:
    """Adresy, pod którymi backend może dosięgnąć bazy w kontenerze, w kolejności prób."""
    env = _env(info)
    try:
        keys = {"postgres": ("PGPORT", "POSTGRESQL_PORT_NUMBER"), "mongodb": ("MONGODB_PORT_NUMBER",)}
        port = int(next((env[key] for key in keys.get(engine, ("MYSQL_TCP_PORT", "MARIADB_PORT_NUMBER", "MYSQL_PORT_NUMBER")) if env.get(key)), PORTS[engine]))
    except ValueError:
        port = PORTS[engine]
    settings = info.get("NetworkSettings") or {}
    internal: list[tuple[str, int]] = []
    if (info.get("HostConfig") or {}).get("NetworkMode") == "host":
        internal.append(("127.0.0.1", port))
    for net in (settings.get("Networks") or {}).values():
        if (net or {}).get("IPAddress"):
            internal.append((net["IPAddress"], port))
    if settings.get("IPAddress"):
        internal.append((settings["IPAddress"], port))
    published = []
    for binding in (settings.get("Ports") or {}).get(f"{port}/tcp") or []:
        host_port = str((binding or {}).get("HostPort") or "")
        if host_port.isdigit():
            host_ip = binding.get("HostIp") or ""
            if endpoint_ip:
                host_ip = endpoint_ip
            elif host_ip in ("", "0.0.0.0", "::"):
                host_ip = "127.0.0.1"
            published.append((host_ip, int(host_port)))
    # CT na Proxmoxie: sieci Dockera są w namespace CT, z hosta widać tylko opublikowane porty pod adresem CT
    ordered = published + internal if endpoint_ip else internal + published
    seen, out = set(), []
    for item in ordered:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


# --- połączenie ------------------------------------------------------------------------------------


def _ssl_context(mode: str) -> ssllib.SSLContext | None:
    if mode == "verify":
        return ssllib.create_default_context()
    if mode == "require":
        context = ssllib.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssllib.CERT_NONE
        return context
    return None


def _mysql_error(exc: Exception) -> DbError:
    args = getattr(exc, "args", ())
    if len(args) >= 2 and isinstance(args[0], int):
        return DbError(f"({args[0]}) {args[1]}")
    return DbError(str(exc) or type(exc).__name__)


def _connect(host: str, port: int, user: str, password: str, database: str | None, ssl_mode: str, timeout: int,
             connect_timeout: int, multi: bool) -> Any:  # fmt: skip
    import pymysql
    from pymysql.constants import CLIENT

    return pymysql.connect(
        host=host, port=port, user=user, password=password, database=database or None, charset="utf8mb4",
        connect_timeout=connect_timeout, read_timeout=timeout, write_timeout=timeout, autocommit=True,
        client_flag=CLIENT.MULTI_STATEMENTS if multi else 0, ssl=_ssl_context(ssl_mode),
        cursorclass=pymysql.cursors.SSCursor,  # bez buforowania: `SELECT *` z dużej tabeli nie ładuje jej całej do RAM
    )  # fmt: skip


def _connect_pg(host: str, port: int, user: str, password: str, database: str | None, ssl_mode: str, timeout: int, connect_timeout: int) -> Any:
    from . import pgwire

    conn = pgwire.Connection(host, port, user, password, database or user, _ssl_context(ssl_mode), timeout, connect_timeout)
    cur = conn.cursor()
    cur.execute(f"SET statement_timeout = {max(1, timeout - 2) * 1000}")  # przerwane zapytanie nie zostaje na serwerze
    cur.close()
    return conn


def _connect_mongo(host: str, port: int, user: str, password: str, databases: tuple[str | None, ...], ssl_mode: str, timeout: int, connect_timeout: int) -> Any:
    from . import mongowire

    sources = tuple(dict.fromkeys(name for name in ("admin", *databases) if name))  # konto bywa zapisane w swojej bazie, nie w `admin`
    return mongowire.Connection(host, port, user, password, sources, _ssl_context(ssl_mode), timeout, connect_timeout)


def _browser_class(engine: str) -> type[Browser]:
    if engine == "mongodb":
        from .mongobrowse import MongoBrowser

        return MongoBrowser
    return PgBrowser if engine == "postgres" else Browser


@contextmanager
def open_session(ctx: Any, target: Target, database: str | None = None, timeout: int = 30, multi: bool = False,
                 viewed: str | None = None) -> Iterator[Browser]:  # fmt: skip
    """Sesja przeglądarki dla celu (kontener albo zewnętrzny serwer); połączenie zamykane po wyjściu. `viewed`: oglądana baza."""
    if getattr(ctx.config, "fake_docker", False):
        with demo_session() as session:
            yield session
        return
    database, engine, default_db = database or target.database, target.engine or "mysql", None
    if target.container:
        candidates, user, password, default_db, engine = _container_target(ctx, target)
        database = database or default_db
        connect_timeout = CANDIDATE_TIMEOUT if len(candidates) > 1 else CONNECT_TIMEOUT
    elif target.host:
        candidates, user, password = [(target.host, target.port)], target.user or "", target.password or ""
        connect_timeout = CONNECT_TIMEOUT
    else:
        raise DbError(tr("node.db.no_target"))
    conn, last, postgres = None, None, engine == "postgres"
    if postgres:
        database = viewed or database or user or "postgres"
    for host, port in candidates:
        try:
            if engine == "mongodb":
                conn = _connect_mongo(host, port, user, password, (target.database, default_db), target.ssl, timeout, connect_timeout)
            elif postgres:
                conn = _connect_pg(host, port, user, password, database, target.ssl, timeout, connect_timeout)
            else:
                conn = _connect(host, port, user, password, database, target.ssl, timeout, connect_timeout, multi)
            break
        except Exception as exc:  # noqa: BLE001 — następny adres kontenera; zostaje ostatni błąd
            last = exc
            args = getattr(exc, "args", ())
            if getattr(exc, "code", None) in REFUSED or (args and args[0] in REFUSED):
                break
    if conn is None:
        if last is None:
            raise DbError(tr("node.db.no_address", name=target.container or ""))
        raise _mysql_error(last)
    try:
        yield _browser_class(engine)(conn, default_db=database or "")
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001 — połączenie mogło paść w trakcie
            pass


def _container_target(ctx: Any, target: Target) -> tuple[list[tuple[str, int]], str, str, str | None, str]:
    from . import docker_svc

    client = ctx.docker_for(target.ep)
    try:
        info = client.api.inspect_container(target.container)
    except Exception as exc:  # noqa: BLE001 — brak kontenera albo Dockera
        raise DbError(tr("node.db.no_container", name=target.container)) from exc
    if not (info.get("State") or {}).get("Running"):
        raise DbError(tr("node.db.not_running", name=target.container))
    env, engine = _env(info), target.engine or container_engine(info)

    def read_file(path: str) -> str | None:
        code, output = docker_svc._exec(client, info["Id"], ["cat", path])
        return output if code == 0 else None

    if target.user:
        user, password = target.user, target.password or ""
    else:
        user, password = container_login(env, read_file, engine)
    endpoint_ip = None
    if target.ep and target.ep != "local":
        try:
            endpoint_ip = ctx.endpoints.get(target.ep).ip
        except Exception:  # noqa: BLE001 — bez adresu CT zostają adresy z sieci Dockera
            endpoint_ip = None
    return container_addresses(info, endpoint_ip, engine), user, password, container_database(env, engine), engine


# --- operacje ----------------------------------------------------------------------------------------


class Browser:
    """Operacje przeglądarki na otwartym połączeniu (MySQL/MariaDB przez PyMySQL)."""

    dialect = "mysql"

    def __init__(self, conn: Any, default_db: str = "") -> None:
        self.conn = conn
        self.default_db = default_db

    # niskopoziomowe: wewnętrzne zapytania zawsze z krotką parametrów (także pustą)
    def _all(self, sql: str, args: tuple | list = ()) -> list[tuple]:
        try:
            cur = self.conn.cursor()
            try:
                cur.execute(sql, tuple(args))
                return list(cur.fetchall())
            finally:
                cur.close()
        except Exception as exc:  # noqa: BLE001
            raise self._error(exc) from exc

    def _error(self, exc: Exception) -> DbError:
        return exc if isinstance(exc, DbError) else _mysql_error(exc)

    def ref(self, db: str, table: str) -> str:
        return f"{ident(db)}.{ident(table)}"

    quote = staticmethod(ident)

    def contains(self, column: str) -> str:
        """Warunek „kolumna zawiera tekst” (wzorzec z `like_pattern`)."""
        return f"CAST({self.quote(column)} AS CHAR) LIKE %s ESCAPE '!'"

    def server(self) -> dict[str, Any]:
        version, user = self._all("SELECT VERSION(), CURRENT_USER()")[0]
        return {"version": _s(version), "user": _s(user), "dialect": self.dialect}

    def databases(self) -> list[dict[str, Any]]:
        rows = self._all(
            "SELECT s.SCHEMA_NAME, COUNT(t.TABLE_NAME), COALESCE(SUM(t.DATA_LENGTH + t.INDEX_LENGTH), 0) "
            "FROM information_schema.SCHEMATA s LEFT JOIN information_schema.TABLES t ON t.TABLE_SCHEMA = s.SCHEMA_NAME "
            "GROUP BY s.SCHEMA_NAME ORDER BY s.SCHEMA_NAME"
        )
        return [{"name": _s(n), "tables": int(c or 0), "size": int(s or 0), "system": _s(n).lower() in SYSTEM_DATABASES} for n, c, s in rows]

    def overview(self) -> dict[str, Any]:
        return {**self.server(), "default_db": self.default_db, "databases": self.databases()}

    def tables(self, db: str) -> list[dict[str, Any]]:
        rows = self._all(
            "SELECT TABLE_NAME, TABLE_TYPE, ENGINE, TABLE_ROWS, DATA_LENGTH, INDEX_LENGTH, TABLE_COLLATION, TABLE_COMMENT "
            "FROM information_schema.TABLES WHERE TABLE_SCHEMA = %s ORDER BY TABLE_NAME",
            [db],
        )
        return [
            {"name": _s(name), "view": "VIEW" in _s(kind).upper(), "engine": _s(engine), "rows": rows_ if rows_ is None else int(rows_),
             "size": int(data or 0) + int(index or 0), "collation": _s(collation), "comment": _s(comment)}
            for name, kind, engine, rows_, data, index, collation, comment in rows
        ]  # fmt: skip

    def columns(self, db: str, table: str) -> list[dict[str, Any]]:
        rows = self._all(
            "SELECT COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE, COLUMN_KEY, COLUMN_DEFAULT, EXTRA, COLUMN_COMMENT "
            "FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s ORDER BY ORDINAL_POSITION",
            [db, table],
        )
        if not rows:
            raise DbError(tr("node.db.no_table", name=table))
        return [
            {"name": _s(name), "type": _s(kind), "null": _s(nullable).upper() == "YES", "key": _s(key),
             "default": None if default is None else _s(default), "extra": _s(extra), "comment": _s(comment)}
            for name, kind, nullable, key, default, extra, comment in rows
        ]  # fmt: skip

    def indexes(self, db: str, table: str) -> list[dict[str, Any]]:
        rows = self._all(
            "SELECT INDEX_NAME, NON_UNIQUE, COLUMN_NAME, INDEX_TYPE FROM information_schema.STATISTICS "
            "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s ORDER BY INDEX_NAME = 'PRIMARY' DESC, INDEX_NAME, SEQ_IN_INDEX",
            [db, table],
        )
        out: dict[str, dict[str, Any]] = {}
        for name, non_unique, column, kind in rows:
            item = out.setdefault(_s(name), {"name": _s(name), "unique": not int(non_unique or 0), "type": _s(kind), "columns": []})
            item["columns"].append(_s(column))
        return list(out.values())

    def create_sql(self, db: str, table: str) -> str:
        try:
            row = self._all(f"SHOW CREATE TABLE {self.ref(db, table)}")
        except DbError:
            return ""
        return _s(row[0][1]) if row and len(row[0]) > 1 else ""

    def structure(self, db: str, table: str) -> dict[str, Any]:
        return {"columns": self.columns(db, table), "indexes": self.indexes(db, table), "create": self.create_sql(db, table)}

    def _estimate(self, db: str, table: str) -> int | None:
        rows = self._all("SELECT TABLE_ROWS FROM information_schema.TABLES WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s", [db, table])
        return int(rows[0][0]) if rows and rows[0][0] is not None else None

    def rows(self, db: str, table: str, page: int = 1, per_page: int = 50, order: str | None = None, desc: bool = False,
             column: str | None = None, search: str | None = None, cell_limit: int = 300) -> dict[str, Any]:  # fmt: skip
        columns = self.columns(db, table)
        names = [c["name"] for c in columns]
        per_page = max(1, min(int(per_page or 50), MAX_PER_PAGE))
        page = max(1, int(page or 1))
        where, args = "", []
        if search:
            targets = [column] if column in names else names
            where = " WHERE " + " OR ".join(self.contains(c) for c in targets)
            args = [like_pattern(search)] * len(targets)
        approx = False
        estimate = None if search else self._estimate(db, table)
        if estimate is not None and estimate > EXACT_COUNT_LIMIT:
            total, approx = estimate, True
        else:
            total = int(self._all(f"SELECT COUNT(*) FROM {self.ref(db, table)}{where}", args)[0][0])
        order_sql = f" ORDER BY {self.quote(order)} {'DESC' if desc else 'ASC'}" if order in names else ""
        offset = (page - 1) * per_page
        fields = ", ".join(self.quote(name) for name in names)  # nie `*`: ta pomija kolumny niewidoczne i wartości trafiłyby pod złe nazwy
        data = self._all(f"SELECT {fields} FROM {self.ref(db, table)}{where}{order_sql} LIMIT {per_page} OFFSET {offset}", args)
        primary = [c["name"] for c in columns if c["key"] == "PRI"]
        return {
            "columns": columns, "rows": [[cell(v, cell_limit) for v in row] for row in data], "total": total, "approx": approx,
            "page": page, "per_page": per_page, "primary": primary, "keys": self._keys(names, primary, data),
        }  # fmt: skip

    # --- zmiana pojedynczych wierszy: wartości zawsze jako parametry, nazwy tylko z katalogu serwera ---

    locking = " FOR UPDATE"
    empty_row = "() VALUES ()"
    begin = (  # tryb ścisły: serwer ma odrzucić za długą albo złą wartość, a nie po cichu ją przyciąć
        "SET SESSION sql_mode = CONCAT(@@sql_mode, ',STRICT_ALL_TABLES'), innodb_lock_wait_timeout = 10", "BEGIN",
    )  # fmt: skip

    @staticmethod
    def _keys(names: list[str], primary: list[str], data: list[tuple]) -> list[dict[str, Any] | None]:
        """Klucz główny każdego wiersza w całości (komórki w podglądzie bywają ucięte)."""
        where = [names.index(name) for name in primary]
        return [{names[i]: key_cell(row[i]) for i in where} if where and all(row[i] is not None for i in where) else None for row in data]

    def _run(self, sql: str, args: tuple | list = ()) -> int:
        """Instrukcja bez wyniku; zwraca liczbę zmienionych wierszy."""
        try:
            cur = self.conn.cursor()
            try:
                cur.execute(sql, tuple(args))
                return cur.rowcount
            finally:
                cur.close()
        except Exception as exc:  # noqa: BLE001
            raise self._error(exc) from exc

    @contextmanager
    def _change(self) -> Iterator[None]:
        for sql in self.begin:
            self._run(sql)
        try:
            yield
        except BaseException:
            try:
                self._run("ROLLBACK")
            except DbError:  # zerwane połączenie i tak cofa zmianę
                pass
            raise
        self._run("COMMIT")

    def _editable(self, db: str, table: str) -> list[dict[str, Any]]:
        """Kolumny tabeli, którą wolno zmieniać; tabela musi być na tej samej liście, którą widzi użytkownik (bez katalogów serwera)."""
        if self.dialect not in ("mysql", "postgres", "sqlite"):
            raise DbError(tr("node.db.edit_unsupported"))
        if db.lower() in SYSTEM_DATABASES | {"template0", "template1"}:
            raise DbError(tr("node.db.edit_system"))
        found = next((item for item in self.tables(db) if item["name"] == table), None)
        if not found:
            raise DbError(tr("node.db.no_table", name=table))
        if found["view"]:
            raise DbError(tr("node.db.edit_view"))
        return self.columns(db, table)

    def _where(self, columns: list[dict[str, Any]], key: dict[str, Any]) -> tuple[str, list[Any]]:
        primary = [c["name"] for c in columns if c["key"] == "PRI"]
        if not primary:
            raise DbError(tr("node.db.no_key"))
        if set(key) != set(primary):
            raise DbError(tr("node.db.bad_key"))
        args = []
        for name in primary:
            value = key[name]
            if isinstance(value, dict):
                try:
                    value = bytes.fromhex(value["hex"])
                except (KeyError, TypeError, ValueError) as exc:
                    raise DbError(tr("node.db.bad_key")) from exc
            elif not isinstance(value, (str, int, float)):  # także None
                raise DbError(tr("node.db.bad_key"))
            args.append(value)
        return " AND ".join(f"{self.quote(name)} = %s" for name in primary), args

    @staticmethod
    def _column(columns: list[dict[str, Any]], name: str) -> dict[str, Any]:
        found = next((c for c in columns if c["name"] == name), None)
        if not found:
            raise DbError(tr("node.db.no_column", name=name))
        return found

    def _current(self, ref: str, column: str, where: str, args: list[Any], lock: bool) -> Any:
        """Wartość z dokładnie jednego wiersza."""
        found = self._all(f"SELECT {self.quote(column)} FROM {ref} WHERE {where}{self.locking if lock else ''}", args)
        if len(found) != 1:
            raise DbError(tr("node.db.many_rows") if found else tr("node.db.row_gone"))
        return found[0][0]

    @staticmethod
    def _binary(column: dict[str, Any], value: Any) -> bool:
        return column["type"].lower() == "bytea" or isinstance(cell(value, 0), dict) or \
            isinstance(value, str) and any(ord(ch) < 32 and ch not in "\t\n\r" for ch in value)  # fmt: skip

    def row_get(self, db: str, table: str, key: dict[str, Any], column: str) -> dict[str, Any]:
        """Pełna wartość jednej komórki do edycji; podgląd tabeli pokazuje długie wartości ucięte."""
        columns = self._editable(db, table)
        where, args = self._where(columns, key)
        info = self._column(columns, column)
        value = self._current(self.ref(db, table), column, where, args, lock=False)
        if value is not None and self._binary(info, value):
            return {"column": info, "value": None, "binary": True, "length": len(value)}
        text = cell(value, 0)
        if isinstance(text, bool):
            text = "true" if text else "false"
        text = None if text is None else str(text)
        if text is not None and len(text) > EDIT_LIMIT:
            return {"column": info, "value": None, "too_long": True, "length": len(text)}
        return {"column": info, "value": text, "length": len(text or "")}

    def row_update(self, db: str, table: str, key: dict[str, Any], column: str, value: str | None) -> dict[str, Any]:
        columns = self._editable(db, table)
        where, args = self._where(columns, key)
        info, ref = self._column(columns, column), self.ref(db, table)
        if value is None and not info["null"]:
            raise DbError(tr("node.db.no_null", name=column))
        with self._change():
            current = self._current(ref, column, where, args, lock=True)
            if self._binary(info, current):
                raise DbError(tr("node.db.edit_binary"))
            changed = self._run(f"UPDATE {ref} SET {self.quote(column)} = %s WHERE {where}", [value, *args])
            if changed != 1 and not (changed == 0 and self.dialect == "mysql"):  # MySQL nie liczy wiersza, w którym nic się nie zmieniło
                raise DbError(tr("node.db.many_rows"))
            if column in key:  # wiersz ma już inny klucz, panel odświeży całą tabelę
                return {"reload": True}
            return {"value": cell(self._current(ref, column, where, args, lock=False), 300)}

    def row_insert(self, db: str, table: str, values: dict[str, str | None]) -> dict[str, Any]:
        """Nowy wiersz; kolumny bez wartości dostają domyślną z serwera."""
        columns, ref = self._editable(db, table), self.ref(db, table)
        for name, value in values.items():
            if value is None and not self._column(columns, name)["null"]:
                raise DbError(tr("node.db.no_null", name=name))
            if value is not None and self._binary(self._column(columns, name), value):
                raise DbError(tr("node.db.edit_binary"))
        fields = f"({', '.join(self.quote(n) for n in values)}) VALUES ({', '.join(['%s'] * len(values))})" if values else self.empty_row
        with self._change():
            if self._run(f"INSERT INTO {ref} {fields}", list(values.values())) != 1:
                raise DbError(tr("node.db.many_rows"))
        return {"inserted": 1}

    def row_delete(self, db: str, table: str, key: dict[str, Any]) -> dict[str, Any]:
        columns = self._editable(db, table)
        where, args = self._where(columns, key)
        ref = self.ref(db, table)
        with self._change():
            self._current(ref, next(iter(key)), where, args, lock=True)
            if self._run(f"DELETE FROM {ref} WHERE {where}", args) != 1:
                raise DbError(tr("node.db.many_rows"))
        return {"deleted": 1}

    # konsola SQL: tekst użytkownika bez formatowania parametrów, wiele instrukcji naraz
    def query(self, sql: str, max_rows: int = 500, cell_limit: int = 2000) -> dict[str, Any]:
        max_rows = max(1, min(int(max_rows or 500), MAX_ROWS))
        started = time.monotonic()
        results: list[dict[str, Any]] = []
        error, aborted = None, False
        cur = self.conn.cursor()
        try:
            cur.execute(sql)
            while True:
                result = self._result(cur, max_rows, cell_limit)
                results.append(result)
                if result["truncated"] and result["total"] is None:
                    aborted = True  # ogromny wynik: dalszych instrukcji nie czytamy
                    break
                if not cur.nextset():
                    break
        except Exception as exc:  # noqa: BLE001 — błąd instrukcji: wyniki poprzednich zostają
            error = str(self._error(exc))
        finally:
            if aborted:  # zamknięcie kursora czytałoby resztę wyniku do końca — zrywamy połączenie
                (getattr(self.conn, "_force_close", None) or self.conn.close)()
            else:
                try:
                    cur.close()
                except Exception:  # noqa: BLE001 — nieodczytana reszta wyniku po błędzie
                    pass
        return {"results": results, "error": error, "aborted": aborted, "elapsed": round(time.monotonic() - started, 3)}

    @staticmethod
    def _result(cur: Any, max_rows: int, cell_limit: int) -> dict[str, Any]:
        if not cur.description:
            return {"columns": [], "rows": [], "affected": max(cur.rowcount or 0, 0), "truncated": False, "total": None}
        fetched = list(cur.fetchmany(max_rows + 1))
        total: int | None = len(fetched)
        if total > max_rows:  # reszta wyniku tylko do policzenia (kursor bez bufora — bez trzymania w pamięci)
            while total < DRAIN_LIMIT:
                chunk = cur.fetchmany(5000)
                if not chunk:
                    break
                total += len(chunk)
            else:
                total = None
        return {
            "columns": [str(d[0]) for d in cur.description], "rows": [[cell(v, cell_limit) for v in row] for row in fetched[:max_rows]],
            "affected": None, "truncated": len(fetched) > max_rows, "total": total,
        }  # fmt: skip


class PgBrowser(Browser):
    """Te same operacje w PostgreSQL: katalog z pg_catalog, jedna baza na połączenie."""

    dialect = "postgres"
    empty_row = "DEFAULT VALUES"
    begin = ("BEGIN", "SET LOCAL lock_timeout = '10s'")

    @staticmethod
    def quote(name: str) -> str:
        return '"' + str(name).replace('"', '""').replace("%", "%%") + '"'

    def contains(self, column: str) -> str:
        return f"CAST({self.quote(column)} AS TEXT) ILIKE %s ESCAPE '!'"

    def _error(self, exc: Exception) -> DbError:
        return exc if isinstance(exc, DbError) else DbError(str(exc) or type(exc).__name__)

    def _find(self, table: str) -> tuple[int, str, str, str]:
        """(oid, schemat, nazwa, rodzaj) tabeli podanej tak, jak pokazuje ją lista."""
        rows = self._all(
            "SELECT c.oid, n.nspname, c.relname, c.relkind::text FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f') AND ((n.nspname = 'public' AND c.relname = %s) OR n.nspname || '.' || c.relname = %s) "
            "ORDER BY n.nspname <> 'public' LIMIT 1",
            [table, table],
        )
        if not rows:
            raise DbError(tr("node.db.no_table", name=table))
        return rows[0]

    def ref(self, db: str, table: str) -> str:
        _, schema, name, _ = self._find(table)
        return f"{self.quote(schema)}.{self.quote(name)}"

    def server(self) -> dict[str, Any]:
        version, user = self._all("SELECT current_setting('server_version'), current_user")[0]
        return {"version": f"PostgreSQL {version}", "user": user, "dialect": self.dialect}

    def databases(self) -> list[dict[str, Any]]:
        """Liczbę tabel znamy tylko dla bazy, z którą jesteśmy połączeni."""
        rows = self._all(
            "SELECT datname, CASE WHEN has_database_privilege(datname, 'CONNECT') THEN pg_database_size(oid) ELSE 0 END, datname = current_database() "
            "FROM pg_database WHERE datallowconn AND NOT datistemplate ORDER BY datname"
        )
        here = len(self.tables(self.default_db))
        return [{"name": name, "tables": here if current else None, "size": int(size or 0), "system": name == "postgres" and not current and len(rows) > 1}
                for name, size, current in rows]  # fmt: skip

    def tables(self, db: str) -> list[dict[str, Any]]:
        rows = self._all(
            "SELECT n.nspname, c.relname, c.relkind::text, c.reltuples::bigint, pg_total_relation_size(c.oid), obj_description(c.oid, 'pg_class') "
            "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f') "
            "AND n.nspname <> 'information_schema' AND n.nspname !~ '^pg_' ORDER BY n.nspname <> 'public', n.nspname, c.relname"
        )
        return [
            {"name": name if schema == "public" else f"{schema}.{name}", "view": kind in "vm", "engine": "", "rows": None if kind == "v" or count < 0 else count,
             "size": int(size or 0), "collation": "", "comment": comment or ""}
            for schema, name, kind, count, size, comment in rows
        ]  # fmt: skip

    def columns(self, db: str, table: str) -> list[dict[str, Any]]:
        oid = self._find(table)[0]
        rows = self._all(
            "SELECT a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull, pg_get_expr(d.adbin, d.adrelid), a.attidentity::text, "
            "col_description(a.attrelid, a.attnum::int), "
            "(SELECT string_agg(CASE WHEN i.indisprimary THEN 'P' WHEN i.indisunique AND i.indnatts = 1 THEN 'U' ELSE 'M' END, '') "
            "FROM pg_index i WHERE i.indrelid = a.attrelid AND a.attnum = ANY (i.indkey::int2[])) "
            "FROM pg_attribute a LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum "
            "WHERE a.attrelid = %s AND a.attnum > 0 AND NOT a.attisdropped ORDER BY a.attnum",
            [oid],
        )
        return [
            {"name": name, "type": kind, "null": not required, "default": default, "extra": "identity" if identity else "", "comment": comment or "",
             "key": "PRI" if "P" in (keys or "") else "UNI" if "U" in (keys or "") else "MUL" if keys else ""}
            for name, kind, required, default, identity, comment, keys in rows
        ]  # fmt: skip

    def indexes(self, db: str, table: str) -> list[dict[str, Any]]:
        rows = self._all(
            "SELECT c.relname, x.indisprimary, x.indisunique, m.amname, pg_get_indexdef(x.indexrelid, k, true) FROM pg_index x "
            "JOIN pg_class c ON c.oid = x.indexrelid JOIN pg_am m ON m.oid = c.relam CROSS JOIN LATERAL generate_series(1, x.indnatts::int) AS k "
            "WHERE x.indrelid = %s ORDER BY NOT x.indisprimary, c.relname, k",
            [self._find(table)[0]],
        )
        out: dict[str, dict[str, Any]] = {}
        for name, primary, unique, kind, column in rows:
            item = out.setdefault(name, {"name": "PRIMARY" if primary else name, "unique": unique, "type": kind.upper(), "columns": []})
            item["columns"].append(column)
        return list(out.values())

    def create_sql(self, db: str, table: str) -> str:
        """PostgreSQL nie ma SHOW CREATE TABLE; definicję oddaje tylko dla widoków."""
        oid, _, _, kind = self._find(table)
        return self._all("SELECT pg_get_viewdef(%s::oid, true)", [oid])[0][0] or "" if kind in "vm" else ""

    def _estimate(self, db: str, table: str) -> int | None:
        count = self._all("SELECT reltuples::bigint FROM pg_class WHERE oid = %s", [self._find(table)[0]])[0][0]
        return count if count >= 0 else None

    def query(self, sql: str, max_rows: int = 500, cell_limit: int = 2000) -> dict[str, Any]:
        out = super().query(sql, max_rows, cell_limit)
        if out["error"] and out["results"] and not re.search(r"\bcommit\b", sql, re.IGNORECASE):  # cały tekst to jedna transakcja
            out["error"] += " " + tr("node.db.rolled_back")
        return out


# --- demonstracja (tryb atrapy Dockera) ----------------------------------------------------------


class _DemoCursor:
    """Kursor SQLite z parametrami w stylu PyMySQL (%s, %%)."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._cur = conn.cursor()
        self._pending: list[str] = []

    @property
    def description(self) -> Any:
        return self._cur.description

    @property
    def rowcount(self) -> int:
        return self._cur.rowcount

    def execute(self, sql: str, args: tuple | None = None) -> None:
        if args is None:  # konsola: kilka instrukcji — kolejne wykonuje nextset()
            self._pending = _split_sqlite(sql)
            if not self._pending:
                raise DbError("Pusty tekst zapytania")
            self._cur.execute(self._pending.pop(0))
            return
        self._cur.execute(_PLACEHOLDER.sub(lambda m: "?" if m.group(1) == "s" else "%", sql), args)

    def nextset(self) -> bool:
        if not self._pending:
            return False
        self._cur.execute(self._pending.pop(0))
        return True

    def fetchall(self) -> list[tuple]:
        return self._cur.fetchall()

    def fetchmany(self, size: int) -> list[tuple]:
        return self._cur.fetchmany(size)

    def close(self) -> None:
        self._cur.close()


def _split_sqlite(sql: str) -> list[str]:
    """Instrukcje rozdzielone średnikami; średnik w cudzysłowie nie dzieli (sqlite3.complete_statement)."""
    out, buf = [], ""
    for part in sql.split(";"):
        buf = f"{buf};{part}" if buf else part
        if sqlite3.complete_statement(buf + ";"):
            if buf.strip():
                out.append(buf.strip())
            buf = ""
    if buf.strip():
        out.append(buf.strip())
    return out


class _DemoConn:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def cursor(self) -> _DemoCursor:
        return _DemoCursor(self._conn)

    def close(self) -> None:  # wspólna baza demo zostaje otwarta
        pass


class DemoBrowser(Browser):
    """Te same operacje na SQLite: dwie „bazy” jako dołączone schematy, katalog z sqlite_master i PRAGMA."""

    dialect = "sqlite"
    locking = ""
    empty_row = "DEFAULT VALUES"
    begin = ("BEGIN",)

    def server(self) -> dict[str, Any]:
        return {"version": f"SQLite {sqlite3.sqlite_version} (demo)", "user": "demo@localhost", "dialect": self.dialect}

    def databases(self) -> list[dict[str, Any]]:
        out = []
        for name in DEMO_SCHEMAS:
            count = self._all(f"SELECT COUNT(*) FROM {ident(name)}.sqlite_master WHERE type IN ('table', 'view')")[0][0]
            out.append({"name": name, "tables": int(count), "size": 0, "system": False})
        return out

    def _check_db(self, db: str) -> None:
        if db not in DEMO_SCHEMAS:
            raise DbError(f"(1049) Unknown database '{db}'")

    def tables(self, db: str) -> list[dict[str, Any]]:
        self._check_db(db)
        out = []
        for name, kind in self._all(f"SELECT name, type FROM {ident(db)}.sqlite_master WHERE type IN ('table', 'view') ORDER BY name"):
            count = self._all(f"SELECT COUNT(*) FROM {self.ref(db, name)}")[0][0]
            out.append({"name": name, "view": kind == "view", "engine": "SQLite", "rows": int(count), "size": 0, "collation": "", "comment": ""})
        return out

    def columns(self, db: str, table: str) -> list[dict[str, Any]]:
        self._check_db(db)
        rows = self._all(f"PRAGMA {ident(db)}.table_info({ident(table)})")
        if not rows:
            raise DbError(tr("node.db.no_table", name=table))
        return [{"name": name, "type": kind.lower(), "null": not notnull, "key": "PRI" if pk else "", "default": default,
                 "extra": "", "comment": ""} for _, name, kind, notnull, default, pk in rows]  # fmt: skip

    def indexes(self, db: str, table: str) -> list[dict[str, Any]]:
        out = []
        primary = [c["name"] for c in self.columns(db, table) if c["key"] == "PRI"]
        if primary:
            out.append({"name": "PRIMARY", "unique": True, "type": "BTREE", "columns": primary})
        for _, name, unique, *_ in self._all(f"PRAGMA {ident(db)}.index_list({ident(table)})"):
            if name.startswith("sqlite_autoindex"):
                continue
            cols = [row[2] for row in self._all(f"PRAGMA {ident(db)}.index_info({ident(name)})")]
            out.append({"name": name, "unique": bool(unique), "type": "BTREE", "columns": cols})
        return out

    def create_sql(self, db: str, table: str) -> str:
        rows = self._all(f"SELECT sql FROM {ident(db)}.sqlite_master WHERE name = %s", [table])
        return rows[0][0] if rows else ""

    def _estimate(self, db: str, table: str) -> int | None:
        return None


DEMO_SCHEMAS = ("nextcloud", "wordpress")
_demo_lock = threading.Lock()
_demo: sqlite3.Connection | None = None


def _seed_demo() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
    for name in DEMO_SCHEMAS:
        conn.execute(f"ATTACH DATABASE ':memory:' AS {name}")
    conn.executescript(
        """
        CREATE TABLE nextcloud.oc_users (uid VARCHAR(64) PRIMARY KEY, displayname VARCHAR(64), password VARCHAR(255) NOT NULL, quota VARCHAR(16));
        CREATE TABLE nextcloud.oc_filecache (fileid INTEGER PRIMARY KEY, storage INTEGER NOT NULL, path VARCHAR(4000), mimetype VARCHAR(64),
                                             size BIGINT NOT NULL DEFAULT 0, mtime BIGINT NOT NULL, etag VARCHAR(40));
        CREATE INDEX nextcloud.fs_storage_path ON oc_filecache (storage, path);
        CREATE TABLE nextcloud.oc_appconfig (appid VARCHAR(32) NOT NULL, configkey VARCHAR(64) NOT NULL, configvalue TEXT,
                                             PRIMARY KEY (appid, configkey));
        CREATE TABLE wordpress.wp_posts (ID INTEGER PRIMARY KEY, post_author INTEGER NOT NULL DEFAULT 0, post_date DATETIME NOT NULL,
                                         post_title TEXT NOT NULL, post_content TEXT, post_status VARCHAR(20) NOT NULL DEFAULT 'publish', thumbnail BLOB);
        CREATE INDEX wordpress.type_status_date ON wp_posts (post_status, post_date);
        CREATE TABLE wordpress.wp_options (option_id INTEGER PRIMARY KEY, option_name VARCHAR(191) NOT NULL UNIQUE, option_value TEXT,
                                           autoload VARCHAR(20) NOT NULL DEFAULT 'yes');
        CREATE TABLE wordpress.wp_users (ID INTEGER PRIMARY KEY, user_login VARCHAR(60) NOT NULL, user_email VARCHAR(100), user_registered DATETIME);
        CREATE VIEW wordpress.wp_published AS SELECT ID, post_title, post_date FROM wp_posts WHERE post_status = 'publish';
        """
    )
    users = [("admin", "Administrator", "5GB"), ("ola", "Ola Nowak", "1GB"), ("marek", "Marek Kowalski", None), ("gosc", None, "none")]
    conn.executemany("INSERT INTO nextcloud.oc_users VALUES (?, ?, ?, ?)", [(u, d, "3|$argon2id$v=19$m=65536,t=4,p=1$" + u * 4, q) for u, d, q in users])
    mimes = ["httpd/unix-directory", "image/jpeg", "application/pdf", "text/plain", "video/mp4"]
    conn.executemany(
        "INSERT INTO nextcloud.oc_filecache VALUES (?, ?, ?, ?, ?, ?, ?)",
        [(i, 1 + i % 3, f"files/{['Zdjęcia', 'Dokumenty', 'Muzyka'][i % 3]}/plik-{i:03d}.{['', 'jpg', 'pdf', 'txt', 'mp4'][i % 5]}",
          mimes[i % 5], (i * 7919) % 50_000_000, 1_760_000_000 + i * 3600, f"{i:08x}") for i in range(1, 238)],
    )  # fmt: skip
    conn.executemany(
        "INSERT INTO nextcloud.oc_appconfig VALUES (?, ?, ?)",
        [("core", "installedat", "1726000000.1"), ("core", "vendor", "nextcloud"), ("files", "enabled", "yes"),
         ("theming", "name", "Chmura"), ("theming", "color", "#0082c9"), ("activity", "enabled", "yes")],
    )  # fmt: skip
    long_text = "Lorem ipsum dolor sit amet, consectetur adipiscing elit. " * 30
    conn.executemany(
        "INSERT INTO wordpress.wp_posts VALUES (?, ?, ?, ?, ?, ?, ?)",
        [(i, 1 + i % 2, f"2026-{1 + i % 10:02d}-{1 + i % 27:02d} 1{i % 10}:00:00", f"Wpis numer {i}", long_text if i % 4 == 0 else f"Treść wpisu {i}",
          "draft" if i % 7 == 0 else "publish", bytes([0x89, 0x50, 0x4E, 0x47, i % 256]) if i % 3 == 0 else None) for i in range(1, 64)],
    )  # fmt: skip
    conn.executemany(
        "INSERT INTO wordpress.wp_options (option_name, option_value, autoload) VALUES (?, ?, ?)",
        [("siteurl", "https://blog.example.com", "yes"), ("blogname", "Blog demo", "yes"), ("admin_email", "admin@example.com", "yes"),
         ("active_plugins", 'a:2:{i:0;s:19:"akismet/akismet.php";i:1;s:9:"hello.php";}', "yes"), ("cron", None, "no")],
    )  # fmt: skip
    conn.executemany(
        "INSERT INTO wordpress.wp_users VALUES (?, ?, ?, ?)",
        [(1, "admin", "admin@example.com", "2026-01-10 08:00:00"), (2, "redaktor", None, "2026-03-02 12:30:00")],
    )
    return conn


@contextmanager
def demo_session() -> Iterator[Browser]:
    global _demo
    with _demo_lock:
        if _demo is None:
            _demo = _seed_demo()
        yield DemoBrowser(_DemoConn(_demo))
