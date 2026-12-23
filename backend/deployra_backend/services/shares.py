"""Pliki udostępniane linkiem (panel: `services/file_links.py`).

Węzeł trzyma samą treść w `/srv/deployra/shares/<id>`. Nazwę, hasło, limit pobrań i termin zna tylko panel, który też kasuje plik.
Plik przychodzi w kawałkach, więc duży nie musi się zmieścić ani w pamięci panelu, ani w limicie wielkości żądania bramki.
"""

from __future__ import annotations

import re
import secrets
import shutil
from pathlib import Path
from typing import Any

from deployra_common.i18n import tr

from .vitals import format_bytes

RESERVE = 512 * 1024 * 1024  # tyle wolnego dysku zostaje aplikacjom
_ID = re.compile(r"^[0-9a-f]{32}$")


def path_of(cfg: Any, share_id: str) -> Path:
    if not _ID.match(share_id):
        raise ValueError(tr("node.share.bad_id"))
    return cfg.srv_dir / "shares" / share_id


def existing(cfg: Any, share_id: str) -> Path:
    path = path_of(cfg, share_id)
    if not path.is_file():
        raise LookupError(tr("node.share.missing"))
    return path


def create(cfg: Any, size: int) -> str:
    """Zakłada pusty plik, o ile zapowiedziany rozmiar mieści się w limicie i na dysku."""
    limit = cfg.max_transfer_mb * 1024 * 1024
    if size > limit:
        raise ValueError(tr("node.share.too_big", limit=format_bytes(limit)))
    folder = cfg.srv_dir / "shares"
    folder.mkdir(parents=True, exist_ok=True)
    free = max(0, shutil.disk_usage(folder).free - RESERVE)
    if size > free:
        raise ValueError(tr("node.share.no_space", free=format_bytes(free), need=format_bytes(size)))
    share_id = secrets.token_hex(16)
    path_of(cfg, share_id).touch(mode=0o600)
    return share_id


def write(cfg: Any, share_id: str, offset: int, data: bytes) -> int:
    """Dopisuje kawałek i zwraca rozmiar pliku. Powtórzony po zerwanym połączeniu nadpisuje sam siebie, dziury nie zrobi."""
    path = existing(cfg, share_id)
    size = path.stat().st_size
    if not 0 <= offset <= size:
        raise ValueError(tr("node.share.bad_offset"))
    if offset + len(data) > cfg.max_transfer_mb * 1024 * 1024:
        raise ValueError(tr("node.share.too_big", limit=format_bytes(cfg.max_transfer_mb * 1024 * 1024)))
    with open(path, "r+b") as out:
        out.seek(offset)
        out.write(data)
        out.truncate()
    return offset + len(data)


def remove(cfg: Any, share_id: str) -> None:
    path_of(cfg, share_id).unlink(missing_ok=True)
