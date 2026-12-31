"""Przenoszenie bazy panelu między SQLite a własnym serwerem MySQL/MariaDB, bez ręcznego restartu.

1. nowa baza musi być bez tabel Deployry; zakładają je te same migracje co zwykle,
2. na czas kopiowania panel stoi (blokada bazy), więc nic, co ktoś w tym czasie zapisze, nie zginie między starą a nową,
3. liczby wierszy się zgadzają → panel przechodzi na nową bazę, a jej adres (zaszyfrowany kluczem panelu) trafia do `database.json`,
4. cokolwiek pójdzie źle → założone tabele znikają z nowej bazy, a panel dalej działa na starej.

Stara baza zostaje nietknięta jako kopia. `DEPLOYRA_DB` w środowisku wygrywa z plikiem. Usunięcie `database.json` z wolumenu panelu
i restart wracają do SQLite (na wypadek, gdyby MySQL przepadł).
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

from loguru import logger

from deployra_common.jobs import Job, JobFailed

from ..db import Database
from ..i18n import t

FILE = "database.json"
SQLITE_NAME = "deployra.sqlite"
BATCH = 500
START_TRIES, START_PAUSE = 12, 5  # po restarcie maszyny MySQL bywa gotowy później niż panel
SAFE_NAME = re.compile(r"^[A-Za-z0-9_$][A-Za-z0-9_$.-]{0,63}$")
HOST = re.compile(r"^(?=.{1,253}$)[A-Za-z0-9_]([A-Za-z0-9_.-]*[A-Za-z0-9_])?$|^[0-9A-Fa-f:.]{2,45}$")
SSL_MODES = ("", "require", "verify")
WIDER = re.compile(r"^(`\w+`\s+)(varchar\(\d+\)|int(?:\(\d+\))?)(.*)$", re.IGNORECASE)


# --- adres bazy ------------------------------------------------------------------------------------


def _stored(config: Any, sealer: Any) -> str | None:
    path = config.data_dir / FILE
    if config.db_pinned or not path.exists():
        return None
    return sealer.unseal(json.loads(path.read_text(encoding="utf-8")).get("url"))


def _remember(config: Any, sealer: Any, url: str | None) -> None:
    path = config.data_dir / FILE
    if url is None:
        path.unlink(missing_ok=True)
        return
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"url": sealer.seal(url)}), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(path)


def open_database(config: Any, sealer: Any) -> Database:
    url = _stored(config, sealer) or config.db_url
    if url.startswith("sqlite"):
        return Database(url)
    for attempt in range(1, START_TRIES + 1):
        try:
            return Database(url)
        except Exception as exc:  # noqa: BLE001 — każdy błąd połączenia: czekamy, a na końcu mówimy, co zrobić
            logger.warning(t("dbmove.start_wait", place=place(url), attempt=attempt, tries=START_TRIES, error=str(exc)[:200]))
            if attempt == START_TRIES:
                if not config.db_pinned:
                    logger.error(t("dbmove.start_failed", file=str(config.data_dir / FILE)))
                raise
            time.sleep(START_PAUSE)
    raise AssertionError("nieosiągalne")


def place(url: str) -> str:
    """Adres bazy bez użytkownika i hasła, do pokazania."""
    parsed = urlparse(url)
    if parsed.scheme == "sqlite":
        return Path(url[len("sqlite:///") :]).name
    return f"{parsed.hostname}:{parsed.port or 3306}{parsed.path}"


def url_from_form(form: Any) -> str:
    from .netguard import host_blocked

    host, name = str(form.get("host") or "").strip().strip("[]"), str(form.get("dbname") or "").strip()
    user, password = str(form.get("username") or "").strip(), str(form.get("password") or "")
    port, mode = str(form.get("port") or "3306").strip(), str(form.get("ssl") or "")
    if not HOST.match(host):
        raise ValueError(t("db.err_host"))
    if host_blocked(host):
        raise ValueError(t("net.blocked", host=host))
    if not port.isdigit() or not 1 <= int(port) <= 65535:
        raise ValueError(t("db.err_port"))
    if not user:
        raise ValueError(t("db.err_user"))
    if not SAFE_NAME.match(name):
        raise ValueError(t("dbmove.bad_name"))
    where = f"[{host}]" if ":" in host else host
    return f"mysql://{quote(user, safe='')}:{quote(password, safe='')}@{where}:{port}/{quote(name, safe='')}" + (f"?ssl={mode}" if mode in SSL_MODES[1:] else "")


# --- sprawdzenie ------------------------------------------------------------------------------------


def _names(db: Database) -> set[str]:
    if db.dialect == "sqlite":
        rows = db.fetchall("SELECT name AS name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")
    else:
        rows = db.fetchall("SELECT table_name AS name FROM information_schema.tables WHERE table_schema = DATABASE()")
    return {str(row["name"]) for row in rows}


def _ours(db: Database) -> set[str]:
    return {*db.tables(), "schema_version"} & _names(db)


def _readable(exc: Exception) -> str:
    """Błąd PyMySQL to (numer, tekst); dla człowieka wystarczy tekst."""
    return str(exc.args[1] if len(exc.args) > 1 else exc)[:300]


def connect(url: str) -> Database:
    """Połączenie z nową bazą po sprawdzeniu, że jest pusta i że konto może w niej zakładać tabele."""
    try:
        db = Database(url)
    except Exception as exc:  # noqa: BLE001 — zła nazwa, hasło, port, brak bazy
        raise ValueError(t("dbmove.no_connection", place=place(url), error=_readable(exc))) from exc
    try:
        if taken := _ours(db):
            raise ValueError(t("dbmove.not_empty", count=len(taken)))
        try:
            db.execute("CREATE TABLE deployra_probe (id INTEGER NOT NULL)")
            db.execute("ALTER TABLE deployra_probe ADD COLUMN note VARCHAR(8)")
            db.execute("CREATE INDEX idx_deployra_probe ON deployra_probe (note)")
            db.execute("DROP TABLE deployra_probe")
        except Exception as exc:
            raise ValueError(t("dbmove.no_rights", error=_readable(exc))) from exc
    except ValueError:
        db.close()
        raise
    return db


def version(db: Database) -> str:
    return str(db.scalar("SELECT VERSION() AS v" if db.dialect == "mysql" else "SELECT sqlite_version() AS v"))


def overview(panel: Any) -> dict[str, Any]:
    db = panel.db
    names = sorted(_ours(db) - {"schema_version"})
    counts = {name: int(db.scalar(f"SELECT COUNT(*) FROM `{name}`") or 0) for name in names}
    if db.dialect == "sqlite":
        path = Path(db.url[len("sqlite:///") :])
        size = sum(p.stat().st_size for p in (path, path.with_name(path.name + "-wal")) if p.exists())
    else:
        size = int(db.scalar("SELECT SUM(data_length + index_length) FROM information_schema.tables WHERE table_schema = DATABASE()") or 0)
    top = sorted(counts.items(), key=lambda item: -item[1])[:6]
    return {"dialect": db.dialect, "place": place(db.url), "version": version(db), "size": size, "tables": len(names), "rows": sum(counts.values()), "top": top,
            "pinned": panel.config.db_pinned}  # fmt: skip


# --- kopiowanie --------------------------------------------------------------------------------------


def _columns(db: Database, table: str) -> list[str]:
    if db.dialect == "sqlite":
        return [row["name"] for row in db.fetchall(f"PRAGMA table_info(`{table}`)")]
    rows = db.fetchall("SELECT column_name AS name FROM information_schema.columns WHERE table_schema = DATABASE() AND table_name = ? ORDER BY ordinal_position", [table])
    return [str(row["name"]) for row in rows]


def _batches(db: Database, table: str, columns: list[str]) -> Any:
    sql = f"SELECT {', '.join(f'`{c}`' for c in columns)} FROM `{table}`"
    if db.dialect == "mysql":
        import pymysql

        cur = db._conn.cursor(pymysql.cursors.SSCursor)  # po kawałku: historia pomiarów nie musi zmieścić się w pamięci
    else:
        cur = db._conn.cursor()
    try:
        cur.execute(sql)
        while rows := cur.fetchmany(BATCH):
            yield [tuple(row) for row in rows]
    finally:
        cur.close()


def _widen(src: Database, dst: Database, table: str) -> None:
    """SQLite nie pilnuje długości tekstu ani rozmiaru liczb, MySQL tak: kolumny, w których dane się nie zmieszczą, dostają większy typ."""
    if dst.dialect != "mysql":
        return
    create = next(value for key, value in dst.fetchone(f"SHOW CREATE TABLE `{table}`").items() if key.lower() == "create table")
    for line in create.splitlines()[1:]:
        found = WIDER.match(line.strip().rstrip(","))
        if not found:
            continue
        name, kind, rest = found.group(1).strip().strip("`"), found.group(2).lower(), found.group(3)
        if kind.startswith("varchar"):
            longest = int(src.scalar(f"SELECT MAX(LENGTH(`{name}`)) FROM `{table}`") or 0)
            if longest <= int(kind[8:-1]):
                continue
            bigger = f"varchar({longest + 60})" if longest < 700 else "mediumtext"
            if bigger == "mediumtext":  # tekst nie może mieć wartości domyślnej
                rest = re.sub(r"\s+DEFAULT\s+('[^']*'|\S+)", "", rest, flags=re.IGNORECASE)
        else:
            if "auto_increment" in rest.lower() or int(src.scalar(f"SELECT MAX(ABS(`{name}`)) FROM `{table}`") or 0) < 2**31:
                continue
            bigger = "bigint"
        dst.execute(f"ALTER TABLE `{table}` MODIFY COLUMN `{name}` {bigger}{rest}")


def copy(src: Database, dst: Database, skip: set[str] = frozenset()) -> dict[str, int]:
    """Kopiuje tabele panelu (bez `skip`) do zmigrowanej bazy; zwraca liczbę wierszy każdej tabeli."""
    if dst.dialect == "mysql":
        dst.execute("SET SESSION sql_mode = CONCAT(@@sql_mode, ',NO_AUTO_VALUE_ON_ZERO')")
    mark = "%s" if dst.dialect == "mysql" else "?"
    done: dict[str, int] = {}
    for table in sorted((_ours(src) & _ours(dst)) - {"schema_version"} - skip):
        columns = [c for c in _columns(src, table) if c in set(_columns(dst, table))]
        _widen(src, dst, table)
        dst.execute(f"DELETE FROM `{table}`")  # migracje mogły wstawić wiersze startowe
        sql = f"INSERT INTO `{table}` ({', '.join(f'`{c}`' for c in columns)}) VALUES ({', '.join([mark] * len(columns))})"
        count = 0
        try:
            with dst.transaction():
                for rows in _batches(src, table, columns):
                    dst._cursor().executemany(sql, rows)
                    count += len(rows)
        except Exception as exc:
            raise ValueError(t("dbmove.table_failed", table=table, error=_readable(exc))) from exc
        found = int(dst.scalar(f"SELECT COUNT(*) FROM `{table}`") or 0)
        if found != count:
            raise ValueError(t("dbmove.count_differs", table=table, wanted=count, found=found))
        done[table] = count
    return done


def _clean(db: Database) -> None:
    for table in _ours(db):
        db.execute(f"DROP TABLE `{table}`")


def _swap(panel: Any, target: Database, remember: str | None) -> dict[str, int]:
    """Pod blokadą: kopia, sprawdzenie i przejście na nową bazę. Wątki, które w tym czasie czegoś chcą od bazy, czekają."""
    source = panel.db
    with source._lock:
        target.migrate()
        counts = copy(source, target)
        _remember(panel.config, panel.sealer, remember)
        source.switch_to(target)
    return counts


def to_mysql(panel: Any, job: Job, url: str) -> dict[str, Any]:
    if panel.config.db_pinned:
        raise JobFailed(t("dbmove.pinned"))
    old = place(panel.db.url)
    job.log(t("dbmove.connecting", place=place(url)))
    try:
        target = connect(url)
    except ValueError as exc:
        raise JobFailed(str(exc)) from exc
    job.log(t("dbmove.copying"))
    started = time.time()
    try:
        counts = _swap(panel, target, url)
    except Exception as exc:
        try:
            _clean(target)
            target.close()
        except Exception as clean:  # noqa: BLE001 — np. zerwane połączenie; panel i tak został na starej bazie
            job.log(t("dbmove.clean_failed", error=_readable(clean)))
        raise JobFailed(t("dbmove.failed", error=str(exc) if isinstance(exc, ValueError) else _readable(exc))) from exc
    job.log(t("dbmove.done", place=place(url), tables=len(counts), rows=sum(counts.values()), seconds=round(time.time() - started, 1)))
    job.log(t("dbmove.old_kept", place=old))
    return {"rows": sum(counts.values())}


def to_sqlite(panel: Any, job: Job) -> dict[str, Any]:
    if panel.config.db_pinned:
        raise JobFailed(t("dbmove.pinned"))
    old, path = place(panel.db.url), panel.config.data_dir / SQLITE_NAME
    fresh = path.with_name("deployra-new.sqlite")
    for leftover in panel.config.data_dir.glob("deployra-new.sqlite*"):
        leftover.unlink()
    job.log(t("dbmove.copying"))
    target = Database(f"sqlite:///{fresh.as_posix()}")
    source = panel.db
    try:
        with source._lock:
            target.migrate()
            counts = copy(source, target)
            target.close()
            if path.exists():  # poprzednia baza SQLite zostaje jako kopia
                path.replace(path.with_name(f"deployra-{time.strftime('%Y%m%d-%H%M%S')}.sqlite"))
            fresh.replace(path)
            final = Database(f"sqlite:///{path.as_posix()}")
            _remember(panel.config, panel.sealer, None)
            source.switch_to(final)
    except Exception as exc:
        try:
            target.close()
        except Exception:  # noqa: BLE001 — już zamknięta
            pass
        raise JobFailed(t("dbmove.failed", error=str(exc) if isinstance(exc, ValueError) else _readable(exc))) from exc
    job.log(t("dbmove.done", place=SQLITE_NAME, tables=len(counts), rows=sum(counts.values()), seconds=0))
    job.log(t("dbmove.old_kept", place=old))
    return {"rows": sum(counts.values())}
