"""Strony, których cel nie odpowiada, pogrupowane według przyczyny — zamiast dwudziestu osobnych błędów 502.

Zwykle jedna wyłączona maszyna psuje kilka stron naraz. Bramka mówi, które cele milczą (proxy_health), a panel wie
resztę: kto ma ten adres w VPN-ie i kiedy ostatnio był połączony, czy węzeł odpowiada i czy jego Docker żyje.
"""

from __future__ import annotations

import ipaddress
from typing import Any

from . import proxy_health, proxy_state, resources, wireguard


async def _vpn(panel: Any) -> tuple[dict[str, dict[str, Any]], list[Any]]:
    """Adres w VPN-ie → klient ze stanem połączenia (`online` None = bramka milczy) oraz podsieci serwerów."""
    hosts: dict[str, dict[str, Any]] = {}
    nets = []
    for srv in wireguard.servers(panel):
        live = await wireguard.live_status(panel, srv)
        up = bool(live and live.get("up"))
        peers = {p["public_key"]: p for p in (live or {}).get("peers") or []}
        nets.append(ipaddress.ip_network(srv["ipv4_cidr"], strict=False))
        for c in wireguard.clients(panel, srv["id"]):
            peer = peers.get(c["public_key"]) or {}
            hosts[c["ipv4"]] = {"name": c["name"], "off": not c["enabled"] or wireguard.expired(c), "seen": peer.get("latest_handshake"),
                                "online": bool(peer.get("online")) if up else None}  # fmt: skip
    return hosts, nets


def _in(host: str, nets: list[Any]) -> bool:
    try:
        return any(ipaddress.ip_address(host) in net for net in nets)
    except ValueError:
        return False


def _reason(site: dict, upstream: Any, nodes: dict[int, dict], hosts: dict[str, dict], nets: list[Any]) -> tuple[str, str, float | None]:
    """(rodzaj, kogo dotyczy, kiedy ostatnio widziany). Rodzaj = klucz tekstu `down.<rodzaj>`."""
    target = site.get("target") or {}
    node = nodes.get(int(target.get("node_id") or 0)) if target.get("type") == "node" else None
    if node:
        latest = resources.recent(node["id"])
        if not latest:
            return "node_offline", node["name"], (resources.LATEST.get(node["id"]) or {}).get("ts")
        return ("node_docker" if resources.docker_stuck(latest) else "node_app"), node["name"], None
    if upstream is None:
        return "no_target", "", None
    client = hosts.get(upstream.host)
    if client:
        kind = "vpn_off" if client["off"] else "vpn_offline" if client["online"] is False else "vpn_service" if client["online"] else "host"
        return kind, client["name"] if kind != "host" else f"{client['name']} ({upstream.host})", client["seen"]
    return ("vpn_unknown" if _in(upstream.host, nets) else "host"), upstream.host, None


async def listing(panel: Any) -> dict[str, Any]:
    """{checked, total, groups: [{kind, who, seen, sites: [{…, address, error}]}]} — największe grupy pierwsze."""
    rows = panel.db.fetchall("SELECT * FROM sites WHERE kind = 'proxy' AND enabled = 1 AND archived = 0 ORDER BY id")
    from . import sleep

    asleep = sleep.asleep_sites(panel, rows)
    rows = [s for s in rows if s["id"] not in asleep]  # śpiąca aplikacja nie odpowiada celowo, a obudzi się przy wejściu
    results = await proxy_health.check(panel, rows)
    down = [s for s in rows if s["id"] in results and results[s["id"]].get("status") is None]
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    if down:
        nodes = {n["id"]: n for n in panel.db.all("nodes")}
        hosts, nets = await _vpn(panel)
        for site in down:
            upstream = proxy_state.resolve_target(panel, site.get("target"), nodes)
            kind, who, seen = _reason(site, upstream, nodes, hosts, nets)
            group = groups.setdefault((kind, who), {"kind": kind, "who": who, "seen": seen, "sites": []})
            error = results[site["id"]].get("error")
            group["sites"].append({"id": site["id"], "domains": site.get("domains") or [], "app_id": site.get("app_id"),
                                   "address": f"{upstream.host}:{upstream.port}" if upstream else None, "error": error if error != "?" else None})  # fmt: skip
    # „?” = cel nieznany panelowi, bez pytania bramki; same takie wyniki przy brakujących oznaczają, że bramka milczy
    checked = len(results) == len(rows) or any(r.get("error") != "?" for r in results.values())
    return {"checked": checked, "total": len(down), "groups": sorted(groups.values(), key=lambda g: -len(g["sites"]))}


async def apply(panel: Any, ids: list[int], action: str) -> int:
    """Wyłącza / archiwizuje / usuwa wskazane strony. Strony aplikacji usuwa się razem z aplikacją, więc te zostają."""
    from . import dns

    done = 0
    for site_id in ids:
        site = panel.db.get("sites", site_id)
        if not site or site.get("archived") or (action == "delete" and site.get("app_id")):
            continue
        if action == "delete":
            await dns.remove_records(panel, site_id)
            panel.db.delete("sites", site_id)
        else:
            panel.db.update("sites", site_id, enabled=0, **({"archived": 1} if action == "archive" else {}))
        done += 1
    return done


