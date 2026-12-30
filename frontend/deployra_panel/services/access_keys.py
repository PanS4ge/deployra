"""Stałe klucze listy dostępu: program, skrypt albo link w kodzie wchodzi na stronę bez logowania.

Klucz działa do usunięcia i należy do jednej listy, czasem tylko do wybranych adresów. Idzie w nagłówku `X-Deployra-Key`
albo w adresie (`?dpl_key=…`), a bramka wycina go, zanim żądanie trafi do aplikacji. W bazie jest sam skrót, więc pełny
klucz widać raz, przy tworzeniu.
"""

from __future__ import annotations

import hashlib
import re
import secrets
import time
from typing import Any

from deployra_common import openpaths

from ..db import now
from ..i18n import t

SINCE = (5, 4, 0)  # od tej wersji bramka zna klucze i adresy bez zabezpieczeń
PREFIX, LIMIT = "dpl_key_", 50
WHO = "(key)"  # wejście na klucz w X-Deployra-User; nawiasów nie może mieć żaden login
_PARAM = re.compile(r"(?:^|&)dpl_key=([^&]*)")


def _hash(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def listing(panel: Any, acl_id: int) -> list[dict]:
    return panel.db.fetchall("SELECT * FROM access_keys WHERE acl_id = ? ORDER BY id", [acl_id])


def create(panel: Any, acl_id: int, name: str, paths: str = "") -> str:
    """Nowy klucz (jedyny moment, gdy jest znany w całości)."""
    name = name.strip()[:60]
    if not name:
        raise ValueError(t("access.key_need_name"))
    if len(listing(panel, acl_id)) >= LIMIT:
        raise ValueError(t("access.key_limit", limit=LIMIT))
    raw = PREFIX + secrets.token_urlsafe(32)
    panel.db.insert("access_keys", acl_id=acl_id, name=name, hint=raw[len(PREFIX):][:4], key_hash=_hash(raw), paths=openpaths.parse(paths), created_at=now())
    return raw


def delete(panel: Any, acl_id: int, key_id: int) -> str | None:
    """Usuwa klucz listy i zwraca jego nazwę; od razu przestaje działać."""
    row = panel.db.get("access_keys", key_id)
    if not row or row["acl_id"] != acl_id:
        return None
    panel.db.delete("access_keys", key_id)
    return row["name"]


def delete_all(panel: Any, acl_id: int) -> None:
    panel.db.execute("DELETE FROM access_keys WHERE acl_id = ?", [acl_id])


def valid(panel: Any, acl: dict, uri: str, header: str | None, ip: str) -> bool:
    """Czy żądanie ma klucz tej listy, który obejmuje ten adres. `uri` to surowy adres żądania z bramki."""
    given = [header] if header else _PARAM.findall(uri.partition("?")[2])
    if len(given) != 1 or not given[0].startswith(PREFIX) or len(given[0]) > 100:
        return False
    row = panel.db.fetchone("SELECT * FROM access_keys WHERE key_hash = ?", [_hash(given[0])])
    if not row or row["acl_id"] != acl["id"] or (row.get("paths") and not openpaths.matches(row["paths"], uri)):
        return False
    if time.time() - (row.get("last_used_at") or 0) > 60:  # bez zapisu przy każdym żądaniu
        panel.db.update("access_keys", row["id"], last_used_at=time.time(), last_used_ip=ip[:64])
    return True
