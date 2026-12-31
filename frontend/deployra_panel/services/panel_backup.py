"""Pełna kopia panelu w jednym pliku zaszyfrowanym hasłem: cała baza, klucz panelu i pliki wtyczek.

Klucz (`secret.key`) otwiera sekrety w bazie i kopie danych aplikacji, dlatego plik bez hasła nie istnieje. Wczytana kopia zastępuje stan
panelu w całości. W środku jest gzip z linijkami JSON (nagłówek, tabele z wierszami, pliki), składany po kawałku, bo panel ma mało pamięci. Kopię ze starszej wersji najpierw wczytujemy do pustej bazy z tamtej wersji i dopiero migrujemy, a z nowszej odrzucamy.
W kopii nie ma historii wykresów, sesji, zadań ani dziennika zdarzeń.
"""

from __future__ import annotations

import base64
import gzip
import io
import json
import os
import shutil
import tempfile
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
from loguru import logger

from .. import __version__
from ..db import Database, now
from ..i18n import t
from . import db_move

MAGIC = b"DEPLOYRA-BACKUP-1\n"
SUFFIX = ".dpb"
MIN_PASSWORD = 10
MAX_FILE, MAX_FILES, MAX_BACKUP = 5 * 1024**2, 20 * 1024**2, 100 * 1024**2
SFTP_KEY = "sftp_host_ed25519_key"
# chwilowe albo do odtworzenia z powrotem; reszta tabel, także przyszłych, trafia do kopii sama
SKIP = {"sessions", "forward_sessions", "login_attempts", "email_codes", "jobs", "node_samples", "app_samples", "monitor_checks", "node_hourly", "app_hourly",
        "monitor_hourly", "scheduled_task_runs", "vuln_cache", "audit_log", "mail_log"}  # fmt: skip
KEEP = {"audit_log", "mail_log"}  # wczytanie kopii nie zaciera śladów
KEPT_BEFORE = 3  # tyle plików „sprzed przywrócenia” zostaje w katalogu danych


def _aes(password: str, salt: bytes) -> AESGCM:
    return AESGCM(Scrypt(salt=salt, length=32, n=2**15, r=8, p=1).derive(password.encode()))


def is_full(raw: bytes) -> bool:
    return raw.startswith(MAGIC)


def check_password(password: str) -> str:
    if len(password) < MIN_PASSWORD:
        raise ValueError(t("fullbackup.short_password", count=MIN_PASSWORD))
    return password


# --- tworzenie ----------------------------------------------------------------------------------------


ROOTS = ("plugins", "plugin-data")


def _roots(panel: Any) -> dict[str, Path]:
    return {"plugins": Path(panel.plugins.user_dir), "plugin-data": panel.config.data_dir / "plugin-data"}


def _files(panel: Any) -> Iterator[tuple[str, Path]]:
    skipped, total = [], 0
    found = [(SFTP_KEY, panel.config.data_dir / SFTP_KEY)]
    for name, root in _roots(panel).items():
        found += [(f"{name}/{p.relative_to(root).as_posix()}", p) for p in sorted(root.rglob("*")) if "__pycache__" not in p.parts] if root.is_dir() else []
    for name, path in found:
        if not path.is_file() or path.is_symlink():
            continue
        size = path.stat().st_size
        if size > MAX_FILE or total + size > MAX_FILES:
            skipped.append(name)
            continue
        total += size
        yield name, path
    if skipped:
        logger.warning(t("fullbackup.skipped", files=", ".join(skipped[:10])))


def create(panel: Any, password: str) -> bytes:
    check_password(password)
    db, raw = panel.db, io.BytesIO()
    with gzip.open(raw, "wt", encoding="utf-8", newline="\n") as out:

        def line(item: Any) -> None:
            out.write(json.dumps(item, ensure_ascii=False) + "\n")

        with db._lock:  # wszystkie tabele z tej samej chwili
            line({"version": __version__, "schema": db.scalar("SELECT MAX(version) FROM schema_version"), "created_at": now(), "key": base64.b64encode(panel.sealer.key).decode()})
            for table in db.tables():
                if table in SKIP:
                    continue
                columns = db_move._columns(db, table)
                line({"table": table, "columns": columns})
                for rows in db_move._batches(db, table, columns):
                    line(rows)
        for name, path in _files(panel):
            line({"file": name, "data": base64.b64encode(path.read_bytes()).decode()})
    salt, nonce = os.urandom(16), os.urandom(12)
    return MAGIC + salt + nonce + _aes(password, salt).encrypt(nonce, raw.getbuffer(), MAGIC)


def filename() -> str:
    return f"deployra-backup-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S-%f')[:22]}{SUFFIX}"


# --- przywracanie --------------------------------------------------------------------------------------


def open_backup(raw: bytes, password: str) -> tuple[dict[str, Any], Iterator[Any]]:
    """(nagłówek, reszta linijek) po sprawdzeniu hasła i wersji."""
    start = len(MAGIC)
    if not is_full(raw) or not start + 44 < len(raw) < MAX_BACKUP:
        raise ValueError(t("msg.not_backup"))
    try:
        plain = _aes(password, raw[start : start + 16]).decrypt(raw[start + 16 : start + 28], memoryview(raw)[start + 28 :], MAGIC)
    except InvalidTag:
        raise ValueError(t("fullbackup.bad_password")) from None
    lines = map(json.loads, gzip.open(io.BytesIO(plain), "rt", encoding="utf-8"))
    head = next(lines)
    from ..migrations import MIGRATIONS

    if head["schema"] > MIGRATIONS[-1][0]:
        raise ValueError(t("fullbackup.newer", version=head["version"], current=__version__))
    return head, lines


def _load(path: Path, schema: int, lines: Iterator[Any], staging: Path) -> Database:
    """Kopia w osobnej bazie, doprowadzona do obecnej wersji; pliki czekają w `staging`."""
    db = Database(f"sqlite:///{path.as_posix()}")
    db.migrate(upto=schema)
    known, sql, use = set(db.tables()), "", []
    with db.transaction():
        for item in lines:
            if isinstance(item, list):
                if use:
                    db._cursor().executemany(sql, [[row[i] for i in use] for row in item])
            elif "table" in item:
                there = db_move._columns(db, item["table"]) if item["table"] in known else []
                use = [i for i, c in enumerate(item["columns"]) if c in there]
                if use:
                    db.execute(f"DELETE FROM `{item['table']}`")  # wiersze startowe z migracji
                    sql = f"INSERT INTO `{item['table']}` ({', '.join(f'`{item['columns'][i]}`' for i in use)}) VALUES ({', '.join('?' * len(use))})"
            else:
                _stage(staging, item["file"], base64.b64decode(item["data"]))
    db.migrate()
    return db


def _stage(staging: Path, name: str, content: bytes) -> None:
    root, parts = staging.resolve(), PurePosixPath(name).parts
    target = root.joinpath(*parts).resolve()
    if (name == SFTP_KEY or (len(parts) > 1 and parts[0] in ROOTS)) and target.is_relative_to(root / parts[0]):
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)


def _pairings(panel: Any) -> dict[str, dict[str, tuple]]:
    """Obecne klucze węzłów i bramek: kto sparował się na nowo po zrobieniu kopii, ma zostać podłączony."""
    out = {}
    for table in ("nodes", "gateway"):
        rows = [row for row in panel.db.all(table) if row.get("secret") and row.get("api_url") and row.get("status") in (None, "paired")]
        out[table] = {row["api_url"]: (panel.sealer.unseal_bytes(row["secret"]), row) for row in rows}
    return out


def _place_files(panel: Any, staging: Path) -> None:
    for name, target in ({SFTP_KEY: panel.config.data_dir / SFTP_KEY} | _roots(panel)).items():
        source = staging / name
        if source.is_dir():
            shutil.copytree(source, target, dirs_exist_ok=True)
        elif source.is_file():
            shutil.copyfile(source, target)
            try:
                os.chmod(target, 0o600)
            except OSError:
                pass


def _keep_current(panel: Any, password: str) -> None:
    """Stan sprzed przywrócenia, tym samym hasłem: pomyłkę da się cofnąć."""
    folder = panel.config.data_dir
    (folder / f"before-restore-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}{SUFFIX}").write_bytes(create(panel, password))
    for old in sorted(folder.glob(f"before-restore-*{SUFFIX}"))[:-KEPT_BEFORE]:
        old.unlink(missing_ok=True)


def restore(panel: Any, raw: bytes, password: str) -> dict[str, Any]:
    """Zastępuje stan panelu tym z kopii. Błąd w dowolnym miejscu zostawia panel taki, jaki był."""
    head, lines = open_backup(raw, password)
    if any(not job.done for job in panel.jobs.list()):
        raise ValueError(t("fullbackup.jobs_running"))
    if panel.has_users():
        _keep_current(panel, password)
    folder = Path(tempfile.mkdtemp(prefix="restore-", dir=panel.config.data_dir))
    source = None
    try:
        source = _load(folder / "panel.sqlite", head["schema"], lines, folder)
        counts = _swap(panel, source, base64.b64decode(head["key"]))
        _place_files(panel, folder)
    except Exception as exc:
        logger.exception("przywracanie kopii panelu")
        raise ValueError(t("msg.bad_backup", error=(str(exc) or type(exc).__name__)[:200])) from exc
    finally:
        if source is not None:
            source.close()
        shutil.rmtree(folder, ignore_errors=True)
    panel.forget_cached()
    return {"rows": sum(counts.values()), "created_at": head["created_at"], "version": head["version"]}


def _swap(panel: Any, source: Database, key: bytes) -> dict[str, int]:
    db, old_key = panel.db, panel.sealer.key
    with db._lock:
        for table in sorted(set(db.tables()) - SKIP):  # na MySQL zmiana kolumny zatwierdza transakcję, więc przed nią
            db_move._widen(source, db, table)
        paired = _pairings(panel)
        try:
            with db.transaction():
                counts = db_move.copy(source, db, skip=KEEP)
                panel.sealer.replace(key)
                for table, rows in paired.items():
                    empty = not source.scalar(f"SELECT COUNT(*) FROM {table}")
                    for url, (secret, row) in rows.items():
                        sealed = panel.sealer.seal(secret)
                        if db.fetchone(f"SELECT id FROM {table} WHERE api_url = ?", [url]):
                            db.execute(f"UPDATE {table} SET secret = ? WHERE api_url = ?", [sealed, url])
                        elif empty:  # np. węzeł z tej samej maszyny, a w kopii nie było żadnego
                            db.insert(table, **{k: v for k, v in row.items() if k not in ("id", "secret")}, secret=sealed)
        except BaseException:
            panel.sealer.replace(old_key)
            raise
    return counts


async def after(panel: Any, app: Any) -> dict[str, Any]:
    """Reszta panelu ma ruszyć na wczytanych danych bez restartu."""
    from fastapi.concurrency import run_in_threadpool

    from . import access_accounts, proxy_state, sftp_access

    await run_in_threadpool(access_accounts.migrate_legacy, panel)
    panel.plugins.stop()
    panel.plugins.discover()
    panel.plugins.start(app)
    await sftp_access.stop_gate(panel)
    await sftp_access.boot(panel)
    panel.drop_setup_code()
    return await proxy_state.push(panel)
