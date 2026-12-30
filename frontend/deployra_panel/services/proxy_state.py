"""Budowanie pożądanego stanu proxy z bazy i wysyłka do Deployra-WG."""

from __future__ import annotations

import re
from typing import Any

from loguru import logger
from pydantic import ValidationError

from deployra_common.schemas import AccessClient, AccessList, AccessUser, ProxyLocation, ProxyState, Site, Stream, Upstream

from ..i18n import t
from . import file_links, forward_auth, node_ingress


def resolve_target(panel: Any, target: dict | None, nodes: dict[int, dict]) -> Upstream | None:
    """Cel w bazie → Upstream z adresem widzianym przez bramkę (IP węzła w tunelu)."""
    if not target:
        return None
    if node_ingress.is_lan(target):  # sieć lokalna węzła: bramka widzi tylko węzeł
        node = nodes.get(int(target["via_node"]))
        port, host = node_ingress.entry_port(node), panel.node_upstream_host(node) if node else None
        return Upstream(scheme="http", host=host, port=port, path=target.get("path") or "") if port and host else None
    if target.get("type") == "node":
        node = nodes.get(int(target.get("node_id") or 0))
        if not node:
            return None
        host = panel.node_upstream_host(node)
        if not host:
            return None
    else:
        host = target.get("host")
    return Upstream(scheme=target.get("scheme", "http"), host=host, port=int(target["port"]), path=target.get("path") or "")


def site_model(panel: Any, row: dict, nodes: dict[int, dict], asleep: bool = False,
               files: tuple[set[str], Upstream | None] = (set(), None)) -> Site | None:  # fmt: skip
    try:
        upstream = resolve_target(panel, row.get("target"), nodes) if row["kind"] == "proxy" else None
        if row["kind"] == "proxy" and upstream is None:
            return None
        locations = []
        for loc in row.get("locations") or []:
            loc_up = resolve_target(panel, loc.get("target"), nodes)
            if loc_up:
                locations.append(ProxyLocation(path=loc["path"], upstream=loc_up, advanced=loc.get("advanced") or ""))
        via = node_ingress.for_site(panel, row, nodes) if row["kind"] == "proxy" else None
        if via:  # aplikacja na węźle z wejściem: przez jeden port węzła, z tajnym nagłówkiem (w lokacji — tam działa proxy_set_header)
            upstream = via[0]
            if not any(loc.path == "/" for loc in locations):
                locations.insert(0, ProxyLocation(path="/", upstream=upstream, advanced=via[1]))
        if row["kind"] == "proxy":
            if files[1] and file_links.only_files(row):  # adres panelu mógł się zmienić od założenia hosta
                upstream = files[1].model_copy(update={"path": file_links.PREFIX})
            file_links.add_location(row, locations, *files)
        tunnel = row.get("ingress") == "cloudflare"  # HTTPS kończy się na krawędzi Cloudflare
        return Site(
            id=row["id"],
            kind=row["kind"],
            domains=row["domains"],
            upstream=upstream,
            redirect=row.get("redirect"),
            locations=locations,
            cert_id=None if tunnel else row.get("cert_id"),
            ssl_forced=bool(row["ssl_forced"]) and not tunnel,
            http2=bool(row["http2"]),
            http3=bool(row.get("http3")),  # kolumna z migracji v22; przed nią wiersz nie ma klucza
            hsts=bool(row["hsts"]),
            hsts_subdomains=bool(row["hsts_subdomains"]),
            block_exploits=bool(row["block_exploits"]),
            websockets=bool(row["websockets"]),
            caching=bool(row["caching"]),
            trust_forwarded_proto=bool(row["trust_forwarded_proto"]) or tunnel,
            access_list_id=row.get("access_list_id"),
            advanced=row.get("advanced") or "",
            max_body_mb=row.get("max_body_mb") or 100,
            enabled=bool(row["enabled"]),
            asleep=asleep and row["kind"] == "proxy",
            guard=row.get("guard") or None,
            maintenance=row.get("maintenance") or None,
        )
    except (ValidationError, ValueError, KeyError, TypeError) as exc:
        logger.warning(f"Host #{row.get('id')} pominięty: {exc}")
        return None


def build_state(panel: Any, gateway_id: int | None = None) -> ProxyState:
    db = panel.db
    nodes = {n["id"]: n for n in db.all("nodes")}
    site_rows = db.all("sites")
    if gateway_id is not None:
        def site_belongs_to_gw(s: dict) -> bool:
            if s.get("gateway_id"):
                return s["gateway_id"] == gateway_id
            tg = s.get("target") or {}
            if tg.get("type") == "node" and tg.get("node_id"):
                n = nodes.get(int(tg["node_id"]))
                if n and n.get("gateway_id"):
                    return n["gateway_id"] == gateway_id
            return True

        site_rows = [s for s in site_rows if site_belongs_to_gw(s)]
    from . import sleep

    asleep = sleep.asleep_sites(panel, site_rows)
    shared = file_links.used_domains(panel)
    files = (shared, file_links.panel_upstream(panel) if shared or any(file_links.only_files(s) for s in site_rows) else None)
    sites = [s for s in (site_model(panel, row, nodes, row["id"] in asleep, files) for row in site_rows) if s]
    streams = []
    for row in db.all("streams"):
        host = row["upstream_host"]
        if row.get("node_id"):
            node = nodes.get(row["node_id"])
            if gateway_id is not None and node and node.get("gateway_id") and node["gateway_id"] != gateway_id:
                continue
            host = panel.node_upstream_host(node) if node else None
        if not host:
            continue
        try:
            streams.append(
                Stream(id=row["id"], listen_port=row["listen_port"], upstream_host=host, upstream_port=row["upstream_port"],
                       tcp=bool(row["tcp"]), udp=bool(row["udp"]), enabled=bool(row["enabled"]))
            )  # fmt: skip
        except ValidationError as exc:
            logger.warning(f"Stream #{row['id']} pominięty: {exc}")
    from . import access_accounts, sftp_access

    if entry := sftp_access.entry_stream(panel, gateway_id):
        streams.append(entry)
    acls = []
    for row in db.all("access_lists"):
        mode = access_accounts.mode_of(row)
        users = (access_accounts.htpasswd_users(panel, row["id"]) or list(row.get("users") or [])) if mode == "basic" else []
        acls.append(
            AccessList(
                id=row["id"], name=row["name"], satisfy_any=bool(row["satisfy_any"]), pass_auth=bool(row["pass_auth"]) and mode == "basic",
                deployra_login=mode == "deployra",
                users=[AccessUser(**u) for u in users],
                clients=[AccessClient(**c) for c in row.get("clients") or []],
                open_paths=row.get("open_paths") or [],
            )
        )  # fmt: skip
    default_page = db.setting("default_page", "deployra")
    default_target_raw = db.setting("default_page_target", "")
    default_upstream = None
    if default_page == "passthrough" and default_target_raw:
        try:
            if default_target_raw.startswith("app:"):
                app_id = int(default_target_raw.removeprefix("app:"))
                app = db.get("apps", app_id)
                if app:
                    node = nodes.get(app.get("node_id"))
                    host = panel.node_upstream_host(node) if node else None
                    if host and app.get("host_port"):
                        default_upstream = Upstream(scheme="http", host=host, port=int(app["host_port"]), path="")
            elif default_target_raw.startswith("site:"):
                site_id = int(default_target_raw.removeprefix("site:"))
                site_row = db.get("sites", site_id)
                if site_row and site_row.get("target"):
                    default_upstream = resolve_target(panel, site_row["target"], nodes)
            elif "://" in default_target_raw or ":" in default_target_raw:
                raw = default_target_raw
                scheme = "http"
                if "://" in raw:
                    scheme, raw = raw.split("://", 1)
                path = ""
                if "/" in raw:
                    raw, path = raw.split("/", 1)
                    path = "/" + path
                host, port_str = raw.split(":", 1) if ":" in raw else (raw, "80")
                default_upstream = Upstream(scheme=scheme, host=host.strip("[]"), port=int(port_str), path=path)
        except Exception as exc:
            logger.warning(f"Nie udało się ustalić default_upstream dla {default_target_raw}: {exc}")
    return ProxyState(
        sites=sites,
        streams=streams,
        access_lists=acls,
        default_page=default_page if default_page in ("404", "deployra", "passthrough") else "deployra",
        default_upstream=default_upstream,
        default_html=(db.setting("default_page_html") or None) if default_page == "custom" else None,
        panel_auth=forward_auth.panel_auth(panel) if any(a.deployra_login for a in acls) else None,
    )


def login_gaps(panel: Any, site: dict) -> list[str]:
    """Którędy da się wejść na ten host z pominięciem jego listy dostępu (ostrzeżenia w formularzu hosta)."""
    from . import node_join  # przy starcie zamknąłby pętlę importów przez `deploy`

    if not site.get("access_list_id") or site["kind"] != "proxy":
        return []
    out = []
    if re.search(r"^\s*location\b", site.get("advanced") or "", re.M):
        out.append(t("access.gap_location"))
    if not site.get("cert_id") and site.get("ingress") != "cloudflare" and not site.get("trust_forwarded_proto"):
        out.append(t("access.gap_http"))
    target = site.get("target") or {}
    node = panel.db.get("nodes", int(target.get("node_id") or 0)) if target.get("type") == "node" else None
    if node and not node_ingress.for_site(panel, site, {node["id"]: node}):  # przez wspólne wejście aplikacja nie ma własnego portu
        opened = node_join.all_ports(node.get("open_ports"))
        if not opened or int(target["port"]) in opened:
            out.append(t("access.gap_port", port=target["port"], node=node["name"]))
    return out


async def push(panel: Any) -> dict:
    """Wysyła pełny stan do bramki (lub bramek). Zwraca {ok, status, message}."""
    await node_ingress.sync_all(panel)  # najpierw trasy na węzłach z wejściem, potem bramka kieruje na nie ruch
    gateways = [g for g in panel.gateways() if g.get("secret")]
    if not gateways:
        client = panel.gateway_client()
        if not client:
            return {"ok": False, "status": "no-gateway", "message": t("proxy.msg.no_gateway")}
        state = build_state(panel)
        result = await client.put("/api/proxy", json=state.model_dump(mode="json"))
    else:
        results = []
        edge = panel.edge_row()
        for gw in gateways:
            client = panel.client_for_gateway(gw)
            if not client:
                continue
            # Jeśli jest aktywna bramka brzegowa, hub WireGuard nie wystawia hostów publicznych
            if edge and edge.get("secret") and gw.get("role") == "hub":
                state = ProxyState()
            else:
                state = build_state(panel, gateway_id=gw["id"])
            try:
                res = await client.put("/api/proxy", json=state.model_dump(mode="json"))
            except Exception as exc:  # noqa: BLE001 — bramka nieosiągalna: zgłaszamy, zamiast udawać, że przyjęła
                logger.warning(f"Błąd wysyłki proxy do bramki #{gw['id']}: {exc}")
                res = {"ok": False, "status": "unreachable", "message": str(exc) or type(exc).__name__}
            results.append({**res, "gateway": gateway_label(gw), "role": gw.get("role")})
        result = combine(results)
    from .sync import push_edge_routes

    await push_edge_routes(panel)
    if result.get("status") != "rejected" and panel.db.setting("cf_tunnel_id"):
        from . import cloudflared

        try:
            await cloudflared.sync(panel)
        except cloudflared.TunnelError as exc:
            result = {**result, "status": "pending", "ok": False, "message": f"Cloudflare Tunnel: {exc}"}
    return result


async def gateways_older_than(panel: Any, since: tuple[int, int, int]) -> list[str]:
    """Nazwy bramek w wersji starszej niż `since`; nieosiągalne pomija."""
    from deployra_common.updates import parse_version

    old = []
    for gw in panel.gateways():
        client = panel.client_for_gateway(gw) if gw.get("secret") else None
        try:
            version = parse_version((await client.get("/api/update", timeout=5)).get("version")) if client else None
        except Exception:  # noqa: BLE001 — o nieosiągalnej bramce mówi już wynik wysyłki
            continue
        if version and tuple(version[:3]) < since:
            old.append(gateway_label(gw))
    return old


def gateway_label(gw: dict) -> str:
    return str(gw.get("name") or gw.get("public_host") or f"#{gw.get('id')}")


def combine(results: list[dict]) -> dict:
    """Wyniki wszystkich bramek → jeden komunikat. Błąd którejkolwiek (odrzucona konfiguracja, brak połączenia,
    brak potwierdzenia przeładowania) jest widoczny z nazwą bramki — host mógł działać na hubie, a nie na krawędzi."""
    if not results:
        return {"ok": False, "status": "no-gateway", "message": t("proxy.msg.no_gateway")}
    bad = [r for r in results if r.get("status") not in ("applied", "written")]
    rejected = next((r for r in bad if r.get("status") == "rejected"), None)
    if rejected:
        result = {**rejected, "message": f"{rejected['gateway']}: {rejected.get('message') or ''}".strip()}
    elif bad:
        detail = "; ".join(f"{r['gateway']}: {r.get('message') or r.get('status')}" for r in bad)
        result = {"ok": False, "status": "pending", "message": detail}
    else:
        result = dict(results[0])
    result["gateways"] = results
    return result


def push_message(result: dict) -> tuple[str, str]:
    status = result.get("status")
    if status == "applied":
        return t("proxy.msg.applied"), "ok"
    if status == "written":
        return t("proxy.msg.written"), "ok"
    if status == "pending":
        return t("proxy.msg.pending", error=result.get("message")), "warn"
    if status == "no-gateway":
        return result["message"], "warn"
    return t("proxy.msg.rejected", error=result.get("message")), "err"


# --- passthrough: host, którego ruch idzie dalej przez tunel (bramka → wg / węzeł → cel) --------------

_EXTERNAL_CACHE: dict[str, Any] = {"at": 0.0, "routes": {}}
_BACKGROUND: set[Any] = set()


async def _fetch_external(panel: Any, timeout: float) -> dict[str, list[str]]:
    import asyncio
    import time

    routes: dict[str, list[str]] = {}
    client = panel.gateway_client()
    if client:
        try:
            data = await asyncio.wait_for(client.get("/api/external-wg"), timeout)
            routes = {x.get("label") or x["name"]: x["routes"] for x in data.get("tunnels") or []}  # „przez Cezary” zamiast „przez wg1”
        except Exception:  # noqa: BLE001 — stara bramka albo brak połączenia: zostaje ogólna etykieta
            routes = _EXTERNAL_CACHE["routes"]
    _EXTERNAL_CACHE.update(at=time.time(), routes=routes, refreshing=False)
    return routes


async def _external_routes(panel: Any) -> dict[str, list[str]]:
    """Podsieci zewnętrznych WireGuardów bramki (np. wg1 → 10.8.0.0/24); pamiętane minutę.

    Starszy odczyt wraca od razu, a odświeżenie idzie w tle — lista hostów nie czeka na bramkę."""
    import asyncio
    import time

    age = time.time() - _EXTERNAL_CACHE["at"]
    if age < 60:
        return _EXTERNAL_CACHE["routes"]
    if not _EXTERNAL_CACHE["at"]:  # pierwszy raz po starcie panelu: krótko czekamy
        return await _fetch_external(panel, 1.5)
    if not _EXTERNAL_CACHE.get("refreshing"):
        _EXTERNAL_CACHE["refreshing"] = True
        task = asyncio.create_task(_fetch_external(panel, 3))
        _BACKGROUND.add(task)
        task.add_done_callback(_BACKGROUND.discard)
    return _EXTERNAL_CACHE["routes"]


async def passthrough(panel: Any, sites: list[dict], nodes: dict[int, dict]) -> dict[int, str]:
    """site_id → przez co idzie ruch (nazwa tunelu albo węzła), dla hostów kierowanych na adres za tunelem."""
    import ipaddress

    out: dict[int, str] = {}
    candidates = [s for s in sites if (s.get("target") or {}).get("type") == "address"]
    if not candidates:
        return out
    external = await _external_routes(panel)
    gateway = panel.gateway() or {}
    for site in candidates:
        target = site["target"]
        if target.get("via_node") and nodes.get(int(target["via_node"])):
            edge = panel.edge_row()
            chain = [gateway_label(edge)] if edge and edge.get("secret") else []  # np. „oracle → Cezary”
            out[site["id"]] = " → ".join([*chain, nodes[int(target["via_node"])]["name"]])
            continue
        try:
            address = ipaddress.ip_address(str(target.get("host") or "").strip("[]"))
        except ValueError:
            continue  # nazwa hosta — nie zgadujemy
        inside = lambda nets: any(address in ipaddress.ip_network(n, strict=False) for n in nets or [])  # noqa: E731
        label = next((name for name, nets in external.items() if inside(nets)), None)
        label = label or next((n["name"] for n in nodes.values() if inside(n.get("lan_subnets"))), None)
        if not label and gateway.get("subnet") and inside([gateway["subnet"]]):
            label = "WireGuard"
        if not label and address.is_private and not address.is_loopback:
            label = t("proxy.via_tunnel")
        if label:
            out[site["id"]] = label
    return out
