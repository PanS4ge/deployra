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


def routes_for(panel: Any, node_id: int) -> list[dict[str, Any]]:
    routes = []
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
    body = {"port": int(node["ingress_port"]), "secret": _secret(panel, node), "routes": routes_for(panel, node["id"])}
    return await panel.node_client(node).put("/api/ingress", json=body, timeout=httpx.Timeout(120, connect=5))  # węzeł, który padł, nie może wstrzymać bramki


async def sync_all(panel: Any) -> None:
    """Przed wysyłką stanu do bramek: trasy na każdym węźle z wejściem (błąd jednego węzła nie blokuje reszty)."""
    for node in panel.db.fetchall("SELECT * FROM nodes WHERE ingress_port IS NOT NULL AND status = 'paired'"):
        if not enabled(node):
            continue
        try:
            await sync_node(panel, node)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Wejście węzła {node['name']}: {exc}")


def _error(exc: Exception) -> str:
    if isinstance(exc, RemoteError):
        return t("nodes.ingress.update_node") if exc.status == 404 else (getattr(exc, "detail", None) or str(exc))
    if isinstance(exc, httpx.HTTPError):
        return t("msg.node_not_responding")
    return str(exc) or type(exc).__name__


async def enable(panel: Any, node: dict, port: int) -> dict[str, Any]:
    """Włącza (albo przenosi na inny port) wejście węzła i przepina hosty proxy jego aplikacji."""
    if not 1 <= int(port) <= 65535:
        raise ValueError(t("nodes.ingress.bad_port"))
    if node.get("status") != "paired":
        raise ValueError(t("nodes.not_paired"))
    previous = {"ingress_port": node.get("ingress_port"), "ingress_secret": node.get("ingress_secret")}
    secret = node.get("ingress_secret") or panel.sealer.seal(secrets.token_urlsafe(32))
    panel.db.update("nodes", node["id"], ingress_port=int(port), ingress_secret=secret)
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
    panel.db.update("nodes", node["id"], ingress_port=None, ingress_secret=None)
    from . import proxy_state

    pushed = await proxy_state.push(panel)
    try:
        await panel.node_client(node).delete("/api/ingress")
    except Exception as exc:  # noqa: BLE001 — kontener zostanie, ale bramka już go nie używa
        logger.warning(f"Wejście węzła {node['name']}: nie usunięto kontenera: {exc}")
    return {"gateway": proxy_state.push_message(pushed)[0]}
