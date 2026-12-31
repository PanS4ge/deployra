"""To, czego węzeł nie wie o stacku: repozytorium, kopie i aktualizacje obrazów. Wiersz powstaje przy pierwszym takim ustawieniu."""

from __future__ import annotations

import secrets
from typing import Any
from urllib.parse import quote

from ..db import now


def find(panel: Any, node_id: int, ep: str, name: str) -> dict[str, Any] | None:
    return panel.db.fetchone("SELECT * FROM stacks WHERE node_id = ? AND ep = ? AND name = ?", [node_id, ep, name])


def of_node(panel: Any, node_id: int, ep: str) -> dict[str, dict[str, Any]]:
    return {row["name"]: row for row in panel.db.fetchall("SELECT * FROM stacks WHERE node_id = ? AND ep = ?", [node_id, ep])}


def ensure(panel: Any, node_id: int, ep: str, name: str) -> dict[str, Any]:
    if row := find(panel, node_id, ep, name):
        return row
    panel.db.insert("stacks", node_id=node_id, ep=ep, name=name, strict=1, webhook_secret=panel.sealer.seal(secrets.token_urlsafe(32)), created_at=now())
    return find(panel, node_id, ep, name)  # type: ignore[return-value]


def get(panel: Any, stack_id: int) -> dict[str, Any] | None:
    return panel.db.get("stacks", stack_id)


def busy(panel: Any, row: dict[str, Any]) -> bool:
    job = panel.jobs.get(row.get("last_job") or "")
    return bool(job and not job.done)


def page(row: dict[str, Any], tab: str = "") -> str:
    return f"/nodes/{row['node_id']}/stacks/{row['name']}" + ("" if row["ep"] == "local" else f"?ep={row['ep']}") + (f"#{tab}" if tab else "")


def api(row: dict[str, Any], tail: str = "") -> str:
    return f"/api/stacks/{quote(row['name'], safe='')}{tail}{'&' if '?' in tail else '?'}ep={row['ep']}"


def forget(panel: Any, row: dict[str, Any]) -> None:
    """Stack znika z węzła. Pliki kopii zostają w magazynie."""
    panel.db.execute("DELETE FROM volume_backups WHERE app_id = ?", [-row["id"]])
    panel.db.execute("DELETE FROM project_items WHERE kind = 'stack' AND item_id = ?", [row["id"]])
    panel.db.delete("stacks", row["id"])


def forget_node(panel: Any, node_id: int) -> None:
    for row in panel.db.fetchall("SELECT id FROM stacks WHERE node_id = ?", [node_id]):
        forget(panel, row)
