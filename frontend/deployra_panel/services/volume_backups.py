"""Kopie danych aplikacji i stacków: harmonogram (cron), retencja, przywracanie, próba odtworzenia — do magazynu kopii panelu
(S3/R2, SFTP, FTP, dysk).

Węzeł pakuje dane tak jak przy przenoszeniu (`/api/apps/<slug>/export` albo `/api/stacks/<nazwa>/export`: wolumeny, pliki
strony, katalog stacka), panel pobiera paczkę, szyfruje ją i wysyła do magazynu. Przywracanie: pobranie, odszyfrowanie, wgranie
paczki na węzeł, zatrzymanie, `/import`, start. Próba odtworzenia kończy się na rozpakowaniu na bok i porównaniu z tym, co kopia zapisała.

Harmonogram stacka ma w `app_id` ujemny numer wiersza z tabeli `stacks`.

Szyfrowanie strumieniowe AES-256-GCM w kawałkach po 1 MiB, klucz wyprowadzony z `secret.key` panelu. Każdy kawałek ma
własny nonce i w danych uwierzytelnianych numer oraz znacznik „ostatni” — podmiana kolejności, usunięcie kawałka albo
obcięcie pliku wychodzą przy odszyfrowaniu. Bez `secret.key` (np. po utracie panelu) kopii nie da się odczytać —
dlatego `secret.key` trzeba mieć w osobnej, bezpiecznej kopii.
"""

from __future__ import annotations

import asyncio
import io
import os
import re
import secrets
import shutil
import tempfile
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from loguru import logger

from deployra_common.client import RemoteError
from deployra_common.jobs import Job, JobFailed

from ..db import now
from ..i18n import t
from . import relay, stack_git, stack_rows
from .cron import matches, validate

MAGIC = b"DPLVB1\n"
CHUNK = 1 << 20
MAX_BYTES = 2 << 30  # powyżej 2 GiB lepiej kopia po stronie węzła albo dysku
RESERVE = 200 * 1024**2  # tyle zostaje wolne na dysku panelu
NAME = re.compile(r"^v(\d+)_(\d{8}-\d{6})\.dvb$")
LAST_FIRED: dict[int, int] = {}
SINCE = (6, 0, 0)  # węzeł: kopie stacków i próba odtworzenia
CHECK_EVERY, CHECK_AGAIN = 7 * 86400 - 3600, 20 * 3600  # po udanej próbie co tydzień, po nieudanej przy następnej kopii
TESTING: dict[int, Job] = {}
RUNNING: dict[int, Job] = {}


class BackupError(Exception):
    pass


# --- szyfrowanie ------------------------------------------------------------------------------------


def _key(panel: Any) -> bytes:
    return panel.sealer.derive("volume-backup")


def _aad(index: int, last: bool) -> bytes:
    return MAGIC + index.to_bytes(4, "big") + (b"\x01" if last else b"\x00")


class SealedFile:
    """Szyfruje to, co przychodzi, od razu do pliku: otwarte dane nigdy nie leżą na dysku panelu ani w całości w pamięci."""

    def __init__(self, panel: Any, out: Any) -> None:
        self.aes, self.base, self.out = AESGCM(_key(panel)), secrets.token_bytes(8), out
        self.buffer, self.index, self.size = bytearray(), 0, 0
        out.write(MAGIC + self.base)

    def _put(self, chunk: bytes, last: bool) -> None:
        sealed = self.aes.encrypt(self.base + self.index.to_bytes(4, "big"), chunk, _aad(self.index, last))
        self.out.write(len(sealed).to_bytes(4, "big") + (b"\x01" if last else b"\x00") + sealed)
        self.index += 1

    def write(self, data: bytes) -> None:
        self.size += len(data)
        self.buffer += data
        while len(self.buffer) > CHUNK:  # ostatni kawałek zapisuje dopiero finish
            self._put(bytes(self.buffer[:CHUNK]), False)
            del self.buffer[:CHUNK]

    def finish(self) -> int:
        self._put(bytes(self.buffer), True)
        return self.size


def encrypt_file(panel: Any, source: Path, target: Path) -> int:
    with open(source, "rb") as src, open(target, "wb") as out:
        sealed = SealedFile(panel, out)
        while chunk := src.read(CHUNK):
            sealed.write(chunk)
        return sealed.finish()


def decrypt_to(panel: Any, data: bytes | Path, target: Path) -> int:
    with open(data, "rb") if isinstance(data, Path) else io.BytesIO(data) as src, open(target, "wb") as out:
        head = src.read(len(MAGIC) + 8)
        if not head.startswith(MAGIC) or len(head) < len(MAGIC) + 8:
            raise BackupError(t("vbackup.bad_file"))
        aes, base = AESGCM(_key(panel)), head[len(MAGIC):]
        index, size, finished = 0, 0, False
        while mark := src.read(5):
            if finished or len(mark) < 5:
                raise BackupError(t("vbackup.bad_file"))
            length, last = int.from_bytes(mark[:4], "big"), mark[4] == 1
            if length > CHUNK + 16:
                raise BackupError(t("vbackup.bad_file"))
            sealed = src.read(length)
            if len(sealed) != length:
                raise BackupError(t("vbackup.truncated"))
            try:
                plain = aes.decrypt(base + index.to_bytes(4, "big"), sealed, _aad(index, last))
            except Exception as exc:  # noqa: BLE001 — InvalidTag: inny klucz albo zmienione dane
                raise BackupError(t("vbackup.bad_key")) from exc
            out.write(plain)
            size, index, finished = size + len(plain), index + 1, last
    if not finished:
        raise BackupError(t("vbackup.truncated"))
    return size


def _need_room(folder: Path, need: int) -> None:
    """Dysk panelu bywa mały; pełny zatrzymałby cały panel, bo leży na nim także baza."""
    free = shutil.disk_usage(folder).free
    if free < need + RESERVE:
        from .migrate import _human

        raise JobFailed(t("vbackup.no_space", free=_human(free), need=_human(need + RESERVE)))


@asynccontextmanager
async def _turn(panel: Any, job: Job, node_id: int) -> AsyncIterator[None]:
    """Na jednym węźle pakuje się jedna kopia naraz; harmonogramy z tą samą godziną ustawiają się w kolejce."""
    lock = panel.turns[f"backup:{node_id}"]
    if lock.locked():
        job.log(t("vbackup.waiting"))
    async with lock:
        yield


# --- harmonogramy -----------------------------------------------------------------------------------


def schedule_for(panel: Any, app_id: int) -> dict | None:
    return panel.db.fetchone("SELECT * FROM volume_backups WHERE app_id = ?", [app_id])


def save(panel: Any, app_id: int, cron: str, retention: Any, stop_app: bool, enabled: bool, verify: bool = True, folders: list[str] | None = None) -> int:
    """`folders` — foldery hosta w kopii stacka; None zostawia zapisane."""
    cron = cron.strip()
    try:
        validate(cron)
    except ValueError as exc:
        raise ValueError(t("vbackup.bad_cron", error=exc)) from None
    keep = max(1, min(int(retention or 7), 365))
    existing = schedule_for(panel, app_id)
    values: dict[str, Any] = {"cron": cron, "retention": keep, "stop_app": int(stop_app), "enabled": int(enabled), "verify": int(verify)}
    if folders is not None:
        values["folders"] = folders
    if existing:
        panel.db.update("volume_backups", existing["id"], **values)
        return existing["id"]
    return panel.db.insert("volume_backups", app_id=app_id, created_at=now(), **values)


def folder(app: dict) -> str:
    return f"volumes/{re.sub(r'[^A-Za-z0-9._-]+', '-', app['slug'])}"


@dataclass
class Source:
    """Czyje dane kopiujemy: aplikacja albo stack."""

    panel: Any
    sched: dict[str, Any]
    row: dict[str, Any]  # wiersz `apps` albo `stacks`
    node: dict[str, Any]

    @property
    def stack(self) -> bool:
        return self.sched["app_id"] < 0

    @property
    def name(self) -> str:
        return self.row["name"]

    @property
    def folder(self) -> str:
        return f"stacks/{self.row['name']}-{self.row['id']}" if self.stack else folder(self.row)

    @property
    def client(self) -> Any:
        return self.panel.node_client(self.node)

    def _spec(self) -> Any:
        from . import deploy

        return deploy.load(self.panel, self.row)[0]

    async def export(self, job: Job) -> dict[str, Any]:
        """Paczka na węźle; aplikacja zatrzymana na czas kopii rusza dopiero w `resume`, stack uruchamia z powrotem sam węzeł."""
        stop = bool(self.sched["stop_app"])
        if self.stack:
            path, body = stack_rows.api(self.row, "/export"), {"stop": stop, "folders": self.sched.get("folders") or []}
        else:
            spec = self._spec()
            path, body = f"/api/apps/{spec.slug}/export", {"spec": spec.model_dump(mode="json"), "stop": stop and self.row["status"] == "running"}
        return (await relay.start_and_follow(self.client, path, body, job, "  "))["result"]

    async def resume(self, job: Job) -> None:
        if self.stack or not (self.sched["stop_app"] and self.row["status"] == "running"):
            return
        try:
            await self._power(job, True)
        except (JobFailed, RemoteError, httpx.HTTPError) as exc:
            job.log(t("vbackup.restart_failed", error=getattr(exc, "detail", None) or exc))

    async def _power(self, job: Job, running: bool) -> None:
        spec = self._spec()
        await relay.start_and_follow(self.client, f"/api/apps/{spec.slug}/power", {"kind": spec.source.kind, "running": running}, job, "  ")

    async def put_back(self, job: Job, transfer: str) -> None:
        if self.stack:
            await relay.start_and_follow(self.client, stack_rows.api(self.row, "/import"), {"transfer": transfer}, job, "  ")
            await stack_git.restored(self.panel, self.row)
            return
        await self._power(job, False)
        try:
            await relay.start_and_follow(self.client, f"/api/apps/{self._spec().slug}/import", {"transfer": transfer}, job, "  ")
        finally:
            await self._power(job, True)


def source_of(panel: Any, sched: dict | None) -> Source | None:
    if not sched:
        return None
    row = panel.db.get("stacks", -sched["app_id"]) if sched["app_id"] < 0 else panel.db.get("apps", sched["app_id"])
    node = panel.node(row["node_id"]) if row else None
    return Source(panel, sched, row, node) if node else None


def stored(panel: Any, sched: dict) -> list[dict]:
    from .backup_storage import get_driver

    source = source_of(panel, sched)
    if not source:
        return []
    out = []
    for item in get_driver(panel).list_files(source.folder):
        match = NAME.match(item["name"])
        if match and int(match.group(1)) == sched["id"]:
            out.append({"name": item["name"], "size": item["size"], "stamp": match.group(2)})
    return sorted(out, key=lambda d: d["stamp"], reverse=True)


# --- kopia i przywracanie --------------------------------------------------------------------------


async def run(panel: Any, job: Job, sid: int) -> dict:
    sched = panel.db.get("volume_backups", sid)
    source = source_of(panel, sched)
    if not source:
        raise JobFailed(t("vbackup.no_app"))
    async with _turn(panel, job, source.node["id"]):
        return await _run(panel, job, sched, source)


async def _run(panel: Any, job: Job, sched: dict, source: Source) -> dict:
    from .backup_storage import get_driver
    from .migrate import _human

    sid, client = sched["id"], source.client
    job.log(t("vbackup.start", app=source.name, node=source.node["name"]))
    panel.db.update("volume_backups", sid, last_status="running", last_error=None)
    tmp_dir = panel.config.data_dir / "uploads"
    sealed = tempfile.NamedTemporaryFile(dir=tmp_dir, suffix=".dvb", delete=False).name
    transfer = None
    try:
        _check_node(source)
        try:
            exported = await source.export(job)
        finally:
            await source.resume(job)  # paczka już leży na węźle, więc aplikacja nie czeka na wysłanie kopii do magazynu
        transfer = exported["transfer"]
        await _thread(_need_room, tmp_dir, int(exported.get("size") or 0))
        size = 0
        with open(sealed, "wb") as out:
            target = SealedFile(panel, out)
            async with client.stream("GET", f"/api/transfers/{transfer}", timeout=httpx.Timeout(30.0, read=600.0)) as response:
                async for chunk in response.aiter_bytes(CHUNK):
                    size += len(chunk)
                    if size > MAX_BYTES:
                        raise JobFailed(t("vbackup.too_big", size=_human(MAX_BYTES)))
                    target.write(chunk)
            target.finish()
        job.log(t("vbackup.downloaded", size=_human(size)))
        name = f"v{sid}_{datetime.now().strftime('%Y%m%d-%H%M%S')}.dvb"
        driver = get_driver(panel)
        await _thread(driver.put, f"{source.folder}/{name}", Path(sealed))
        job.log(t("vbackup.uploaded", name=name))
        removed = 0
        for item in (await _thread(stored, panel, sched))[int(sched["retention"]):]:
            try:
                await _thread(driver.delete, f"{source.folder}/{item['name']}")
                removed += 1
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"Kopia wolumenów: nie usunięto {item['name']}: {exc}")
        if removed:
            job.log(t("vbackup.pruned", count=removed))
        panel.db.update("volume_backups", sid, last_status="ok", last_run_at=time.time(), last_size=size, last_error=None)
        panel.plugins.emit("backup.done", kind="volumes", name=source.name, file=name, size=size)
        if _check_due(sched):
            start_check(panel, sid)
        return {"name": name, "size": size}
    except (JobFailed, RemoteError, httpx.HTTPError, OSError, BackupError, ValueError) as exc:
        message = _message(exc)
        panel.db.update("volume_backups", sid, last_status="error", last_run_at=time.time(), last_error=message[:500])
        await _alert(panel, t("alerts.title.volume_backup_failed", name=source.name), message)
        raise JobFailed(message) from exc
    finally:
        _unlink(sealed)
        if transfer:
            try:
                await client.delete(f"/api/transfers/{transfer}")
            except (RemoteError, httpx.HTTPError):
                pass


def _check_node(source: Source) -> None:
    from .deploy import node_since

    if source.stack and not node_since(source.node, SINCE):
        raise JobFailed(t("guest.old_node", version=".".join(map(str, SINCE))))


def _message(exc: BaseException) -> str:
    return str(getattr(exc, "detail", None) or exc) or type(exc).__name__


async def _alert(panel: Any, title: str, message: str) -> None:
    from . import alerts
    from .notify import Message

    await alerts.event(panel, "volume_backup_failed", Message(title, message[:1500], "err"))


def _unlink(*paths: str) -> None:
    for path in paths:
        try:
            os.unlink(path)
        except OSError:
            pass


async def _to_node(panel: Any, source: Source, name: str) -> str:
    """Kopia z magazynu, odszyfrowana i wgrana na węzeł. Zwraca numer paczki."""
    from .backup_storage import get_driver

    folder = panel.config.data_dir / "uploads"
    plain = tempfile.NamedTemporaryFile(dir=folder, suffix=".tar", delete=False).name
    sealed = plain + ".dvb"
    try:
        size = next((item["size"] for item in await _thread(stored, panel, source.sched) if item["name"] == name), 0)
        await _thread(_need_room, folder, 2 * size)
        await _thread(get_driver(panel).fetch, f"{source.folder}/{name}", Path(sealed))
        await _thread(decrypt_to, panel, Path(sealed), Path(plain))
        _unlink(sealed)
        return (await source.client.upload_file("/api/transfers", plain, timeout=6 * 3600))["transfer"]
    except BackupError as exc:
        raise JobFailed(str(exc)) from exc
    finally:
        _unlink(plain, sealed)


def _named(sched: dict | None, name: str) -> bool:
    match = NAME.match(name or "")
    return bool(sched and match and int(match.group(1)) == sched["id"])


async def restore(panel: Any, job: Job, sid: int, name: str) -> dict:
    sched = panel.db.get("volume_backups", sid)
    source = source_of(panel, sched)
    if not source or not _named(sched, name):
        raise JobFailed(t("vbackup.no_backup"))
    _check_node(source)
    job.log(t("vbackup.restoring", name=name, app=source.name))
    await source.put_back(job, await _to_node(panel, source, name))
    job.log(t("vbackup.restored"))
    return {"restored": name}


# --- próba odtworzenia ------------------------------------------------------------------------------


def _check_due(sched: dict) -> bool:
    return bool(sched.get("verify")) and time.time() - (sched.get("test_at") or 0) > (CHECK_EVERY if sched.get("test_status") == "ok" else CHECK_AGAIN)


async def check(panel: Any, job: Job, sid: int, name: str | None = None) -> str:
    """Węzeł rozpakowuje kopię na bok i sprawdza każdą część. Działających danych nie rusza. Wynik: ok albo skipped, błąd to JobFailed."""
    from .deploy import node_since
    from .migrate import _human

    sched = panel.db.get("volume_backups", sid)
    source = source_of(panel, sched)
    if not source or (name is not None and not _named(sched, name)):
        raise JobFailed(t("vbackup.no_backup"))

    def record(status: str, message: str) -> str:
        panel.db.update("volume_backups", sid, test_at=time.time(), test_status=status, test_message=message[:500])
        return status

    if not node_since(source.node, SINCE):  # to nie wina kopii, więc bez alertu
        message = t("guest.old_node", version=".".join(map(str, SINCE)))
        job.log(message)
        return record("skipped", message)
    try:
        if name is None:
            items = await _thread(stored, panel, sched)
            if not items:
                raise JobFailed(t("vbackup.no_backup"))
            name = items[0]["name"]
        job.log(t("vbackup.testing", name=name))
        async with _turn(panel, job, source.node["id"]):
            transfer = await _to_node(panel, source, name)
            found = (await relay.start_and_follow(source.client, f"/api/transfers/{transfer}/verify", {}, job, "  "))["result"]
        if found.get("skipped"):  # na małym węźle nie ma gdzie rozpakować
            return record("skipped", found["skipped"])
        message = t("vbackup.test_result", files=found["files"], size=_human(found["size"]))
        job.log("✔ " + message)
        return record("ok", message)
    except Exception as exc:  # noqa: BLE001 — wynik trafia na kartę kopii i do alertów
        message = _message(exc)
        if isinstance(exc, RemoteError) and exc.status == 507:  # brak miejsca już przy wysyłaniu
            job.log(message)
            return record("skipped", message)
        record("error", message)
        await _alert(panel, t("vbackup.test_failed_title", name=source.name), message)
        raise JobFailed(message) from exc


def _alive(panel: Any, jobs: dict[int, Job], sid: int) -> Job | None:
    """Trwające zadanie harmonogramu. Pamięć, a nie baza: po restarcie panelu przerwana kopia nie może blokować następnych."""
    job = jobs.get(sid)
    return job if job and not job.done and panel.jobs.get(job.id) is job else None


def start_check(panel: Any, sid: int, name: str | None = None) -> Job:
    if job := _alive(panel, TESTING, sid):
        return job
    source = source_of(panel, panel.db.get("volume_backups", sid))
    TESTING[sid] = panel.jobs.start("volume_test", t("vbackup.test_job", name=source.name if source else "?"), lambda job: check(panel, job, sid, name))
    return TESTING[sid]


async def _thread(fn, *args):
    return await asyncio.to_thread(fn, *args)


def start(panel: Any, sid: int) -> Job:
    if job := _alive(panel, RUNNING, sid):
        return job
    source = source_of(panel, panel.db.get("volume_backups", sid))
    RUNNING[sid] = panel.jobs.start("volume_backup", t("vbackup.job", name=source.name if source else "?"), lambda job: run(panel, job, sid))
    return RUNNING[sid]


async def tick(panel: Any, when: datetime | None = None) -> list[int]:
    when = (when or datetime.now()).replace(second=0, microsecond=0)
    minute = int(when.timestamp() // 60)
    started = []
    for sched in panel.db.fetchall("SELECT * FROM volume_backups WHERE enabled = 1"):
        try:
            due = matches(sched["cron"], when)
        except ValueError:
            continue
        if not due or LAST_FIRED.get(sched["id"]) == minute or _alive(panel, RUNNING, sched["id"]):
            continue
        LAST_FIRED[sched["id"]] = minute
        if not source_of(panel, sched):  # aplikacja usunięta w starszej wersji zostawiała harmonogram
            continue
        start(panel, sched["id"])
        started.append(sched["id"])
    return started


# --- karta (aplikacja i stack) ----------------------------------------------------------------------


def restore_job(panel: Any, sched: dict | None, name: str) -> Job:
    source = source_of(panel, sched)
    if not source or not _named(sched, name):
        raise ValueError(t("vbackup.no_backup"))
    return panel.jobs.start("volume_restore", t("vbackup.restore_job", name=source.name), lambda job: restore(panel, job, sched["id"], name))  # type: ignore[index]


def test_job(panel: Any, sched: dict | None, name: str) -> Job:
    if not _named(sched, name):
        raise ValueError(t("vbackup.no_backup"))
    return start_check(panel, sched["id"], name)  # type: ignore[index]


async def card(panel: Any, owner_id: int) -> dict[str, Any]:
    """Harmonogram i lista kopii; magazyn, który nie odpowiada, nie zabiera formularza."""
    sched, items, error = schedule_for(panel, owner_id), [], None
    if sched:
        try:
            items = await _thread(stored, panel, sched)
        except Exception as exc:  # noqa: BLE001
            error = str(exc) or type(exc).__name__
    return {"sched": sched, "items": items, "error": error}


def save_form(panel: Any, owner_id: int, form: Any, folders: list[str] | None = None) -> None:
    save(panel, owner_id, str(form.get("cron") or "0 3 * * *"), form.get("retention"), bool(form.get("stop_app")), bool(form.get("enabled")),
         bool(form.get("verify")), folders)  # fmt: skip
