"""Szybkie szukanie (Ctrl+K): aplikacje, domeny, węzły, kontenery i strony panelu. Czyta tylko bazę i ostatni odczyt węzłów."""

from __future__ import annotations

import unicodedata
from typing import Any

from ..i18n import t
from ..permissions import Permission, has
from . import resources

# (klucz nazwy, adres, ikona, wymagane uprawnienie)
PAGES: list[tuple[str, str, str, Permission | None]] = [
    ("nav.dashboard", "/", "grid-1x2", None), ("nav.apps", "/apps", "rocket-takeoff", None), ("projects.title", "/projects", "folder2", None), ("nav.marketplace", "/apps/marketplace", "shop", None),
    ("nav.nodes", "/nodes", "hdd-network", None), ("nav.map", "/map", "bounding-box-circles", None), ("nav.uptime", "/uptime", "heart-pulse", None),
    ("nav.traffic_page", "/traffic", "shield-shaded", None), ("nav.security", "/security", "bug", None), ("checkup.title", "/security/checkup", "shield-check", Permission.ALLOW_SETTINGS), ("nav.proxy", "/proxy", "signpost-split", None),
    ("nav.dns", "/dns", "globe2", None), ("nav.certs", "/certs", "shield-lock", None), ("nav.tunnel", "/tunnel", "diagram-3", None),
    ("search.wireguard", "/wireguard", "shield-lock-fill", Permission.ALLOW_MODIFY_DOCKERS), ("nav.logs", "/logs", "search", Permission.ALLOW_SEEKING_CONTAINER),
    ("nav.databases", "/databases", "database", Permission.ALLOW_DATABASES), ("nav.jobs", "/jobs", "activity", None), ("nav.share", "/share", "share", Permission.ALLOW_PROXY),
    ("apps.new", "/apps/new", "plus-lg", Permission.ALLOW_DEPLOYMENT), ("account.title", "/account", "person-gear", None),
    ("nav.users", "/settings/users", "people", None), ("settings.tab_general", "/settings", "gear", Permission.ALLOW_SETTINGS),
    ("settings.tab_alerts", "/settings/alerts", "bell", Permission.ALLOW_SETTINGS), ("settings.tab_dns", "/settings/dns", "cloud", Permission.ALLOW_SETTINGS),
    ("settings.tab_app_updates", "/settings/app-updates", "arrow-up-circle", Permission.ALLOW_SETTINGS),
    ("settings.tab_registries", "/settings/registries", "box-seam", Permission.ALLOW_SETTINGS),
    ("settings.tab_env_groups", "/settings/env-groups", "collection", Permission.ALLOW_SETTINGS),
    ("settings.tab_security", "/settings/security", "bug", Permission.ALLOW_SETTINGS), ("audit.title", "/settings/audit", "journal-text", Permission.ALLOW_RISKY_SETTINGS),
    ("settings.tab_updates", "/settings/updates", "cloud-arrow-down", Permission.ALLOW_SETTINGS), ("settings.tab_backup", "/settings/backup", "archive", Permission.ALLOW_SETTINGS),
    ("settings.tab_plugins", "/settings/plugins", "puzzle", Permission.ALLOW_SETTINGS), ("settings.tab_mcp", "/settings/mcp", "robot", Permission.ALLOW_SETTINGS),
    ("ai.title", "/settings/ai", "stars", Permission.ALLOW_SETTINGS), ("api.title", "/settings/api", "braces", Permission.ALLOW_SETTINGS),
]  # fmt: skip
LIMITS = {"apps": 7, "projects": 4, "domains": 6, "nodes": 5, "containers": 6, "pages": 6}


def fold(text: Any) -> str:
    """Bez wielkości liter i ogonków: „węzły” znajduje się też po „wezly”."""
    plain = unicodedata.normalize("NFD", str(text or "").lower().replace("ł", "l"))
    return "".join(ch for ch in plain if not unicodedata.combining(ch))


def _score(words: list[str], title: str, more: str) -> int | None:
    name, rest = fold(title), fold(more)
    if not all(w in name or w in rest for w in words):
        return None
    first = words[0] if words else ""
    return 0 if name.startswith(first) else 1 if first in name else 2


def _rank(items: list[tuple[str, str, dict[str, Any]]], words: list[str], limit: int) -> list[dict[str, Any]]:
    scored = [(score, fold(title), item) for title, more, item in items if (score := _score(words, title, more)) is not None]
    return [item for _, _, item in sorted(scored, key=lambda s: s[:2])[:limit]]


def find(panel: Any, user: dict, query: str) -> list[dict[str, Any]]:
    """Grupy wyników: [{key, items: [{title, hint, href, icon}]}]. Puste zapytanie pokazuje aplikacje i strony."""
    words = fold(query[:80]).split()
    nodes = {n["id"]: n for n in panel.db.fetchall("SELECT id, name, tunnel_ip, api_url FROM nodes")}
    apps = panel.db.fetchall("SELECT id, name, slug, node_id, domains, last_deploy_at FROM apps")
    label = lambda node_id: (nodes.get(node_id) or {}).get("name") or ""  # noqa: E731
    groups: dict[str, list] = {
        "apps": [(a["name"], " ".join([a["slug"], label(a["node_id"]), *(a.get("domains") or [])]),
                  {"title": a["name"], "hint": " · ".join(x for x in (label(a["node_id"]), (a.get("domains") or [""])[0]) if x), "href": f"/apps/{a['id']}", "icon": "rocket-takeoff"})
                 for a in apps],
        "pages": [(t(key), href, {"title": t(key), "hint": "", "href": href, "icon": icon}) for key, href, icon, perm in PAGES if perm is None or has(user, perm)],
    }  # fmt: skip
    if words:
        groups["projects"] = [(p["name"], p.get("note") or "", {"title": p["name"], "hint": "", "href": f"/projects/{p['id']}", "icon": "folder2"}) for p in panel.db.fetchall("SELECT id, name, note FROM projects")]
        groups["nodes"] = [(n["name"], f"{n.get('tunnel_ip') or ''} {n.get('api_url') or ''}", {"title": n["name"], "hint": n.get("tunnel_ip") or "", "href": f"/nodes/{n['id']}", "icon": "hdd-network"})
                           for n in nodes.values()]  # fmt: skip
        groups["domains"] = [(domain, " ".join(s["domains"]), {"title": domain, "hint": t(f"search.site_{s['kind']}") if s["kind"] in ("proxy", "redirect", "dead") else "", "icon": "globe2",
                              "href": f"/proxy/hosts/{s['id']}" if has(user, Permission.ALLOW_PROXY) else "/proxy"})
                             for s in panel.db.all("sites") for domain in s.get("domains") or []]  # fmt: skip
        if has(user, Permission.ALLOW_SEEKING_CONTAINER):
            groups["containers"] = [(c["name"], label(node_id), {"title": c["name"], "hint": label(node_id), "href": f"/nodes/{node_id}/containers/{c['name']}", "icon": "box"})
                                    for node_id, latest in list(resources.LATEST.items()) if node_id in nodes
                                    for c in latest.get("containers") or [] if c.get("name") and not c.get("app")]  # fmt: skip
    order = ("apps", "projects", "domains", "nodes", "containers", "pages")
    ranked = [{"key": key, "items": _rank(groups[key], words, LIMITS[key])} for key in order if key in groups]
    return [g for g in ranked if g["items"]]
