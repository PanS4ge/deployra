"""Przegląd zabezpieczeń: co w tym panelu i na węzłach warto domknąć. Tylko odczyt — naprawia człowiek pod podanym linkiem."""

from __future__ import annotations

import asyncio
import ipaddress
import re
import time
from typing import Any

import httpx

from deployra_common.client import RemoteError
from deployra_common.updates import is_newer

from .. import __version__
from . import deploy, node_join, updates, vulns

TIMEOUT = 8
UNUSED_S = 90 * 86400
DB_IMAGE = re.compile(
    r"(?:^|/)(?:mysql|mysql-server|mariadb|postgres|postgresql|postgis|pgvector|timescaledb|mongo|mongodb|redis|redis-stack(?:-server)?|valkey|keydb|memcached"
    r"|elasticsearch|opensearch|clickhouse(?:-server)?|influxdb|couchdb|cassandra|rabbitmq)(?=[:@]|$)", re.IGNORECASE)  # fmt: skip


def _check(key: str, bad: list[str] | int, href: str, level: str = "warn") -> dict[str, Any]:
    items = bad if isinstance(bad, list) else []
    count = len(items) if isinstance(bad, list) else bad
    return {"key": key, "level": level if count else "ok", "count": count, "items": items, "href": href}


def _public(port: dict[str, Any], node: dict[str, Any]) -> bool:
    """Port hosta widoczny spoza serwera: nie loopback, nie sam adres w tunelu i nie port, którego dostawca nie przepuszcza."""
    if not port.get("host"):
        return False
    opened = node_join.all_ports(node.get("open_ports"))
    if opened and port["host"] not in opened:
        return False
    address = port.get("host_ip") or "0.0.0.0"
    try:
        if ipaddress.ip_address(address).is_loopback:
            return False
    except ValueError:
        return True
    return address != node.get("tunnel_ip")


def _keeps_data(panel: Any, app: dict[str, Any]) -> bool:
    """Aplikacja z wolumenami (w compose: z sekcją `volumes:` na końcu pliku)."""
    try:
        spec, _ = deploy.load(panel, app)
    except Exception:  # uszkodzony wpis nie może zepsuć całego przeglądu
        return False
    return bool(spec.volumes or re.search(r"(?m)^volumes:", spec.source.compose or ""))


async def _open_databases(panel: Any) -> tuple[list[str], list[str]]:
    """(bazy z portem otwartym na świat, węzły, których nie udało się zapytać)."""
    nodes = [n for n in panel.db.all("nodes") if n["status"] == "paired"]

    async def ask(node: dict[str, Any]) -> list[dict[str, Any]] | None:
        try:
            return await asyncio.wait_for(panel.node_client(node).get("/api/containers"), TIMEOUT)
        except (RemoteError, httpx.HTTPError, LookupError, TimeoutError, OSError):  # wyłączony węzeł nie psuje przeglądu
            return None

    found, silent = [], []
    for node, rows in zip(nodes, await asyncio.gather(*(ask(n) for n in nodes))):
        if rows is None:
            silent.append(node["name"])
            continue
        for c in rows:
            ports = sorted({p["host"] for p in c.get("ports") or [] if _public(p, node)})
            if ports and c.get("state") == "running" and DB_IMAGE.search(str(c.get("image") or "")):
                found.append(f"{c['name']} ({node['name']}): {', '.join(map(str, ports))}")
    return found, silent


async def run(panel: Any, *, https: bool) -> dict[str, Any]:
    """{checks: [{key, level, count, items, href}], silent: [węzły bez odpowiedzi]} — najpierw to, co do poprawy."""
    db, now = panel.db, time.time()
    accounts = db.fetchall("SELECT totp_secret, email_2fa, scoped FROM users")
    tokens = db.fetchall("SELECT name, expires_at, last_used_at FROM api_tokens")
    live = [k for k in tokens if not k["expires_at"] or k["expires_at"] > now]
    backup = db.setting("backup_config") or {}
    covered = {row["app_id"] for row in db.fetchall("SELECT app_id FROM volume_backups WHERE enabled = 1")}
    apps = db.all("apps")
    plain = [s for s in db.all("sites") if s["enabled"] and s["kind"] == "proxy" and not s.get("cert_id") and s.get("ingress") != "cloudflare"]
    old = [n["name"] for n in db.all("nodes") if n["status"] == "paired" and (v := (n.get("info") or {}).get("version")) and is_newer(__version__, v)]
    found = vulns.counts(vulns.listing(panel))
    databases, silent = await _open_databases(panel)
    checks = [
        _check("databases", databases, "/nodes", "err"),
        _check("vulns", found["critical"], "/security", "err") if vulns.status(panel).get("scanned_at") else _check("scan", 1, "/security"),
        _check("https", 0 if https else 1, "/settings", "err"),
        _check("twofa", sum(1 for a in accounts if not a["scoped"] and not a["totp_secret"] and not a["email_2fa"]), "/settings/users"),
        _check("backup", 0 if int(backup.get("auto_hours") or 0) > 0 else 1, "/settings/backup"),
        _check("volumes", [a["name"] for a in apps if a["id"] not in covered and _keeps_data(panel, a)], "/apps"),
        _check("sites", [d for s in plain for d in (s.get("domains") or [])[:1]], "/proxy/hosts"),
        _check("tokens", [k["name"] for k in live if not k["expires_at"]], "/settings/mcp"),
        _check("unused_tokens", [k["name"] for k in live if k["last_used_at"] and now - k["last_used_at"] > UNUSED_S], "/settings/mcp"),
        _check("alerts", 0 if db.fetchone("SELECT id FROM notify_channels") else 1, "/settings/alerts"),
        _check("updates", old + ([f"Deployra {updates.latest(panel)['version']}"] if is_newer(updates.latest(panel).get("version") or "0", __version__) else []), "/settings/updates"),
    ]  # fmt: skip
    rank = {"err": 0, "warn": 1, "ok": 2}
    return {"checks": sorted(checks, key=lambda c: rank[c["level"]]), "silent": silent, "ok": sum(c["level"] == "ok" for c in checks)}
