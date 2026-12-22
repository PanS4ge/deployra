"""Automatyczny podział RAM-u na węźle: limit każdej aplikacji idzie za tym, ile naprawdę potrzebuje.

Co minutę, razem ze zbieraniem zasobów. Szczyt zużycia każdego kontenera pamiętamy i powoli zapominamy (połowa po dobie),
więc nocna cisza nie ścina limitu przed porannym ruchem. Z tego szczytu plus zapas powstaje limit:
aplikacja, która się do niego zbliża albo padła z braku pamięci, dostaje więcej od razu, a nadmiar oddaje dopiero po godzinie.
Limit zmienia `docker update` — bez restartu kontenera. Nigdy nie schodzimy poniżej bieżącego zużycia z zapasem.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import httpx
from loguru import logger

from deployra_common.client import RemoteError

from ..i18n import t
from . import node_limits

MB = 1024 * 1024
FLOOR = 64  # mniej nie dajemy nikomu
STEP = 16
DECAY = 0.5 ** (1 / 1440)  # szczyt maleje o połowę na dobę (odczyt co minutę)
LEARN = 3600  # tyle obserwujemy, zanim cokolwiek zabierzemy
WARMUP = 600  # świeżo uruchomiony kontener jeszcze nie pokazał, ile potrzebuje


@dataclass
class Change:
    name: str
    limit_mb: int
    grow: bool


def _round(mb: float) -> int:
    return int(math.ceil(mb / STEP) * STEP)


def comfortable(peak_mb: float) -> int:
    """Szczyt + zapas: 30%, ale przynajmniej 64 MB."""
    return max(FLOOR, _round(max(peak_mb * 1.3, peak_mb + 64)))


def _age(container: dict[str, Any], ts: float) -> float:
    try:
        return ts - datetime.fromisoformat(str(container.get("started_at") or "").replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def plan(host: dict[str, Any], containers: list[dict], memory: dict[str, dict], rules: dict[str, dict], ts: float) -> tuple[list[Change], list[str]]:
    """(zmiany limitów, kontenery, którym brakuje RAM-u na węźle). Uzupełnia `memory` (szczyt, pierwszy odczyt, ostatni OOM)."""
    total = (host.get("ram_total") or 0) // MB
    if not total:
        return [], []
    reserve = max(64, total // 20)  # zostaje dla systemu
    free = max(0, total - (host.get("ram_used") or 0) // MB - reserve)
    changes, short = [], []
    for c in sorted(containers, key=lambda c: -(c.get("mem") or 0)):
        rule = rules.get(c.get("app") or "")
        if rule is None or c.get("state") != "running" or c.get("mem") is None:
            continue
        name, used = c["name"], c["mem"] / MB
        seen = memory.setdefault(name, {"peak": used, "since": ts, "oom_at": c.get("oom_at")})
        seen["peak"] = max(used, seen["peak"] * DECAY)
        limit = (c.get("limit") or 0) // MB or None
        if limit and limit >= total:
            limit = None  # limit większy niż maszyna to brak limitu
        oom = bool(c.get("oom_at")) and c["oom_at"] != seen.get("oom_at")
        seen["oom_at"] = c.get("oom_at")
        if oom and limit:  # zabity z braku pamięci — potrzebował więcej, niż widzieliśmy
            seen["peak"] = max(seen["peak"], limit * 1.15)
        want = comfortable(seen["peak"])
        cap = rule.get("cap")
        if cap:
            want = min(want, cap)
        if rule.get("fixed"):
            continue
        if limit and want > limit and (oom or used > limit * 0.8):
            extra = min(want - limit, free)  # rosnący limit to obietnica RAM-u, więc dajemy tylko to, co jest wolne
            if extra >= STEP:
                free -= extra
                changes.append(Change(name, limit + extra // STEP * STEP, True))
            else:
                short.append(name)
        elif (limit is None or want < limit * 0.9) and want < total and ts - seen["since"] >= LEARN and _age(c, ts) >= WARMUP:
            changes.append(Change(name, want, False))
    return changes, short


def rules_for(panel: Any, apps: dict[str, dict]) -> dict[str, dict]:
    return {slug: {"fixed": bool(a.get("ram_fixed")), "cap": a.get("ram_cap_mb")} for slug, a in apps.items()}


async def tick(panel: Any, node: dict[str, Any], usage: dict[str, Any], apps: dict[str, dict], ts: float) -> list[Change]:
    if not node.get("ram_balance"):
        return []
    if node_limits.lacks_memory(node):  # nie ma czego dzielić; przełącznik zostaje, bo dostawca może włączyć obsługę
        if node.get("ram_error") != (problem := t("nolimit.ram_balance")):
            panel.db.update("nodes", node["id"], ram_error=problem)
        return []
    rows = {r["container"]: r for r in panel.db.fetchall("SELECT * FROM ram_limits WHERE node_id = ?", [node["id"]])}
    memory = {name: {"peak": r["peak"], "since": r["since"], "oom_at": r["oom_at"]} for name, r in rows.items()}
    changes, short = plan(usage.get("host") or {}, usage.get("containers") or [], memory, rules_for(panel, apps), ts)
    error = None
    if changes:
        # najpierw oddający, potem biorący — żeby rosnący dostał to, co przed chwilą zwolniono
        items = [{"name": c.name, "limit_mb": c.limit_mb} for c in sorted(changes, key=lambda c: c.grow)]
        try:
            result = await panel.node_client(node).post("/api/containers/memory", json={"items": items}) or {}
            failed = result.get("failed") or {}
            error = next(iter(failed.values()), None)
            changes = [c for c in changes if c.name not in failed]
        except RemoteError as exc:
            error, changes = t("ram.old_node") if exc.status in (404, 405) else exc.detail, []
        except (httpx.HTTPError, OSError):
            changes = []
    given = {c.name: c.limit_mb for c in changes}
    for name, seen in memory.items():
        values = {"peak": round(seen["peak"], 1), "since": seen["since"], "oom_at": seen["oom_at"], "short": int(name in short)}
        if name in given:
            values.update(limit_mb=given[name], changed_at=ts)
        if name in rows:
            panel.db.update("ram_limits", rows[name]["id"], **values)
        else:
            panel.db.insert("ram_limits", node_id=node["id"], container=name, **values)
    gone = [r["id"] for name, r in rows.items() if ts - (r["seen"] or ts) > 7 * 86400 and not any(c.get("name") == name for c in usage.get("containers") or [])]
    for row_id in gone:
        panel.db.delete("ram_limits", row_id)
    present = [c["name"] for c in usage.get("containers") or [] if c.get("name") in memory]
    if present:
        panel.db.execute(f"UPDATE ram_limits SET seen = ? WHERE node_id = ? AND container IN ({', '.join('?' for _ in present)})", [ts, node["id"], *present])
    if (error or None) != (node.get("ram_error") or None):
        panel.db.update("nodes", node["id"], ram_error=error)
    if changes:
        logger.debug(f"RAM {node['name']}: " + ", ".join(f"{c.name} → {c.limit_mb} MB" for c in changes))
    return changes


def start_limit(panel: Any, node: dict[str, Any], app: dict[str, Any], memory_mb: int | None) -> int | None:
    """Limit na start nowego kontenera: ustawienie aplikacji, a gdy w praktyce potrzebowała więcej — to większe."""
    if not node.get("ram_balance") or app.get("ram_fixed") or not memory_mb:
        return memory_mb
    row = panel.db.fetchone("SELECT peak FROM ram_limits WHERE node_id = ? AND container = ?", [node["id"], f"app-{app['slug']}"])
    learned = max(memory_mb, comfortable(row["peak"])) if row and row["peak"] else memory_mb
    return min(learned, app["ram_cap_mb"]) if app.get("ram_cap_mb") else learned


def original_limits(panel: Any, node: dict[str, Any], only: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Limity z ustawień aplikacji (None = bez limitu) dla kontenerów, którym zmienialiśmy limit."""
    from . import deploy, resources

    apps = {a["slug"]: a for a in panel.db.fetchall("SELECT * FROM apps WHERE node_id = ?", [node["id"]])}
    changed = {r["container"] for r in panel.db.fetchall("SELECT container FROM ram_limits WHERE node_id = ? AND limit_mb IS NOT NULL", [node["id"]])}
    out = []
    for c in (resources.LATEST.get(node["id"]) or {}).get("containers") or []:
        app = apps.get(c.get("app") or "")
        if not app or c["name"] not in changed or (only and app["id"] != only["id"]):
            continue
        spec, _ = deploy.load(panel, app)
        out.append({"name": c["name"], "limit_mb": app.get("ram_cap_mb") or (spec.memory_mb if app["kind"] != "compose" else None)})
    return out


async def restore(panel: Any, node: dict[str, Any], only: dict[str, Any] | None = None) -> None:
    items = original_limits(panel, node, only)
    if items:
        await panel.node_client(node).post("/api/containers/memory", json={"items": items})
    names = [i["name"] for i in items]
    if names:
        panel.db.execute(f"UPDATE ram_limits SET limit_mb = NULL WHERE node_id = ? AND container IN ({', '.join('?' for _ in names)})", [node["id"], *names])


def table(panel: Any, node: dict[str, Any]) -> dict[str, Any]:
    """Wiersze do strony węzła: ile aplikacja zużywa, jaki był szczyt i jaki ma limit."""
    from . import resources

    latest = resources.LATEST.get(node["id"]) or {}
    live = {c.get("name"): c for c in latest.get("containers") or []}
    apps = {a["slug"]: a for a in panel.db.fetchall("SELECT id, slug, name, ram_fixed FROM apps WHERE node_id = ?", [node["id"]])}
    rows, learning, now_ts = [], 0, time.time()
    for r in panel.db.fetchall("SELECT * FROM ram_limits WHERE node_id = ? ORDER BY peak DESC", [node["id"]]):
        c = live.get(r["container"])
        app = apps.get((c or {}).get("app") or "")
        if not c or not app:
            continue
        waiting = now_ts - (r["since"] or now_ts) < LEARN
        learning += waiting
        rows.append({"app": app, "container": r["container"], "mem": c.get("mem"), "peak": r["peak"], "limit": c.get("limit"), "waiting": waiting, "short": r["short"]})
    return {"rows": rows, "learning": learning}
