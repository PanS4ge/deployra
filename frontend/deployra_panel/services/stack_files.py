"""Pliki do docker-compose: pojedyncze pliki albo ZIP z formularza → katalog stacka na węźle (obok compose.yml)."""

from __future__ import annotations

import os
import re
import shutil
import tempfile
import zipfile
from typing import Any
from urllib.parse import quote

from fastapi.concurrency import run_in_threadpool

from ..i18n import t
from . import deploy

SINCE = (4, 3, 0)  # starszy węzeł nie ma gdzie przyjąć plików (zaktualizować przy wydaniu)
FIELD = "stack_files"
MAX_BYTES = 1024 * 1024 * 1024


def supported(node: dict[str, Any]) -> bool:
    return deploy.node_since(node, SINCE)


def since_text() -> str:
    return ".".join(map(str, SINCE))


def chosen(form: Any) -> list[Any]:
    return [f for f in form.getlist(FIELD) if getattr(f, "filename", "")]


def flatten(names: list[str], compose: str) -> bool:
    """Czy pominąć jedyny katalog z ZIP-a. `projekt-main/…` tak, ale `conf/…` nie, gdy compose odwołuje się do `./conf`."""
    tops = {n.replace("\\", "/").split("/", 1)[0] for n in names if not n.endswith("/")}
    if len(tops) != 1:
        return False
    top = re.escape(tops.pop())
    return not re.search(rf"""(?:\./|\b(?:build|context|env_file|file):\s*["']?){top}(?=["'/:\s]|$)""", compose)


def _pack(files: list[Any], path: str, compose: str) -> bool:
    """Zapisuje ZIP pod `path`; zwraca, czy węzeł ma go spłaszczyć. Jeden ZIP idzie bez zmian, reszta plików jest pakowana."""
    if sum(f.size or 0 for f in files) > MAX_BYTES:
        raise ValueError(t("msg.file_too_big_gb"))
    if len(files) == 1 and files[0].filename.lower().endswith(".zip"):
        files[0].file.seek(0)
        with open(path, "wb") as out:
            shutil.copyfileobj(files[0].file, out, 1 << 20)
        try:
            with zipfile.ZipFile(path) as archive:
                return flatten(archive.namelist(), compose)
        except zipfile.BadZipFile:
            raise ValueError(t("stacks.files_bad_zip")) from None
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for f in files:
            name = f.filename.replace("\\", "/").rsplit("/", 1)[-1]
            f.file.seek(0)
            with archive.open(zipfile.ZipInfo(name), "w", force_zip64=True) as out:
                shutil.copyfileobj(f.file, out, 1 << 20)
    return False


async def send(panel: Any, node: dict[str, Any], name: str, files: list[Any], compose: str, ep: str = "local") -> int:
    """Wysyła pliki na węzeł; zwraca ich liczbę. ValueError z tekstem dla użytkownika."""
    if not files:
        return 0
    if not supported(node):
        raise ValueError(t("stacks.files_old_node", node=node["name"], version=since_text()))
    fd, tmp = tempfile.mkstemp(suffix=".zip", dir=panel.config.data_dir / "uploads")
    os.close(fd)
    try:
        flat = await run_in_threadpool(_pack, files, tmp, compose)
        result = await panel.node_client(node).upload_file(f"/api/stack-files/{quote(name, safe='')}?flatten={int(flat)}&ep={quote(ep, safe='')}", tmp)
    finally:
        os.unlink(tmp)
    return (result or {}).get("files", 0)


async def listing(panel: Any, node: dict[str, Any], name: str, ep: str = "local") -> dict[str, Any]:
    """Pliki stacka do pokazania w formularzu; błąd węzła nie blokuje edycji."""
    if not supported(node):
        return {"files": [], "more": False}
    try:
        return await panel.node_client(node).get(f"/api/stack-files/{quote(name, safe='')}?ep={quote(ep, safe='')}")
    except Exception:  # noqa: BLE001
        return {"files": [], "more": False}
