"""Diagnostyka hosta proxy krok po kroku: DNS → certyfikat → trasa do celu → HTTPS z zewnątrz. Każdy krok mówi, co
jest nie tak i co zrobić — tak, by błąd typu ERR_SSL_UNRECOGNIZED_NAME_ALERT nie zostawiał użytkownika z niczym."""

from __future__ import annotations

import asyncio
import ipaddress
import ssl
from typing import Any

import httpx

from deployra_common.client import RemoteError

from ..i18n import t
from . import proxy_state

# Zakresy IPv4 Cloudflare (https://www.cloudflare.com/ips-v4) — domena „za pomarańczową chmurką” wskazuje na nie, nie na bramkę
CLOUDFLARE = [ipaddress.ip_network(n) for n in (
    "173.245.48.0/20", "103.21.244.0/22", "103.22.200.0/22", "103.31.4.0/22", "141.101.64.0/18", "108.162.192.0/18",
    "190.93.240.0/20", "188.114.96.0/20", "197.234.240.0/22", "198.41.128.0/17", "162.158.0.0/15", "104.16.0.0/13",
    "104.24.0.0/14", "172.64.0.0/13", "131.0.72.0/22")]  # fmt: skip
CF_PORTS = {80, 8080, 8880, 2052, 2082, 2086, 2095, 443, 2053, 2083, 2087, 2096, 8443}
_TRANSPORT: httpx.AsyncBaseTransport | None = None  # testy podmieniają


def is_cloudflare(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return addr.version == 4 and any(addr in net for net in CLOUDFLARE)


async def resolve(host: str | None) -> set[str]:
    if not host:
        return set()
    host = host.strip("[]")
    try:
        return {str(ipaddress.ip_address(host))}
    except ValueError:
        pass
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, None)
    except OSError:
        return set()
    return {info[4][0] for info in infos}


def _private(host: str) -> bool:
    try:
        addr = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return addr.is_private or addr.is_loopback


def _step(name: str, ok: bool | None, detail: str | None = None, hint: str | None = None, fix: dict | None = None) -> dict:
    """ok: True — dobrze, False — błąd, None — uwaga (działa, ale warto wiedzieć)."""
    return {"name": name, "ok": ok, "detail": detail, "hint": hint, "fix": fix}


async def gateway_ips(panel: Any) -> set[str]:
    ips = set(await resolve((panel.gateway() or {}).get("public_host")))
    edge = panel.edge_row()
    if edge and edge.get("secret"):
        ips |= await resolve(edge.get("public_host"))
    configured = (panel.db.setting("public_ip") or "").strip()
    if configured:
        ips.add(configured)
    return ips


async def dns_steps(panel: Any, site: dict) -> list[dict]:
    if (site.get("ingress") or "public") != "public":
        return []  # ruch przez Cloudflare Tunnel — DNS ustawia tunel
    expected = await gateway_ips(panel)
    out = []
    for domain in [d for d in site.get("domains") or [] if not d.startswith("*.")][:5]:
        name = t("doctor.dns", domain=domain)
        ips = await resolve(domain)
        if not ips:
            out.append(_step(name, False, t("doctor.dns_none"), t("doctor.dns_none_hint", ip=", ".join(sorted(expected)) or "?")))
        elif ips & expected:
            out.append(_step(name, True, ", ".join(sorted(ips))))
        elif all(is_cloudflare(ip) for ip in ips):
            out.append(_step(name, None, t("doctor.dns_cf", ips=", ".join(sorted(ips))), t("doctor.dns_cf_hint")))
        elif expected:
            out.append(_step(name, False, ", ".join(sorted(ips)), t("doctor.dns_other_hint", ip=", ".join(sorted(expected)))))
        else:
            out.append(_step(name, None, ", ".join(sorted(ips))))
    return out


def cert_hint(error: str) -> str:
    """Podpowiedź do typowych błędów lego / Let's Encrypt."""
    low = (error or "").lower()
    for needle, key in (("accept-tos", "doctor.cert_err_lego"), ("flag provided but not defined", "doctor.cert_err_lego"),
                        ("ratelimit", "doctor.cert_err_rate"), ("too many", "doctor.cert_err_rate"),
                        ("nxdomain", "doctor.cert_err_dns"), ("no valid ip", "doctor.cert_err_dns"), ("dns problem", "doctor.cert_err_dns"),
                        ("caa", "doctor.cert_err_caa"), ("timeout", "doctor.cert_err_reach"), ("connection refused", "doctor.cert_err_reach"),
                        ("unauthorized", "doctor.cert_err_reach"), ("404", "doctor.cert_err_reach"),
                        ("cloudflare", "doctor.cert_err_cf_token")):  # fmt: skip
        if needle in low:
            return t(key)
    return t("doctor.cert_err_generic")


def cert_step(panel: Any, site: dict) -> dict:
    name = t("doctor.cert")
    if site.get("ingress") == "cloudflare":
        return _step(name, True, t("proxy.cf_https"))
    fix = {"url": f"/proxy/hosts/{site['id']}/fix-cert", "label": t("doctor.fix_cert")}
    cert = panel.db.get("certificates", site["cert_id"]) if site.get("cert_id") else None
    if not cert:
        return _step(name, False, t("doctor.cert_none"), t("doctor.cert_none_hint"), fix)
    status = cert.get("status")
    detail = f"#{cert['id']} · {', '.join(cert.get('domains') or [])}"
    if status == "issuing":
        return _step(name, None, detail, t("doctor.cert_issuing"))
    if status in ("error", "missing", "expired", "new"):
        error = cert.get("error") or t(f"status.{status}")
        return _step(name, False, f"{detail} · {error}"[:400], cert_hint(error) if status == "error" else t("doctor.cert_none_hint"), fix)
    if cert.get("staging"):
        return _step(name, None, detail, t("doctor.cert_staging"), fix)
    if cert.get("self_signed"):
        return _step(name, None, detail, t("doctor.cert_self_signed"), fix)
    return _step(name, True, detail + (f" · {t('doctor.until', date=str(cert['expires_at'])[:10])}" if cert.get("expires_at") else ""))


async def route_steps(panel: Any, site: dict) -> list[dict]:
    """Odcinki trasy: panel → węzeł (API), węzeł → cel (TCP), bramka → cel (HTTP, jak nginx)."""
    target = site.get("target") or {}
    nodes = {n["id"]: n for n in panel.db.all("nodes")}
    upstream = proxy_state.resolve_target(panel, target, nodes)
    hops: list[dict[str, Any]] = []
    node = nodes.get(int(target.get("via_node") or target.get("node_id") or 0))
    if node:
        name = t("route.panel_node", node=node["name"])
        try:
            await panel.node_client(node).get("/api/vitals")
            hops.append(_step(name, True))
        except (RemoteError, httpx.HTTPError) as exc:
            hops.append(_step(name, False, getattr(exc, "detail", None) or str(exc), t("route.hint_node")))
        if target.get("type") == "address" and upstream:
            name = t("route.node_target", node=node["name"], target=f"{target['host']}:{target['port']}")
            try:
                probe = await panel.node_client(node).post("/api/net/probe", json={"host": target["host"], "port": int(target["port"])})
                hops.append(_step(name, bool(probe.get("ok")), probe.get("error") or (f"{probe.get('ms')} ms" + (f" · {probe['via']}" if probe.get("via") else "")),
                                  None if probe.get("ok") else t("route.hint_target")))  # fmt: skip
            except (RemoteError, httpx.HTTPError) as exc:
                hops.append(_step(name, False, getattr(exc, "detail", None) or str(exc), t("route.hint_old_node")))
    client = panel.gateway_client()
    if not upstream:
        if site.get("kind") == "proxy":
            hops.append(_step(t("doctor.target"), False, None, t("doctor.target_none")))
        return hops
    if client:
        host = f"[{upstream.host}]" if ":" in upstream.host else upstream.host
        url = f"{upstream.scheme}://{host}:{upstream.port}{upstream.path or '/'}"
        name = t("route.gateway_target", target=f"{upstream.host}:{upstream.port}")
        try:
            check = await client.post("/api/check", json={"url": url, "host": (site.get("domains") or [""])[0]})
            ok = bool(check.get("ok"))
            hint = None if ok else await _gateway_hint(panel, node, target, upstream)
            hops.append(_step(name, ok, f"HTTP {check['status']} · {check.get('ms')} ms" if check.get("status") else check.get("error"), hint))
        except (RemoteError, httpx.HTTPError) as exc:
            hops.append(_step(name, False, getattr(exc, "detail", None) or str(exc)))
    return hops


async def _gateway_hint(panel: Any, node: dict | None, target: dict, upstream: Any) -> str:
    """Dlaczego bramka nie dochodzi do celu — najczęstszy przypadek: adres węzła za proxy Cloudflare."""
    if node and target.get("type") == "node" and node.get("transport") != "tunnel" and not _private(upstream.host):
        ips = await resolve(upstream.host)
        if ips and all(is_cloudflare(ip) for ip in ips):
            port_note = "" if upstream.port in CF_PORTS else " " + t("doctor.cf_port", port=upstream.port)
            return t("doctor.node_behind_cf", host=upstream.host, node=node["name"]) + port_note
        if not ips:
            return t("doctor.node_no_dns", host=upstream.host, node=node["name"])
        return t("doctor.node_port_closed", host=upstream.host, port=upstream.port, node=node["name"])
    if node and target.get("type") == "node":
        return t("doctor.app_down", port=upstream.port)
    return t("route.hint_gateway")


async def outside_step(site: dict) -> dict | None:
    """Jak stronę widzi przeglądarka: HTTPS na pierwszą domenę, z weryfikacją certyfikatu."""
    domain = next((d for d in site.get("domains") or [] if not d.startswith("*.")), None)
    if not domain or not site.get("enabled"):
        return None
    scheme = "https" if site.get("cert_id") or site.get("ingress") == "cloudflare" else "http"
    name = t("doctor.outside", url=f"{scheme}://{domain}/")
    try:
        async with httpx.AsyncClient(timeout=8, follow_redirects=False, transport=_TRANSPORT) as client:
            response = await client.get(f"{scheme}://{domain}/")
    except httpx.ConnectError as exc:
        text = str(exc)
        if isinstance(exc.__cause__, ssl.SSLError) or "SSL" in text or "TLS" in text or "certificate" in text.lower():
            hint = t("doctor.outside_ssl_name") if "UNRECOGNIZED_NAME" in text.upper() else t("doctor.outside_ssl")
            return _step(name, False, text[:300], hint)
        return _step(name, False, text[:300] or t("doctor.outside_unreachable"), t("doctor.outside_unreachable"))
    except httpx.HTTPError as exc:
        return _step(name, False, str(exc)[:300] or type(exc).__name__, t("doctor.outside_unreachable"))
    code = response.status_code
    if code >= 500:
        return _step(name, False, f"HTTP {code}", t("doctor.outside_5xx"))
    return _step(name, True, f"HTTP {code}" + (f" → {response.headers.get('location')}" if 300 <= code < 400 else ""))


async def diagnose(panel: Any, site: dict) -> list[dict]:
    steps: list[dict] = []
    if not site.get("enabled"):
        steps.append(_step(t("doctor.enabled"), False, None, t("doctor.enabled_hint")))
    steps += await dns_steps(panel, site)
    steps.append(cert_step(panel, site))
    if site.get("kind") == "proxy":
        steps += await route_steps(panel, site)
    outside = await outside_step(site)
    if outside:
        steps.append(outside)
    return steps


def summary(steps: list[dict]) -> str:
    bad = [s for s in steps if s["ok"] is False]
    return t("doctor.all_ok") if not bad else t("doctor.first_problem", step=bad[0]["name"])
