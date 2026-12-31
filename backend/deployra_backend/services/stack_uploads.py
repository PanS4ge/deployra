"""Pliki użytkownika obok compose.yml: kontekst budowania (`build: .`), konfiguracja i dane montowane przez `./ścieżka`.

Wgranie dokłada i nadpisuje pliki, ale niczego nie kasuje — w tym samym katalogu leżą dane kontenerów (`./dane:/data`).
"""

from __future__ import annotations

import shutil
import zipfile
from pathlib import Path
from typing import Any

from deployra_common.i18n import tr
from deployra_common.jobs import JobFailed

from . import compose, static_sites

RESERVED = {compose.COMPOSE_FILE, compose.OVERRIDE_FILE, compose.ENV_FILE, compose.CHANGED_FILE, compose.FITTED_FILE, compose.OFF_FILE, compose.GIT_FILE}  # te pliki pisze Deployra
MAX_LISTED = 200


def open_target(root: Path, parts: tuple[str, ...], keep_link: bool = False) -> Path:
    """Ścieżka docelowa wewnątrz stacka; dowiązanie zostawione przez kontener nie może wyprowadzić zapisu na hosta."""
    folder = root
    for part in parts[:-1]:
        folder = folder / part
        if folder.is_symlink() or (folder.exists() and not folder.is_dir()):
            raise JobFailed(tr("node.zip.unsafe", name="/".join(parts)))
        folder.mkdir(exist_ok=True)
    target = folder / parts[-1]
    if target.is_symlink():
        if not keep_link:
            target.unlink()
    elif target.is_dir():
        raise JobFailed(tr("node.zip.unsafe", name="/".join(parts)))
    return target


def add_zip(stacks_dir: Path, name: str, archive: Path, max_total: int, flatten: bool) -> int:
    """Rozpakowuje ZIP do katalogu stacka. `flatten` pomija jedyny katalog nadrzędny (np. `projekt-main/` z GitHuba)."""
    root = stacks_dir / compose.check_name(name)
    with zipfile.ZipFile(archive) as source:
        members = [(i, n.parts) for i, n in static_sites._safe_members(source, max_total) if not i.is_dir() and n.parts]
        if flatten and all(len(parts) > 1 for _, parts in members):
            members = [(i, parts[1:]) for i, parts in members]
        members = [(i, parts) for i, parts in members if not (len(parts) == 1 and parts[0] in RESERVED)]
        if not members:
            raise JobFailed(tr("node.zip.empty"))
        root.mkdir(parents=True, exist_ok=True)
        for info, parts in members:
            with source.open(info) as src, open(open_target(root, parts), "wb") as dst:
                shutil.copyfileobj(src, dst, 1 << 20)
    (root / compose.CHANGED_FILE).touch()
    return len(members)


def list_files(stacks_dir: Path, name: str) -> dict[str, Any]:
    """Pliki stacka bez tych, które pisze Deployra (najwyżej MAX_LISTED — katalog z danymi bywa ogromny)."""
    root = stacks_dir / compose.check_name(name)
    found: list[dict[str, Any]] = []
    for folder, dirs, files in root.walk(on_error=lambda exc: None):
        dirs.sort()
        for item in sorted(files):
            path = folder / item
            if folder == root and item in RESERVED:
                continue
            if len(found) >= MAX_LISTED:
                return {"files": found, "more": True}
            try:
                found.append({"path": path.relative_to(root).as_posix(), "size": path.lstat().st_size})
            except OSError:
                continue
    return {"files": found, "more": False}
