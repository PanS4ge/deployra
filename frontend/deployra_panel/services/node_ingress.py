"""Wejście węzła (panel): jeden przekierowany port na węźle zamiast portu na każdą aplikację.

Na węźle działa kontener `deployra-ingress` (nginx) na porcie `nodes.ingress_port`. Bramka kieruje domeny aplikacji
tego węzła na `węzeł:ingress_port` z tajnym nagłówkiem, a ingress — po nagłówku Host — do kontenera aplikacji
w sieci Dockera (`app-<slug>:<port w kontenerze>`, strony statyczne: `deployra-static:80`).
Panel przelicza trasy przy każdej wysyłce stanu proxy (wdrożenie, zmiana domen, usunięcie aplikacji).
"""

from __future__ import annotations

import ipaddress
import secrets
from typing import Any

import httpx
from loguru import logger

from deployra_common.client import RemoteError
from deployra_common.schemas import Upstream

from ..context import LOCAL_UPSTREAM
from ..i18n import t

HEADER = "X-Deployra-Ingress"
RELAY_PORTS = (8480, 8481, 18480, 28480)  # przekaźnik do sieci lokalnej: pierwszy wolny


def app_upstream(spec: Any) -> str | None:
    """Gdzie ingress znajdzie aplikację w sieci Dockera węzła (None — aplikacja nie przechodzi przez ingress)."""
    if (spec.endpoint or "local") != "local":  # CT na Proxmoxie ma własny adres
        return None
    kind = spec.source.kind
    if kind == "static" or (kind == "git" and spec.source.git_static_dir):
        return "deployra-static:80"
    if kind in ("image", "runtime", "git") and spec.container_port:
        return f"app-{spec.slug}:{spec.container_port}"
    if kind == "compose" and spec.network and spec.container_port:  # stack konta na węzeł: główny kontener jest w sieci konta
        return f"app-{spec.slug}:{spec.container_port}"
    return None


def app_route(panel: Any, app: dict) -> dict[str, Any] | None:
    from . import deploy

    try:
        spec, _ = deploy.load(panel, app)
    except Exception:  # noqa: BLE001 — uszkodzona specyfikacja nie może zablokować pozostałych aplikacji
        return None
    upstream = app_upstream(spec) if spec.domains else None
    return {"domains": list(spec.domains), "upstream": upstream} if upstream else None


def is_lan(target: dict | None) -> bool:
    """Cel w sieci lokalnej węzła: ruch podaje dalej sam węzeł, bramka nie musi widzieć tego adresu."""
    return bool(target and target.get("relay") and target.get("via_node"))


def lan_sites(panel: Any, node_id: int) -> list[dict[str, Any]]:
    """Hosty proxy (także wyłączone), które idą przez ten węzeł do jego sieci lokalnej."""
    rows = panel.db.fetchall("SELECT * FROM sites WHERE kind = 'proxy'")
    return [r for r in rows if is_lan(r.get("target")) and int(r["target"]["via_node"]) == node_id]


def entry_port(node: dict | None) -> int | None:
    """Port nginx na węźle: wspólne wejście albo sam przekaźnik do sieci lokalnej."""
    port = (node.get("ingress_port") or node.get("relay_port")) if node and node.get("ingress_secret") else None
    return int(port) if port else None


def routes_for(panel: Any, node_id: int) -> list[dict[str, Any]]:
    routes = [{"domains": s["domains"], "upstream": f"{s['target']['host']}:{s['target']['port']}"} for s in lan_sites(panel, node_id) if s["enabled"]]
    if not enabled(panel.db.get("nodes", node_id)):  # sam przekaźnik: aplikacje zostają na własnych portach
        return routes
    for app in panel.db.fetchall("SELECT * FROM apps WHERE node_id = ?", [node_id]):
        route = app_route(panel, app)
        if route:
            routes.append(route)
    return routes


def reachable(node: dict) -> bool:
    """Czy bramka dosięgnie strony na tym węźle bez osobnego otwartego portu: tunel, VPN, sieć lokalna albo wspólne wejście."""
    address = str(node.get("proxy_address") or "")
    try:
        local = ipaddress.ip_address(address).is_private
    except ValueError:
        local = address == LOCAL_UPSTREAM
    return node.get("transport") != "direct" or bool(node.get("external_wg")) or local or enabled(node)


def enabled(node: dict | None) -> bool:
    return bool(node and node.get("ingress_port") and node.get("ingress_secret"))


def _secret(panel: Any, node: dict) -> str:
    return panel.sealer.unseal(node["ingress_secret"])


def for_site(panel: Any, row: dict, nodes: dict[int, dict]) -> tuple[Upstream, str] | None:
    """Host proxy aplikacji na węźle z wejściem → (upstream węzeł:ingress_port, linia nginx z tajnym nagłówkiem)."""
    target = row.get("target") or {}
    if is_lan(target):
        node = nodes.get(int(target["via_node"]))
        port, host = entry_port(node), panel.node_upstream_host(node) if node else None
        if not port or not host:
            return None
        return (Upstream(scheme="http", host=host, port=port, path=target.get("path") or ""),
                f'proxy_set_header {HEADER} "{_secret(panel, node)}";')  # fmt: skip
    if target.get("type") != "node" or not row.get("app_id"):
        return None
    node = nodes.get(int(target.get("node_id") or 0))
    if not enabled(node):
        return None
    app = panel.db.get("apps", row["app_id"])
    if not app or app.get("node_id") != node["id"] or not app_route(panel, app):
        return None
    host = panel.node_upstream_host(node)
    if not host:
        return None
    return Upstream(scheme="http", host=host, port=int(node["ingress_port"])), f'proxy_set_header {HEADER} "{_secret(panel, node)}";'


async def sync_node(panel: Any, node: dict) -> dict[str, Any]:
    body = {"port": entry_port(node), "secret": _secret(panel, node), "routes": routes_for(panel, node["id"])}
    return await panel.node_client(node).put("/api/ingress", json=body, timeout=httpx.Timeout(120, connect=5))  # węzeł, który padł, nie może wstrzymać bramki


async def sync_all(panel: Any) -> None:
    """Przed wysyłką stanu do bramek: trasy na każdym węźle z wejściem (błąd jednego węzła nie blokuje reszty)."""
    for node in panel.db.fetchall("SELECT * FROM nodes WHERE (ingress_port IS NOT NULL OR relay_port IS NOT NULL) AND status = 'paired'"):
        if not entry_port(node):
            continue
        try:
            if not enabled(node) and not lan_sites(panel, node["id"]):  # ostatnia strona z LAN zniknęła: port nie jest już potrzebny
                await panel.node_client(node).delete("/api/ingress")
                panel.db.update("nodes", node["id"], relay_port=None, ingress_secret=None)
                continue
            await sync_node(panel, node)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Wejście węzła {node['name']}: {exc}")


def _error(exc: Exception) -> str:
    if isinstance(exc, RemoteError):
        return t("nodes.ingress.update_node") if exc.status == 404 else (getattr(exc, "detail", None) or str(exc))
    if isinstance(exc, httpx.HTTPError):
        return t("msg.node_not_responding")
    return str(exc) or type(exc).__name__


async def ensure_relay(panel: Any, node: dict) -> None:
    """Przed zapisem strony z sieci lokalnej węzła: działające wejście wystarczy, inaczej sam przekaźnik na wolnym porcie."""
    if node.get("status") != "paired":
        raise ValueError(t("nodes.not_paired"))
    if entry_port(node):
        return
    if not reachable(node):  # publiczny węzeł: nie zgadujemy, które porty przepuszcza dostawca
        raise ValueError(t("site.lan_need_entry", node=node["name"]))
    secret = panel.sealer.seal(secrets.token_urlsafe(32))
    error: Exception | None = None
    for port in RELAY_PORTS:
        panel.db.update("nodes", node["id"], relay_port=port, ingress_secret=secret)
        try:
            await sync_node(panel, panel.node(node["id"]))
            return
        except Exception as exc:  # noqa: BLE001 — port zajęty: próbujemy następny
            error = exc
            panel.db.update("nodes", node["id"], relay_port=None, ingress_secret=None)
            if not isinstance(exc, RemoteError) or exc.status != 409:
                break
    raise ValueError(_error(error)) from None


async def enable(panel: Any, node: dict, port: int) -> dict[str, Any]:
    """Włącza (albo przenosi na inny port) wejście węzła i przepina hosty proxy jego aplikacji."""
    if not 1 <= int(port) <= 65535:
        raise ValueError(t("nodes.ingress.bad_port"))
    if node.get("status") != "paired":
        raise ValueError(t("nodes.not_paired"))
    previous = {"ingress_port": node.get("ingress_port"), "ingress_secret": node.get("ingress_secret"), "relay_port": node.get("relay_port")}
    secret = node.get("ingress_secret") or panel.sealer.seal(secrets.token_urlsafe(32))
    panel.db.update("nodes", node["id"], ingress_port=int(port), ingress_secret=secret, relay_port=None)
    node = panel.node(node["id"])
    try:
        result = await sync_node(panel, node)
    except Exception as exc:  # noqa: BLE001 — węzeł nie przyjął (stara wersja, port zajęty): wracamy do poprzedniego stanu
        panel.db.update("nodes", node["id"], **previous)
        raise ValueError(_error(exc)) from None
    from . import proxy_state

    pushed = await proxy_state.push(panel)
    return {"port": int(port), "routes": result.get("routes"), "gateway": proxy_state.push_message(pushed)[0]}


async def disable(panel: Any, node: dict) -> dict[str, Any]:
    """Wyłącza wejście: hosty proxy wracają na porty aplikacji (które muszą być wtedy dostępne z bramki)."""
    keep = entry_port(node) if lan_sites(panel, node["id"]) else None  # strony z sieci lokalnej dalej potrzebują tego portu
    panel.db.update("nodes", node["id"], ingress_port=None, relay_port=keep, ingress_secret=node["ingress_secret"] if keep else None)
    from . import proxy_state

    pushed = await proxy_state.push(panel)
    if keep:
        return {"gateway": proxy_state.push_message(pushed)[0]}
    try:
        await panel.node_client(node).delete("/api/ingress")
    except Exception as exc:  # noqa: BLE001 — kontener zostanie, ale bramka już go nie używa
        logger.warning(f"Wejście węzła {node['name']}: nie usunięto kontenera: {exc}")
    return {"gateway": proxy_state.push_message(pushed)[0]}
