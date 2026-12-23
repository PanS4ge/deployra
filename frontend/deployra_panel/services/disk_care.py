"""Dysk: automatyczne sprzątanie węzłów i limit miejsca dla kont z przydziałem.

Sprzątanie: raz na dobę to, co na pewno zbędne (obrazy bez nazwy, stary cache budowania), a powyżej progu zajętości także
nieużywane obrazy, które można pobrać ponownie. Co wolno usunąć, pilnuje węzeł (services/disk.py).

Limit konta: co godzinę węzły liczą, ile zajmują aplikacje kont z limitem. Od 100% konto nie postawi nowej aplikacji
ani nie wgra plików, a od 120% jego aplikacje są zatrzymywane, żeby pełny dysk nie położył reszty węzła.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx
from loguru import logger

from deployra_common.client import RemoteError

from ..i18n import t
from . import alerts, power, resources
from .deploy import node_since

SINCE = (5, 2, 0)
DEFAULTS = {"auto": True, "threshold": 80, "days": 7}
DAILY, DEEP_AGAIN = 23 * 3600, 6 * 3600
STOP_AT = 120  # % limitu konta
MB = 1024 * 1024


def settings(node: dict[str, Any]) -> dict[str, Any]:
    return {**DEFAULTS, **(node.get("cleanup") or {})}


def save(panel: Any, node: dict[str, Any], form: Any) -> None:
    def number(key: str, low: int, high: int) -> int:
        value = str(form.get(key) or "").strip()
        if not value.isdigit() or not low <= int(value) <= high:
            raise ValueError(t("diskcare.bad_number", low=low, high=high))
        return int(value)

    panel.db.update("nodes", node["id"], cleanup={"auto": bool(form.get("auto")), "threshold": number("threshold", 50, 99), "days": number("days", 1, 365)})


async def clean(panel: Any, node: dict[str, Any], deep: bool) -> dict[str, Any]:
    """Sprzątanie na węźle; wynik zostaje przy węźle. Zajęty węzeł (trwa wdrożenie) nie zmienia daty ostatniego sprzątania."""
    if not node_since(node, SINCE):
        raise ValueError(t("guest.old_node", version=".".join(map(str, SINCE))))
    result = await panel.node_client(node).post("/api/disk/cleanup", json={"deep": deep, "days": settings(node)["days"]}, timeout=900.0)
    if not result.get("busy"):
        last = node.get("cleanup_last") or {}
        panel.db.update("nodes", node["id"], cleanup_last={
            "at": time.time(), "deep_at": time.time() if deep else last.get("deep_at"), "freed": int(result.get("freed") or 0),
            "images": (result.get("images") or [])[:50], "errors": (result.get("errors") or [])[:5],
        })  # fmt: skip
    return result


async def nodes(panel: Any) -> None:
    """Kontrola co godzinę: które węzły trzeba teraz posprzątać."""
    for node in panel.db.fetchall("SELECT * FROM nodes WHERE status = 'paired'"):
        config, last, now = settings(node), node.get("cleanup_last") or {}, time.time()
        if not config["auto"] or not node_since(node, SINCE):
            continue
        used = ((resources.recent(node["id"]) or {}).get("host") or {}).get("disk") or 0
        deep = used >= config["threshold"] and now - (last.get("deep_at") or 0) > DEEP_AGAIN
        if not deep and now - (last.get("at") or 0) < DAILY:
            continue
        try:
            result = await clean(panel, node, deep)
            if result.get("freed"):
                logger.info(f"dysk {node['name']}: odzyskano {result['freed'] // MB} MB")
        except (RemoteError, httpx.HTTPError, OSError, ValueError) as exc:
            logger.warning(f"dysk {node['name']}: {type(exc).__name__}: {exc}")


# --- limit konta ----------------------------------------------------------------------------------------


def limit_of(user: dict[str, Any] | None) -> int | None:
    """Limit dysku konta w MB; None = bez limitu."""
    quota = (user or {}).get("quota") if (user or {}).get("scoped") else None
    return (quota or {}).get("disk_mb") or None


def state(panel: Any, user: dict[str, Any]) -> dict[str, Any] | None:
    """{used, limit (bajty), percent, at} dla konta z limitem dysku."""
    limit = limit_of(user)
    if not limit:
        return None
    row = panel.db.fetchone("SELECT COALESCE(SUM(disk_bytes), 0) AS used, MAX(disk_at) AS at FROM apps WHERE owner_id = ?", [user["id"]])
    used = int(row["used"] or 0)
    return {"used": used, "limit": limit * MB, "percent": round(used / (limit * MB) * 100, 1), "at": row["at"]}


def check_room(panel: Any, user: dict[str, Any]) -> None:
    """ValueError, gdy konto wykorzystało już cały dysk."""
    now = state(panel, user)
    if now and now["percent"] >= 100:
        raise ValueError(t("diskcare.full", used=now["used"] // MB, limit=now["limit"] // MB))


async def measure(panel: Any, users: list[dict[str, Any]], fresh: bool = False) -> None:
    """Zużycie aplikacji podanych kont prosto z węzłów. Węzeł, który nie odpowiada, zostawia poprzedni wynik."""
    marks = ", ".join("?" for _ in users)
    apps = panel.db.fetchall(f"SELECT id, slug, node_id FROM apps WHERE owner_id IN ({marks})", [u["id"] for u in users]) if users else []

    async def one(node_id: int) -> None:
        node = panel.node(node_id)
        if not node or node["status"] != "paired" or not node_since(node, SINCE):
            return
        try:
            found = (await panel.node_client(node).get(f"/api/disk/apps{'?fresh=true' if fresh else ''}", timeout=300.0))["apps"]
        except (RemoteError, httpx.HTTPError, OSError, KeyError) as exc:
            logger.warning(f"dysk {node['name']}: {type(exc).__name__}: {exc}")
            return
        for app in apps:
            if app["node_id"] == node_id:
                panel.db.update("apps", app["id"], disk_bytes=int(found.get(app["slug"]) or 0), disk_at=time.time())

    await asyncio.gather(*(one(node_id) for node_id in {a["node_id"] for a in apps}))


async def accounts(panel: Any, users: list[dict[str, Any]] | None = None, fresh: bool = False) -> None:
    """Kontrola co godzinę: zmierz, powiadom administratora i zatrzymaj aplikacje kont, które dalej zapełniają dysk."""
    from .watch import _set

    limited = [u for u in (users or panel.db.fetchall("SELECT * FROM users WHERE scoped = 1")) if limit_of(u)]
    await measure(panel, limited, fresh)
    threshold = float((alerts.settings(panel).get("guest_disk") or {}).get("threshold") or 90)
    for user in limited:
        now = state(panel, user)
        text = t("alerts.text.guest_disk", percent=round(now["percent"]), used=now["used"] // MB, limit=now["limit"] // MB)
        await _set(panel, "guest_disk", "user", user["id"], user["email"], now["percent"] >= threshold, text, t("alerts.ok.guest_disk"), now["percent"])
        if now["percent"] < STOP_AT or not user["quota"].get("disk_stop", True):
            continue
        for app in panel.db.fetchall("SELECT * FROM apps WHERE owner_id = ? AND kind != 'static' AND status IN ('running', 'error')", [user["id"]]):
            try:
                await power.run(panel, app, "stop")
                panel.notify(t("diskcare.stopped", name=app["name"], user=user["email"]), "warn")
            except (RemoteError, httpx.HTTPError, OSError, ValueError) as exc:
                logger.warning(f"dysk konta {user['id']}, {app['slug']}: {type(exc).__name__}: {exc}")


async def tick(panel: Any) -> None:
    await nodes(panel)
    await accounts(panel)
