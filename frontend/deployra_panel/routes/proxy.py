"""Proxy (zamiennik Nginx Proxy Managera): hosty, przekierowania, 404, streamy, listy dostępu."""

from __future__ import annotations

import ipaddress
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import ValidationError

from deployra_common import openpaths
from deployra_common.client import RemoteError
from deployra_common.schemas import AccessClient, Redirect, Stream, Upstream, check_domain

from ..context import Panel, get_panel
from ..db import now
from ..i18n import t
from ..deps import current_user, require
from ..permissions import Permission, has
from ..services import certs as certs_svc, sftp_access
from ..security import client_ip
from ..services import dns, node_ingress, proxy_state, site_guard
from ..web import redirect, render, toast

router = APIRouter(dependencies=[Depends(current_user)])
KIND_SLUG = {"hosts": "proxy", "redirects": "redirect", "dead": "dead"}
SLUG_OF = {v: k for k, v in KIND_SLUG.items()}
KIND_TITLE = {"proxy": "dashboard.proxy_hosts", "redirect": "proxy.tab_redirects", "dead": "proxy.tab_dead"}
FLAGS = ("ssl_forced", "http2", "http3", "hsts", "hsts_subdomains", "block_exploits", "websockets", "caching", "trust_forwarded_proto", "enabled", "dns")


def _lines(text: str) -> list[str]:
    return [line.strip() for line in str(text or "").replace("\r\n", "\n").replace(",", "\n").splitlines() if line.strip()]


def _errors(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        return "\n".join(f"{'.'.join(str(p) for p in e['loc'])}: {e['msg'].removeprefix('Value error, ')}" for e in exc.errors())
    return str(exc)


async def save_and_push(panel: Panel, table: str, row_id: int | None, values: dict[str, Any]) -> tuple[int, dict]:
    """Zapisuje wiersz i wysyła stan do bramki; jeśli nginx odrzuci — przywraca poprzedni stan."""
    old = panel.db.get(table, row_id) if row_id else None
    if old:
        panel.db.update(table, row_id, **values)
    else:
        row_id = panel.db.insert(table, created_at=now(), **values)
    result = await proxy_state.push(panel)
    if result.get("status") == "rejected":
        if old:
            panel.db.update(table, row_id, **{k: old[k] for k in values})
        else:
            panel.db.delete(table, row_id)
        await proxy_state.push(panel)
        raise LookupError(t("msg.nginx_rejected", error=result.get("message")))
    return row_id, result


# --- listy ------------------------------------------------------------------------------------


@router.get("/proxy")
def proxy_index(request: Request):
    return redirect(request, "/proxy/hosts")


@router.get("/proxy/streams")
def streams(request: Request, panel: Panel = Depends(get_panel)):
    rows = panel.db.all("streams")
    nodes = {n["id"]: n for n in panel.db.all("nodes")}
    return render(request, "proxy/streams.html", title=t("msg.title_streams"), tab="streams", streams=rows, nodes=nodes, sftp_port=sftp_access.entry_port(panel),
                  node_list=list(nodes.values()))  # fmt: skip


@router.get("/proxy/access")
def access_lists(request: Request, panel: Panel = Depends(get_panel)):
    rows = panel.db.all("access_lists")
    used = {}
    for site in panel.db.all("sites"):
        if site.get("access_list_id"):
            used[site["access_list_id"]] = used.get(site["access_list_id"], 0) + 1
    from ..services import access_accounts

    counts = {r["acl_id"]: r["n"] for r in panel.db.fetchall("SELECT acl_id, COUNT(*) AS n FROM access_accounts GROUP BY acl_id")}
    modes = {r["id"]: access_accounts.mode_of(r) for r in rows}
    return render(request, "proxy/access.html", title=t("proxy.tab_access"), tab="access", lists=rows, used=used, counts=counts, modes=modes)


@router.get("/proxy/health")
async def health(request: Request, ids: str = "", panel: Panel = Depends(get_panel)):
    """Czy cele hostów proxy odpowiadają — bramka sprawdza je wszystkie naraz."""
    from ..services import proxy_health

    wanted = [int(i) for i in ids.split(",") if i.isdigit()][:500]
    rows = panel.db.fetchall(f"SELECT * FROM sites WHERE kind = 'proxy' AND enabled = 1 AND id IN ({','.join('?' for _ in wanted)})",
                             wanted) if wanted else []  # fmt: skip
    return render(request, "partials/health_oob.html", results=await proxy_health.check(panel, rows))


@router.get("/proxy/down")
def down_page(request: Request, user: dict = Depends(require(Permission.ALLOW_PROXY))):
    """Strony, których cel nie odpowiada, według przyczyny. Sprawdzenie trwa kilka sekund, więc lista dochodzi osobno."""
    return render(request, "proxy/down.html", title=t("proxy.tab_down"), tab="down")


@router.get("/proxy/down/list")
async def down_list(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_PROXY))):
    from ..services import dead_sites

    return render(request, "proxy/_down.html", **await dead_sites.listing(panel))


@router.post("/proxy/down/{action}")
async def down_action(request: Request, action: str, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_PROXY))):
    from ..services import dead_sites

    if action not in ("disable", "archive", "delete"):
        raise HTTPException(404, t("msg.no_section"))
    ids = [int(i) for i in (await request.form()).getlist("ids") if str(i).isdigit()]
    count = await dead_sites.apply(panel, ids, action)
    if not count:
        return toast(t("down.nothing_done"), "info")
    message, level = proxy_state.push_message(await proxy_state.push(panel))
    done = t({"disable": "down.disabled_n", "archive": "proxy.archived_n", "delete": "proxy.deleted_n"}[action], count=count)
    return redirect(request, "/proxy/down", f"{done} {message}", level)


@router.get("/proxy/{kind_slug}")
async def sites(request: Request, kind_slug: str, archived: bool = False, panel: Panel = Depends(get_panel)):
    kind = KIND_SLUG.get(kind_slug)
    if not kind:
        raise HTTPException(404, t("msg.no_section"))
    rows = panel.db.fetchall("SELECT * FROM sites WHERE kind = ? AND archived = ? ORDER BY id", [kind, int(archived)])
    archived_count = panel.db.scalar("SELECT COUNT(*) FROM sites WHERE kind = ? AND archived = 1", [kind])
    nodes = {n["id"]: n for n in panel.db.all("nodes")}
    certs = {c["id"]: c for c in panel.db.all("certificates")}
    apps = {a["id"]: a for a in panel.db.all("apps")}
    hops = await proxy_state.passthrough(panel, rows, nodes) if kind == "proxy" else {}
    from ..services import proxy_health

    health = proxy_health.known(panel, [r for r in rows if r["enabled"]]) if kind == "proxy" else {}
    enabled = [r["id"] for r in rows if r["enabled"]]
    chunks = [enabled[i:i + proxy_health.CHUNK] for i in range(0, len(enabled), proxy_health.CHUNK)]
    return render(request, "proxy/sites.html", title=t(KIND_TITLE[kind]), tab=kind_slug, kind=kind, sites=rows, nodes=nodes,
                  certs=certs, apps=apps, hops=hops, archived=archived, archived_count=archived_count, health=health,
                  health_chunks=chunks, guard_summary=site_guard.summary)  # fmt: skip


# --- formularz hosta ---------------------------------------------------------------------------


def _form_context(panel: Panel, site: dict | None, kind: str) -> dict:
    return {
        "site": site or {"kind": kind, "domains": [], "target": {"type": "node", "scheme": "http"}, "redirect": {}, "locations": [],
                         "http2": 1, "block_exploits": 1, "websockets": 1, "enabled": 1, "max_body_mb": 100,
                         "dns": int(bool(panel.db.setting("cloudflare_token")))},
        "kind": kind,
        "nodes": panel.db.fetchall("SELECT * FROM nodes WHERE status = 'paired' ORDER BY name"),
        "certs": panel.db.all("certificates"),
        "acls": panel.db.all("access_lists"),
        "gateways": panel.gateways(),
        "has_cf": bool(panel.db.setting("cloudflare_token")),
        "acme_staging": bool(panel.db.setting("acme_staging", False)),
        "countries": site_guard.COUNTRIES,
        "login_gaps": proxy_state.login_gaps(panel, site) if site and site.get("id") else [],
    }  # fmt: skip


def _old_gateway(names: list[str], since: tuple[int, int, int] = site_guard.SINCE) -> str:
    return t("guard.old_gateway", name=", ".join(names), version=".".join(map(str, since)))


@router.get("/proxy/hosts/new")
def new_site(request: Request, kind: str = "proxy", panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_PROXY))):
    if kind not in KIND_TITLE:
        kind = "proxy"
    target_node = int(request.query_params["node_id"]) if request.query_params.get("node_id", "").isdigit() else None
    target_port = int(request.query_params["port"]) if request.query_params.get("port", "").isdigit() else None
    target_scheme = request.query_params.get("scheme", "http")
    domains_param = request.query_params.get("domains") or request.query_params.get("domain") or ""
    domains_list = [d.strip() for d in domains_param.split(",") if d.strip()] or ([domains_param.strip()] if domains_param.strip() else [])
    hint = request.query_params.get("hint", "").strip()
    active_tpl = request.query_params.get("template", "").strip()
    if not active_tpl and hint:
        lower_h = hint.lower()
        for tpl_key in ("nextcloud", "vaultwarden", "portainer", "jellyfin", "homeassistant", "proxmox", "wordpress", "nodejs", "minecraft"):
            if tpl_key in lower_h:
                active_tpl = tpl_key
                break

    site = {
        "kind": kind,
        "domains": domains_list,
        "target": {
            "type": "node",
            "scheme": target_scheme,
            "node_id": target_node,
            "port": target_port or "",
        },
        "redirect": {},
        "locations": [],
        "http2": 1,
        "block_exploits": 1,
        "websockets": 1,
        "enabled": 1,
        "max_body_mb": 100,
        "dns": int(bool(panel.db.setting("cloudflare_token"))),
        "hint": hint,
    }
    ctx = _form_context(panel, site, kind)
    ctx["active_tpl"] = active_tpl
    return render(request, "proxy/site_form.html", title=t("msg.title_new", kind=t(KIND_TITLE[kind]).lower()), **ctx)


@router.get("/proxy/api/node-containers")
async def node_containers(request: Request, node_id: int, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_PROXY))):
    """Zwraca listę kontenerów i ich portów na danym węźle (do szybkiego podpięcia proxy)."""
    node = panel.db.get("nodes", node_id)
    if not node:
        return render(request, "proxy/_node_containers.html", containers=[], error=t("msg.no_node"), node=None)
    try:
        client = panel.node_client(node)
    except Exception:
        client = None
    if not client:
        return render(request, "proxy/_node_containers.html", containers=[], error=t("msg.no_client"), node=node)
    try:
        raw = await client.get("/api/containers")
    except Exception as exc:  # noqa: BLE001
        return render(request, "proxy/_node_containers.html", containers=[], error=str(exc), node=node)

    containers_with_ports = []
    for c in raw or []:
        ports = c.get("ports") or []
        exposed = []
        for p in ports:
            port_num = p.get("host") or p.get("container")
            if port_num:
                exposed.append({
                    "port": port_num,
                    "container_port": p.get("container"),
                    "proto": p.get("proto", "tcp"),
                    "is_host": bool(p.get("host")),
                })
        suggested_tpl = ""
        name_lower = (c.get("name") or "").lower()
        img_lower = (c.get("image") or "").lower()
        for tpl_name in ("nextcloud", "vaultwarden", "portainer", "jellyfin", "homeassistant", "proxmox", "wordpress", "minecraft", "nodejs"):
            if tpl_name in name_lower or tpl_name in img_lower:
                suggested_tpl = tpl_name
                break

        containers_with_ports.append({
            "id": c.get("id"),
            "short_id": c.get("short_id") or (c.get("id") or "")[:12],
            "name": c.get("name") or c.get("short_id"),
            "image": c.get("image", ""),
            "state": c.get("state") or "running",
            "ports": exposed,
            "app": c.get("app"),
            "suggested_tpl": suggested_tpl,
        })
    return render(request, "proxy/_node_containers.html", containers=containers_with_ports, node=node)


@router.get("/proxy/hosts/{site_id}")
def edit_site(request: Request, site_id: int, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_PROXY))):
    site = panel.db.get("sites", site_id)
    if not site:
        raise HTTPException(404, t("msg.no_host"))
    return render(request, "proxy/site_form.html", title=", ".join(site["domains"][:2]), **_form_context(panel, site, site["kind"]))


@router.get("/proxy/hosts/{site_id}/gateway-conf")
async def gateway_conf(request: Request, site_id: int, panel: Panel = Depends(get_panel),
                       user: dict = Depends(require(Permission.ALLOW_PROXY_ADVANCED))):  # fmt: skip
    """Konfiguracja hosta wprost z dysku każdej bramki — widać, czy host w ogóle do niej trafił i czy nginx ją przyjął."""
    if not panel.db.get("sites", site_id):
        raise HTTPException(404, t("msg.no_host"))
    rows = []
    for gw in panel.gateways():
        client = panel.client_for_gateway(gw)
        if not client:
            continue
        row = {"name": proxy_state.gateway_label(gw), "role": gw.get("role")}
        try:
            data = await client.get(f"/api/proxy/sites/{site_id}")
            row.update(conf=data.get("conf"), last=data.get("last_apply") or {})
        except Exception as exc:  # noqa: BLE001 — stara wersja bramki albo brak połączenia
            row["error"] = str(exc) or type(exc).__name__
        rows.append(row)
    return render(request, "proxy/_gateway_conf.html", rows=rows)


@router.post("/proxy/hosts/{site_id}/route-test")
async def route_test(request: Request, site_id: int, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_PROXY))):
    """Diagnostyka hosta krok po kroku (services.site_doctor): DNS, certyfikat, odcinki trasy do celu i HTTPS z zewnątrz —
    każdy z podpowiedzią, co poprawić."""
    from ..services import site_doctor

    site = panel.db.get("sites", site_id)
    if not site:
        raise HTTPException(404, t("msg.no_host"))
    steps = await site_doctor.diagnose(panel, site)
    return render(request, "proxy/_route_test.html", hops=steps, summary=site_doctor.summary(steps))


@router.post("/proxy/hosts/{site_id}/fix-cert")
async def fix_cert(request: Request, site_id: int, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_PROXY))):
    """„Napraw HTTPS” z diagnostyki: podpina pasujący certyfikat albo zakłada nowy i od razu go wydaje."""
    site = panel.db.get("sites", site_id)
    if not site:
        raise HTTPException(404, t("msg.no_host"))
    domains = [d for d in site.get("domains") or [] if d]
    cert = panel.db.get("certificates", site["cert_id"]) if site.get("cert_id") else None
    if cert and cert.get("challenge") == "custom":
        return toast(t("certs.msg.custom_no_reissue"), "err", status=400)
    if not cert or cert.get("staging") or cert.get("self_signed"):
        covering = certs_svc.find_covering(panel, domains)
        cert_id = covering["id"] if covering and not covering.get("staging") and not covering.get("self_signed") else certs_svc.create(panel, domains)
        panel.db.update("sites", site_id, cert_id=cert_id)
    else:
        cert_id = cert["id"]
    job = panel.jobs.start("cert", t("jobs.title_cert", name=", ".join(domains)), lambda job: certs_svc.issue(panel, job, cert_id))
    return redirect(request, f"/jobs/{job.id}")


def _target_from(form: Any, prefix: str = "") -> dict:
    kind = str(form.get(f"{prefix}target_type") or "node")
    scheme = str(form.get(f"{prefix}scheme") or "http")
    port = int(form.get(f"{prefix}port") or 0)
    path = str(form.get(f"{prefix}path") or "").strip()
    if kind == "node":
        node_id = int(form.get(f"{prefix}node_id") or 0)
        if not node_id:
            raise ValueError(t("msg.pick_node"))
        Upstream(scheme=scheme, host="127.0.0.1", port=port, path=path)  # walidacja portu/ścieżki
        return {"type": "node", "node_id": node_id, "port": port, "scheme": scheme, "path": path}
    host = str(form.get(f"{prefix}host") or "").strip()
    up = Upstream(scheme=scheme, host=host, port=port, path=path)
    via = int(form.get(f"{prefix}via_node") or 0) or None
    if kind == "lan":
        if not via:
            raise ValueError(t("msg.pick_node"))
        try:
            address = ipaddress.IPv4Address(up.host)
        except ValueError:
            address = None
        if not address or not address.is_private or address.is_loopback or address.is_unspecified:
            raise ValueError(t("site.lan_bad_host"))
        if scheme != "http":
            raise ValueError(t("site.lan_http_only"))
        return {"type": "address", "host": up.host, "port": port, "scheme": scheme, "path": path, "via_node": via, "relay": True}
    return {"type": "address", "host": up.host, "port": port, "scheme": scheme, "path": path, "via_node": via}


def _locations_from(text: str) -> list[dict]:
    """Linie: `/ścieżka http://host:port/ścieżka`."""
    out = []
    for line in str(text or "").replace("\r\n", "\n").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        path, _, url = line.partition(" ")
        url = url.strip()
        parsed = httpx.URL(url)
        if parsed.scheme not in ("http", "https") or not parsed.host:
            raise ValueError(t("msg.bad_location", line=line))
        up = Upstream(scheme=parsed.scheme, host=parsed.host, port=parsed.port or (443 if parsed.scheme == "https" else 80),
                      path=parsed.path if parsed.path != "/" else "")  # fmt: skip
        out.append({"path": path, "target": {"type": "address", **up.model_dump()}, "advanced": ""})
    return out


async def _route_through_node(panel: Panel, target: dict | None) -> str | None:
    """Host „adres za węzłem”: brakującą podsieć adresu dopisujemy węzłowi (hub, NAT na węźle, trasy bramki brzegowej)."""
    from ..services import sync

    if not target or target.get("type") != "address" or not target.get("via_node") or target.get("relay"):
        return None
    node = panel.node(int(target["via_node"]))
    if not node or node.get("transport") != "tunnel":
        return None
    subnet = sync.subnet_for(panel, node, target.get("host") or "")
    if not subnet:
        return None
    try:
        result = await sync.set_node_lan(panel, node, [*(node.get("lan_subnets") or []), subnet])
    except (LookupError, ValueError, RemoteError, httpx.HTTPError) as exc:
        return t("site.lan_failed", subnet=subnet, node=node["name"], error=getattr(exc, "detail", None) or exc)
    return t("site.lan_added", subnet=subnet, node=node["name"]) + ("" if result["node"] else " " + t("msg.subnets_saved_node_old"))


@router.post("/proxy/hosts/save")
async def save_site(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_PROXY))):
    form = await request.form()
    site_id = int(form.get("id") or 0) or None
    kind = str(form.get("kind") or "proxy")
    old = panel.db.get("sites", site_id) if site_id else None
    try:
        domains = [check_domain(d) for d in _lines(form.get("domains"))]
        if not domains:
            raise ValueError(t("msg.need_domain"))
        for other in panel.db.all("sites"):
            if other["id"] != site_id and set(other["domains"]) & set(domains):
                raise ValueError(t("msg.domain_taken", domain=", ".join(set(other["domains"]) & set(domains)), id=other["id"]))
        values: dict[str, Any] = {"kind": kind, "domains": domains}
        if kind == "proxy":
            values["target"] = _target_from(form)
            values["locations"] = _locations_from(str(form.get("locations") or ""))
            if "guard_mode" in form:
                values["guard"] = site_guard.from_form(panel, form, domains)
        elif kind == "redirect":
            values["redirect"] = Redirect(
                scheme=str(form.get("redirect_scheme") or "auto"), domain=str(form.get("redirect_domain") or ""),
                code=int(form.get("redirect_code") or 302), preserve_path=bool(form.get("preserve_path")),
            ).model_dump()  # fmt: skip
        for flag in FLAGS:
            values[flag] = int(bool(form.get(flag)))
        values["max_body_mb"] = max(0, min(int(form.get("max_body_mb") or 100), 100_000))
        values["access_list_id"] = int(form.get("access_list_id") or 0) or None
        values["ingress"] = str(form.get("ingress") or "public") if str(form.get("ingress") or "public") in ("public", "cloudflare") else "public"
        values["gateway_id"] = int(form.get("gateway_id") or 0) or None
        if has(user, Permission.ALLOW_PROXY_ADVANCED):
            values["advanced"] = str(form.get("advanced") or "").replace("\r\n", "\n")
        elif old is None:
            values["advanced"] = ""
    except (ValidationError, ValueError) as exc:
        return toast(_errors(exc), "err", status=400)

    if kind == "proxy" and node_ingress.is_lan(values["target"]):
        node = panel.db.get("nodes", values["target"]["via_node"])
        try:
            if not node:
                raise ValueError(t("msg.no_node"))
            await node_ingress.ensure_relay(panel, node)
        except ValueError as exc:
            return toast(str(exc), "err", status=400)

    cert_choice = str(form.get("cert") or "")
    new_cert = None
    if values["ingress"] == "cloudflare":
        values["cert_id"] = None
    elif cert_choice == "new":
        existing = certs_svc.find_covering(panel, domains)
        if existing and not existing.get("staging"):
            values["cert_id"] = existing["id"]
        else:
            new_cert = certs_svc.create(panel, domains)
            values["cert_id"] = new_cert
    elif cert_choice.isdigit():
        chosen = panel.db.get("certificates", int(cert_choice))
        if not chosen:
            return toast(t("msg.no_cert"), "err", status=400)
        if chosen.get("domains") and not certs_svc.covers_all(chosen["domains"], domains):
            return toast(t("certs.domain_mismatch", cert=", ".join(chosen["domains"]), domain=", ".join(domains)), "err", status=400)
        values["cert_id"] = chosen["id"]
    else:
        values["cert_id"] = None

    lan_note = await _route_through_node(panel, values.get("target") if kind == "proxy" else None)
    site_id, result = await save_and_push(panel, "sites", site_id, values)
    message, level = proxy_state.push_message(result)
    if lan_note:
        message = f"{message}\n{lan_note}"
    if values.get("guard") and (outdated := await proxy_state.gateways_older_than(panel, site_guard.SINCE)):
        message, level = f"{message}\n{_old_gateway(outdated)}", "warn"
    site = panel.db.get("sites", site_id)
    if site["dns"]:
        try:
            await dns.ensure_records(panel, site)
        except (dns.DnsError, httpx.HTTPError) as exc:
            message, level = f"{message}\nDNS: {exc}", "warn"
    if new_cert:
        job = panel.jobs.start("cert", t("jobs.title_cert", name=", ".join(domains)), lambda job: certs_svc.issue(panel, job, new_cert))
        return redirect(request, f"/jobs/{job.id}", t("msg.host_saved_cert"))
    return redirect(request, f"/proxy/{SLUG_OF[kind]}", message, level)


@router.post("/proxy/hosts/{site_id}/toggle")
async def toggle_site(request: Request, site_id: int, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_PROXY))):
    site = panel.db.get("sites", site_id)
    if not site:
        raise HTTPException(404, t("msg.no_host"))
    _, result = await save_and_push(panel, "sites", site_id, {"enabled": 0 if site["enabled"] else 1})
    message, level = proxy_state.push_message(result)
    return redirect(request, request.headers.get("hx-current-url") or "/proxy/hosts", message, level)


@router.post("/proxy/hosts/{site_id}/maintenance")
async def maintenance(request: Request, site_id: int, off: bool = False, panel: Panel = Depends(get_panel),
                      user: dict = Depends(require(Permission.ALLOW_PROXY))):  # fmt: skip
    """Przerwa techniczna: odwiedzający widzą „zaraz wracamy”, a włączający może nadal wchodzić ze swojego adresu."""
    site = panel.db.get("sites", site_id)
    if not site:
        raise HTTPException(404, t("msg.no_host"))
    value = None
    if not off:
        if outdated := await proxy_state.gateways_older_than(panel, site_guard.SINCE):
            return toast(_old_gateway(outdated), "err", status=400)
        form = await request.form()
        ip = client_ip(request, panel.trusted_proxies()) if form.get("skip_me") else None
        try:
            value = site_guard.maintenance(panel, site, str(form.get("text") or ""), ip)
        except (ValidationError, ValueError) as exc:
            return toast(_errors(exc), "err", status=400)
    _, result = await save_and_push(panel, "sites", site_id, {"maintenance": value})
    message, level = proxy_state.push_message(result)
    done = t("guard.pause_off" if off else "guard.pause_on")
    return redirect(request, request.headers.get("hx-current-url") or f"/proxy/hosts/{site_id}", done if level == "ok" else message, level)


@router.post("/proxy/hosts/{site_id}/archive")
async def archive_site(request: Request, site_id: int, restore: bool = False, panel: Panel = Depends(get_panel),
                       user: dict = Depends(require(Permission.ALLOW_PROXY))):  # fmt: skip
    """Archiwum: host wyłączony i schowany z listy; przywrócenie włącza go z powrotem."""
    site = panel.db.get("sites", site_id)
    if not site:
        raise HTTPException(404, t("msg.no_host"))
    _, result = await save_and_push(panel, "sites", site_id, {"archived": 0, "enabled": 1} if restore else {"archived": 1, "enabled": 0})
    message, level = proxy_state.push_message(result)
    done = t("proxy.restored" if restore else "proxy.archived_one", name=site["domains"][0] if site["domains"] else site_id)
    return redirect(request, request.headers.get("hx-current-url") or "/proxy/hosts", f"{done} {message}", level)


@router.post("/proxy/hosts/{site_id}/delete")
async def delete_site(request: Request, site_id: int, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_PROXY))):
    site = panel.db.get("sites", site_id)
    if not site:
        raise HTTPException(404, t("msg.no_host"))
    if site.get("app_id"):
        raise LookupError(t("msg.app_host"))
    await dns.remove_records(panel, site_id)
    panel.db.delete("sites", site_id)
    result = await proxy_state.push(panel)
    message, level = proxy_state.push_message(result)
    return redirect(request, f"/proxy/{SLUG_OF[site['kind']]}", t("msg.host_deleted") + " " + message, level)


# --- streamy -----------------------------------------------------------------------------------


@router.post("/proxy/streams/save")
async def save_stream(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_PROXY))):
    form = await request.form()
    stream_id = int(form.get("id") or 0) or None
    try:
        typed_host = str(form.get("upstream_host") or "").strip()
        node_id = None if typed_host else (int(form.get("node_id") or 0) or None)
        if not typed_host and not node_id:
            raise ValueError(t("msg.pick_node_or_address"))
        host = typed_host or "127.0.0.1"
        values = {
            "listen_port": int(form.get("listen_port") or 0), "node_id": node_id, "upstream_host": host,
            "upstream_port": int(form.get("upstream_port") or 0), "tcp": int(bool(form.get("tcp"))), "udp": int(bool(form.get("udp"))),
            "enabled": 1,
        }  # fmt: skip
        Stream(id=0, listen_port=values["listen_port"], upstream_host=host, upstream_port=values["upstream_port"])
        if values["listen_port"] in (80, 443, 51820, 51821, 2751):
            raise ValueError(t("msg.port_reserved"))
        if not values["tcp"] and not values["udp"]:
            raise ValueError(t("msg.pick_protocol"))
        if values["listen_port"] == sftp_access.entry_port(panel):
            raise ValueError(t("msg.port_used"))
        for other in panel.db.all("streams"):
            if other["id"] != stream_id and other["listen_port"] == values["listen_port"]:
                raise ValueError(t("msg.port_used"))
    except (ValidationError, ValueError) as exc:
        return toast(_errors(exc), "err", status=400)
    _, result = await save_and_push(panel, "streams", stream_id, values)
    message, level = proxy_state.push_message(result)
    return redirect(request, "/proxy/streams", message, level)


@router.post("/proxy/sftp-entry/off")
async def sftp_entry_off(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_PROXY))):
    message, level = proxy_state.push_message(await sftp_access.close_entry(panel))
    return redirect(request, "/proxy/streams", t("streams.sftp_off") + " " + message, level)


@router.post("/proxy/streams/{stream_id}/delete")
async def delete_stream(request: Request, stream_id: int, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_PROXY))):
    panel.db.delete("streams", stream_id)
    message, level = proxy_state.push_message(await proxy_state.push(panel))
    return redirect(request, "/proxy/streams", t("msg.stream_deleted") + " " + message, level)


# --- listy dostępu --------------------------------------------------------------------------------


def _acl_page(request: Request, panel: Panel, acl: dict, title: str):
    import time

    from ..services import access_accounts, access_keys, sso

    return render(request, "proxy/access_form.html", title=title, acl=acl, acl_mode=access_accounts.mode_of(acl) if acl.get("id") else "none",
                  panel_users=_panel_users(panel), accounts=access_accounts.accounts(panel, acl["id"]) if acl.get("id") else [],
                  sessions=access_accounts.sessions_of(panel, acl["id"]) if acl.get("id") else [], now_ts=time.time(),
                  keys=access_keys.listing(panel, acl["id"]) if acl.get("id") else [],
                  providers=[p for p in sso.providers(panel) if p["enabled"]])  # fmt: skip


@router.get("/proxy/access/new")
def new_acl(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_PROXY))):
    return _acl_page(request, panel, {"users": [], "clients": [], "login_users": [], "allow_panel": 1}, t("msg.title_new_acl"))


@router.get("/proxy/access/{acl_id}")
def edit_acl(request: Request, acl_id: int, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_PROXY))):
    from ..services import access_accounts

    acl = panel.db.get("access_lists", acl_id)
    if not acl:
        raise HTTPException(404, t("msg.no_list"))
    if acl.get("users"):  # stare hasła Basic → konta listy (zwykle robi to już start panelu)
        access_accounts.migrate_legacy(panel)
        acl = panel.db.get("access_lists", acl_id)
    return _acl_page(request, panel, acl, acl["name"])


def _panel_users(panel: Panel) -> list[dict[str, Any]]:
    return panel.db.fetchall("SELECT id, email FROM users ORDER BY email")


@router.post("/proxy/access/save")
async def save_acl(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_PROXY))):
    from ..services import access_accounts, access_keys, sso

    form = await request.form()
    acl_id = int(form.get("id") or 0) or None
    old = panel.db.get("access_lists", acl_id) if acl_id else None
    try:
        clients = []
        for line in _lines_keep_commas(str(form.get("clients") or "")):
            directive, _, address = line.partition(" ")
            if directive not in ("allow", "deny"):
                directive, address = "allow", line
            clients.append(AccessClient(address=address.strip(), directive=directive).model_dump())
        mode = str(form.get("login_mode") or ("deployra" if form.get("deployra_login") else "none"))
        if mode not in access_accounts.MODES:
            mode = "none"
        known = {u["id"] for u in panel.db.all("users")}
        allow_panel = bool(form.get("allow_panel")) if "login_mode" in form else True
        login_users = sorted({int(v) for v in form.getlist("login_users") if str(v).isdigit() and int(v) in known}) if mode == "deployra" and allow_panel else []
        try:
            hours = max(1, min(int(form.get("session_hours") or access_accounts.DEFAULT_SESSION_HOURS), 720))
        except ValueError:
            hours = access_accounts.DEFAULT_SESSION_HOURS
        values = {
            "name": str(form.get("name") or "lista").strip()[:80], "satisfy_any": int(bool(form.get("satisfy_any"))),
            "pass_auth": int(bool(form.get("pass_auth"))) if mode == "basic" else 0, "users": [], "clients": clients,
            "login_mode": mode, "deployra_login": int(mode == "deployra"), "login_users": login_users, "allow_panel": int(allow_panel),
            "require_totp": int(bool(form.get("require_totp"))) if mode == "deployra" else 0, "session_hours": hours,
        }  # fmt: skip
        if "open_paths" in form:
            values["open_paths"] = openpaths.parse(str(form.get("open_paths") or ""))
        phrase = str(form.get("passphrase") or "") if mode == "deployra" else ""
        if mode != "deployra" or form.get("passphrase_off"):
            values["passphrase"] = None
        elif phrase:
            values["passphrase"] = await run_in_threadpool(access_accounts.hash_passphrase, phrase)
        if "sso_allow" in form or mode != "deployra":
            chosen = {int(v) for v in form.getlist("sso_providers") if str(v).isdigit()} & {p["id"] for p in sso.providers(panel)} if mode == "deployra" else set()
            allow = sso.parse_allow(str(form.get("sso_allow") or "")) if chosen else []
            if chosen and not allow:
                raise ValueError(t("sso.need_allow"))
            if chosen and values["require_totp"]:
                raise ValueError(t("sso.no_totp"))  # nie wiemy, czy dostawca pytał o drugi składnik
            values["sso"] = {"providers": sorted(chosen), "allow": allow} if chosen else None
        if values["require_totp"] and values.get("passphrase", (old or {}).get("passphrase")):
            raise ValueError(t("access.passphrase_totp"))  # wspólne hasło omijałoby wymagany drugi składnik
    except (ValidationError, ValueError) as exc:
        return toast(_errors(exc), "err", status=400)
    if old and old.get("users"):
        access_accounts.migrate_legacy(panel)
    acl_id, result = await save_and_push(panel, "access_lists", acl_id, values)
    if old and access_accounts.mode_of(old) != mode:  # zmiana trybu: dotychczasowe sesje logowania Deployra przestają działać
        access_accounts.revoke_acl(panel, acl_id)
    elif old and "passphrase" in values:
        access_accounts.revoke_shared(panel, acl_id)
    message, level = proxy_state.push_message(result)
    if values.get("open_paths") and (outdated := await proxy_state.gateways_older_than(panel, access_keys.SINCE)):
        message, level = f"{message}\n{_old_gateway(outdated, access_keys.SINCE)}", "warn"
    if old is None:  # nowa lista — od razu do edycji, żeby dodać konta
        return redirect(request, f"/proxy/access/{acl_id}", message, level)
    return redirect(request, "/proxy/access", message, level)


@router.post("/proxy/access/{acl_id}/delete")
async def delete_acl(request: Request, acl_id: int, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_PROXY))):
    from ..services import access_accounts, access_keys

    if panel.db.fetchone("SELECT id FROM sites WHERE access_list_id = ?", [acl_id]):
        raise LookupError(t("msg.list_in_use"))
    access_accounts.revoke_acl(panel, acl_id)
    access_keys.delete_all(panel, acl_id)
    panel.db.execute("DELETE FROM access_accounts WHERE acl_id = ?", [acl_id])
    panel.db.delete("access_lists", acl_id)
    await proxy_state.push(panel)
    return redirect(request, "/proxy/access", t("msg.list_deleted"))


# --- konta listy dostępu ----------------------------------------------------------------------------


def _account(panel: Panel, acl_id: int, account_id: int | None = None) -> tuple[dict, dict | None]:
    acl = panel.db.get("access_lists", acl_id)
    if not acl:
        raise HTTPException(404, t("msg.no_list"))
    if account_id is None:
        return acl, None
    account = panel.db.get("access_accounts", account_id)
    if not account or account["acl_id"] != acl_id:
        raise HTTPException(404, t("access.no_account"))
    return acl, account


async def _accounts_changed(request: Request, panel: Panel, acl: dict, message: str):
    """Po zmianie kont: w trybie okienka nginx bramka dostaje nowy plik htpasswd."""
    from ..services import access_accounts

    level = "ok"
    if access_accounts.mode_of(acl) == "basic":
        pushed, level = proxy_state.push_message(await proxy_state.push(panel))
        message = f"{message} {pushed}" if level != "ok" else message
    return redirect(request, f"/proxy/access/{acl['id']}", message, level)


@router.post("/proxy/access/{acl_id}/accounts")
async def add_account(request: Request, acl_id: int, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_PROXY))):
    from ..services import access_accounts

    acl, _ = _account(panel, acl_id)
    form = await request.form()
    try:
        username = str(form.get("username") or "")
        await run_in_threadpool(access_accounts.create, panel, acl_id, username, str(form.get("password") or ""), str(form.get("name") or ""))
    except ValueError as exc:
        return toast(str(exc), "err", status=400)
    return await _accounts_changed(request, panel, acl, t("access.account_added", name=username.strip()))


@router.post("/proxy/access/{acl_id}/accounts/{account_id}/password")
async def account_password(request: Request, acl_id: int, account_id: int, panel: Panel = Depends(get_panel),
                           user: dict = Depends(require(Permission.ALLOW_PROXY))):  # fmt: skip
    from ..services import access_accounts

    acl, account = _account(panel, acl_id, account_id)
    form = await request.form()
    try:
        await run_in_threadpool(access_accounts.set_password, panel, account_id, str(form.get("password") or ""))
    except ValueError as exc:
        return toast(str(exc), "err", status=400)
    return await _accounts_changed(request, panel, acl, t("access.password_changed", name=account["username"]))


@router.post("/proxy/access/{acl_id}/accounts/{account_id}/toggle")
async def account_toggle(request: Request, acl_id: int, account_id: int, panel: Panel = Depends(get_panel),
                         user: dict = Depends(require(Permission.ALLOW_PROXY))):  # fmt: skip
    from ..services import access_accounts

    acl, account = _account(panel, acl_id, account_id)
    access_accounts.set_enabled(panel, account_id, not account["enabled"])
    return await _accounts_changed(request, panel, acl, t("access.account_saved", name=account["username"]))


@router.post("/proxy/access/{acl_id}/accounts/{account_id}/delete")
async def account_delete(request: Request, acl_id: int, account_id: int, panel: Panel = Depends(get_panel),
                         user: dict = Depends(require(Permission.ALLOW_PROXY))):  # fmt: skip
    from ..services import access_accounts

    acl, account = _account(panel, acl_id, account_id)
    access_accounts.delete(panel, account_id)
    return await _accounts_changed(request, panel, acl, t("access.account_deleted", name=account["username"]))


@router.post("/proxy/access/{acl_id}/accounts/{account_id}/totp")
def account_totp(request: Request, acl_id: int, account_id: int, panel: Panel = Depends(get_panel),
                 user: dict = Depends(require(Permission.ALLOW_PROXY))):  # fmt: skip
    """Nowy sekret 2FA — pokazany raz (do przekazania osobie, która będzie się logować)."""
    from deployra_common import totp

    from ..services import access_accounts

    acl, account = _account(panel, acl_id, account_id)
    secret = totp.new_secret()
    access_accounts.set_totp(panel, account_id, secret)
    label = f"{account['username']}@{acl['name']}"
    response = render(request, "proxy/_totp_reveal.html", username=account["username"], secret=secret, uri=totp.uri(secret, label))
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/proxy/access/{acl_id}/accounts/{account_id}/totp/off")
def account_totp_off(request: Request, acl_id: int, account_id: int, panel: Panel = Depends(get_panel),
                     user: dict = Depends(require(Permission.ALLOW_PROXY))):  # fmt: skip
    from ..services import access_accounts

    _, account = _account(panel, acl_id, account_id)
    access_accounts.set_totp(panel, account_id, None)
    return redirect(request, f"/proxy/access/{acl_id}", t("access.totp_removed", name=account["username"]))


@router.post("/proxy/access/{acl_id}/sessions/revoke")
def revoke_sessions(request: Request, acl_id: int, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_PROXY))):
    from ..services import access_accounts

    _account(panel, acl_id)
    access_accounts.revoke_acl(panel, acl_id)
    return redirect(request, f"/proxy/access/{acl_id}", t("access.sessions_revoked"))


# --- stałe klucze listy dostępu ------------------------------------------------------------------------


def _keys_card(request: Request, panel: Panel, acl: dict, new_key: str | None = None):
    from ..services import access_keys

    site = panel.db.fetchone("SELECT * FROM sites WHERE access_list_id = ? AND kind = 'proxy' ORDER BY enabled DESC, id", [acl["id"]])
    domain = (site["domains"][0] if site and site.get("domains") else "example.com").replace("*.", "www.")
    scheme = "http" if site and not site.get("cert_id") and site.get("ingress") != "cloudflare" else "https"
    keys = access_keys.listing(panel, acl["id"])
    path = keys[-1]["paths"][0].split("*")[0] if new_key and keys[-1]["paths"] else "/"  # przykład ma pokazać adres, który ten klucz otwiera
    response = render(request, "proxy/_access_keys.html", acl=acl, keys=keys, new_key=new_key, key_url=f"{scheme}://{domain}{path}")
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/proxy/access/{acl_id}/keys")
async def add_key(request: Request, acl_id: int, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_PROXY))):
    """Nowy stały klucz — pokazany raz."""
    from ..services import access_accounts, access_keys

    acl, _ = _account(panel, acl_id)
    if access_accounts.mode_of(acl) != "deployra":
        return toast(t("access.key_needs_login"), "err", status=400)
    if outdated := await proxy_state.gateways_older_than(panel, access_keys.SINCE):
        return toast(_old_gateway(outdated, access_keys.SINCE), "err", status=400)
    form = await request.form()
    try:
        raw = access_keys.create(panel, acl_id, str(form.get("name") or ""), str(form.get("paths") or ""))
    except ValueError as exc:
        return toast(str(exc), "err", status=400)
    return _keys_card(request, panel, acl, raw)


@router.post("/proxy/access/{acl_id}/keys/{key_id}/delete")
def delete_key(request: Request, acl_id: int, key_id: int, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_PROXY))):
    from ..services import access_keys

    acl, _ = _account(panel, acl_id)
    if access_keys.delete(panel, acl_id, key_id) is None:
        raise HTTPException(404, t("access.no_key"))
    return _keys_card(request, panel, acl)


def _lines_keep_commas(text: str) -> list[str]:
    return [line.strip() for line in text.replace("\r\n", "\n").splitlines() if line.strip() and not line.strip().startswith("#")]
