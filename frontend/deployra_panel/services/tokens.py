"""Tokeny dla programów, dwa osobne rodzaje:

- `dpl_mcp_…`: serwer MCP dla agentów AI, uprawnienia jak konto,
- `dpl_api_…`: API `/api/v1` dla skryptów i GitHub Actions, tylko zaznaczone rzeczy (`SCOPES`) i tylko wybrane aplikacje albo projekt.

Token jednego rodzaju nie działa w drugim. Żaden nie da więcej, niż ma teraz jego właściciel.
"""

from __future__ import annotations

import hashlib
import secrets
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..context import Panel

TOKEN_PREFIX = "dpl_mcp_"
API_PREFIX = "dpl_api_"
SCOPES = ("read", "deploy", "power", "logs", "metrics", "manage", "env", "backup", "proxy", "delete")


def hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def create_token(panel: Panel, name: str, user_id: int, permissions: str = "", days: int | None = None,
                 scopes: list[str] | None = None, app_ids: list[int] | None = None,
                 project_id: int | None = None) -> tuple[str, dict[str, Any]]:
    """Tworzy nowy token API i zapisuje jego hash w bazie. Zwraca surowy token (jednorazowo widoczny) i wiersz bazy.
    `days` = ważność (None/0 = bez wygasania). `scopes` = token API; `app_ids` = tylko te aplikacje (None = wszystkie),
    `project_id` = to, co akurat należy do projektu, także rzeczy dodane do niego później."""
    raw = f"{API_PREFIX if scopes is not None else TOKEN_PREFIX}{secrets.token_urlsafe(32)}"
    thash = hash_token(raw)
    prefix = f"{raw[:14]}..."
    now_iso = time.strftime("%Y-%m-%d %H:%M:%S")

    row_id = panel.db.insert(
        "api_tokens",
        name=name.strip()[:60] or "MCP Agent",
        token_hash=thash,
        prefix=prefix,
        user_id=user_id,
        permissions=permissions.strip(),
        created_at=now_iso,
        last_used_at=None,
        expires_at=time.time() + days * 86400 if days else None,
        scopes=",".join(s for s in SCOPES if s in scopes) if scopes is not None else None,
        app_ids=app_ids,
        project_id=project_id,
    )
    row = panel.db.get("api_tokens", row_id)
    return raw, row


def verify_token(panel: Panel, raw: str, prefix: str = TOKEN_PREFIX) -> dict[str, Any] | None:
    """Weryfikuje surowy token i zwraca słownik użytkownika powiązanego z tokenem."""
    if not raw or not raw.startswith(prefix):
        return None
    thash = hash_token(raw)
    row = panel.db.fetchone("SELECT * FROM api_tokens WHERE token_hash = ?", [thash])
    if not row or (row.get("expires_at") and row["expires_at"] < time.time()):
        return None

    user = panel.db.get("users", row["user_id"])
    if not user:
        return None

    # Zapisujemy czas użycia (bez blokowania)
    try:
        panel.db.execute("UPDATE api_tokens SET last_used_at = ? WHERE id = ?", [time.time(), row["id"]])
    except Exception:
        pass

    # Klonujemy słownik użytkownika i dodajemy metadane tokena
    auth_user = dict(user)
    if row.get("permissions"):  # token może mieć mniej uprawnień niż konto, nigdy więcej
        auth_user["permissions"] = narrow(user.get("permissions"), row["permissions"])
    auth_user["token_id"] = row["id"]
    auth_user["token_name"] = row["name"]
    auth_user["scopes"] = set(filter(None, (row.get("scopes") or "").split(",")))
    auth_user["app_ids"] = row.get("app_ids")  # None = wszystkie; lista = tylko te
    auth_user["project_id"] = row.get("project_id")
    if row.get("project_id"):  # po usunięciu projektu token nie widzi już niczego
        from . import projects

        auth_user["app_ids"] = projects.app_ids(panel, row["project_id"])
    return auth_user


def narrow(user_perms: str | None, token_perms: str) -> str:
    """Część wspólna uprawnień konta i tokenu (pełny dostęp konta = wszystko, o co prosi token)."""
    from ..permissions import Permission, encode, parse

    mine, wanted = parse(user_perms), parse(token_perms)
    if Permission.FULL_ACCESS in mine:
        return encode(wanted)
    return encode(wanted & mine - {Permission.FULL_ACCESS})


def list_tokens(panel: Panel, user_id: int | None = None, api: bool = False) -> list[dict[str, Any]]:
    """Tokeny MCP albo (`api`) tokeny API z adresem właściciela; `user_id` zawęża do jednego konta."""
    sql = f"SELECT t.*, u.email as user_email FROM api_tokens t LEFT JOIN users u ON u.id = t.user_id WHERE t.scopes IS {'NOT ' if api else ''}NULL"
    return panel.db.fetchall(sql + (" AND t.user_id = ?" if user_id else "") + " ORDER BY t.id DESC", [user_id] if user_id else [])


def delete_token(panel: Panel, token_id: int, user_id: int | None = None) -> bool:
    """Usuwa token API."""
    if user_id:
        return panel.db.execute("DELETE FROM api_tokens WHERE id = ? AND user_id = ?", [token_id, user_id]) > 0
    return panel.db.execute("DELETE FROM api_tokens WHERE id = ?", [token_id]) > 0
