"""Węzły: dodawanie (tunel / bezpośrednio), przegląd, zasoby na żywo, RPS."""

from __future__ import annotations

import asyncio
import random
import time

import httpx
from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response

from deployra_common.client import RemoteError

from .. import clock
from ..context import LOCAL_UPSTREAM, Panel, get_panel
from ..deps import current_user, node_or_404, require
from ..i18n import t
from ..permissions import Permission, has
from ..services import charts, disk_care, node_join, node_limits, ram_balance, remote_build, resources, sync, wireguard
from ..web import human_bytes, redirect, render, toast

router = APIRouter(dependencies=[Depends(current_user)])

RPS = {"rock": "🪨", "paper": "📜", "scissors": "✂️"}
BEATS = {"rock": "scissors", "paper": "rock", "scissors": "paper"}


@router.get("/nodes")
def nodes(request: Request, panel: Panel = Depends(get_panel)):
    rows = panel.db.all("nodes")
    pending = any(n["status"] in ("pending", "joined") for n in rows)
    return render(request, "nodes/list.html", title=t("nav.nodes"), nodes=rows, pending=pending)


@router.post("/nodes/refresh")
async def refresh(request: Request, quiet: bool = False, panel: Panel = Depends(get_panel)):
    done = await sync.refresh_pending(panel)
    if done:
        return redirect(request, "/nodes", t("msg.nodes_paired", count=done))
    if quiet:  # odpytywanie w tle ze strony dołączania — bez dymka co 5 s
        return Response(status_code=204)
    return toast(t("msg.node_not_joined"), "info")


@router.get("/nodes/add")
def add_page(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_ADD_DOCKERS))):
    wg_gateways = panel.wg_gateways()
    has_wg = bool(wg_gateways)
    gateway = wg_gateways[0] if wg_gateways else panel.gateway()
    gateways = panel.gateways()
    return render(
        request, "nodes/add.html", title=t("nodes.add"), gateways=gateways, wg_gateways=wg_gateways, has_wg=has_wg,
        mode=request.query_params.get("mode"), wg_servers=[s for s in wireguard.servers(panel) if s["status"] == "active"],
        target=sync.node_target(gateway) if (gateway and has_wg) else None,
    )  # fmt: skip


@router.post("/nodes/join/direct")
def join_direct(request: Request, name: str = Form(...), address: str = Form(...), gateway_id: str = Form(""), ports: str = Form(""),
                panel: Panel = Depends(get_panel),
                user: dict = Depends(require(Permission.ALLOW_ADD_DOCKERS))):  # fmt: skip
    node_id = node_join.create_direct(panel, name, address, int(gateway_id) if gateway_id.isdigit() else None, ports)
    return redirect(request, f"/nodes/{node_id}/join")


@router.post("/nodes/join/wg")
async def join_wg(request: Request, name: str = Form(...), server_id: int = Form(...), internet: str = Form(""), panel: Panel = Depends(get_panel),
                  user: dict = Depends(require(Permission.ALLOW_ADD_DOCKERS))):  # fmt: skip
    srv = wireguard.server(panel, server_id)
    if not srv or srv["status"] != "active":
        return toast(t("join.no_wg_server"), "err", status=400)
    node_id = node_join.create_behind_wg(panel, srv, name, bool(internet))
    error = await wireguard.sync_if_active(panel, srv)
    return redirect(request, f"/nodes/{node_id}/join", *([t("wg.sync_failed", error=error), "warn"] if error else []))


@router.get("/nodes/{node_id}/join")
async def join_page(request: Request, node: dict = Depends(node_or_404), panel: Panel = Depends(get_panel),
                    user: dict = Depends(require(Permission.ALLOW_ADD_DOCKERS))):  # fmt: skip
    """Jedno polecenie do wklejenia (zawiera kod parowania i klucz VPN) i stan na żywo — panel sam kończy parowanie."""
    if not node_join.pending(node):
        return redirect(request, f"/nodes/{node['id']}")
    return render(request, "nodes/join.html", title=t("msg.title_join_node", name=node["name"]), node=node, conf=node.get("external_wg") or {},
                  script=await node_join.script(panel, node), vpn=await node_join.vpn_file(panel, node), address=panel.node_url(node).split("//", 1)[-1])  # fmt: skip


@router.get("/nodes/{node_id}/join/status")
async def join_status(request: Request, node: dict = Depends(node_or_404), panel: Panel = Depends(get_panel),
                      user: dict = Depends(require(Permission.ALLOW_ADD_DOCKERS))):  # fmt: skip
    from ..services import external_wg

    state = await node_join.try_pair(panel, node)
    if state == "paired":
        return redirect(request, f"/nodes/{node['id']}", t("msg.node_paired", name=node["name"]))
    conf = node.get("external_wg") or {}
    srv = wireguard.server(panel, conf["server"]) if conf.get("server") else None
    check = online = None
    if srv:
        client, live = panel.db.get("wg_clients", conf["client"]) or {}, await wireguard.live_status(panel, srv)
        online = any(p.get("online") for p in (live or {}).get("peers", []) if p["public_key"] == client.get("public_key"))
        check = await external_wg.check(panel, node) if online else {"panel": False, "gateway": None}
    return render(request, "nodes/_join_status.html", node=node, state=state, check=check, online=online, server=srv,
                  connect=node_join.gateway_to_connect(panel, node), address=panel.node_url(node).split("//", 1)[-1])  # fmt: skip


@router.post("/nodes/{node_id}/join/code")
async def join_code(request: Request, code: str = Form(...), node: dict = Depends(node_or_404), panel: Panel = Depends(get_panel),
                    user: dict = Depends(require(Permission.ALLOW_ADD_DOCKERS))):  # fmt: skip
    if node["status"] == "paired":
        return redirect(request, f"/nodes/{node['id']}")
    try:
        await sync.pair_node(panel, node, code)
    except PermissionError as exc:  # zły kod albo odpowiedź innego węzła
        return toast(str(exc), "err", status=400)
    return redirect(request, f"/nodes/{node['id']}", t("msg.node_paired", name=node["name"]))


@router.post("/nodes/{node_id}/join/connect")
async def join_connect(request: Request, node: dict = Depends(node_or_404), panel: Panel = Depends(get_panel),
                       user: dict = Depends(require(Permission.ALLOW_ADD_DOCKERS))):  # fmt: skip
    return toast(t("join.connected", gateway=await node_join.connect_gateway(panel, node)))


@router.post("/nodes/invite")
async def invite(
    request: Request,
    name: str = Form(...),
    lan_subnets: str = Form(""),
    ttl: int = Form(60),
    gateway_id: int | None = Form(None),
    panel: Panel = Depends(get_panel),
    user: dict = Depends(require(Permission.ALLOW_ADD_DOCKERS)),
):
    subnets = [s for s in lan_subnets.replace(",", "\n").splitlines() if s.strip()]
    node_id, token = await sync.invite_node(panel, name, subnets, max(5, min(ttl, 7 * 24 * 60)), gateway_id=gateway_id)
    from ..services import updates

    node = panel.node(node_id)
    gateway = panel.gateway_by_id(node.get("gateway_id")) or panel.gateway()
    images = panel.db.setting("image_prefix") or sync.DEFAULT_IMAGES
    args = (gateway, token, node["name"])
    snippets = {"compose": sync.compose_snippet(*args, images), "shell": sync.shell_snippet(*args, images),
                "run": sync.docker_run_snippet(*args, images), "native": sync.native_snippet(*args, updates.source(panel) or "PanS4ge/deployra")}  # fmt: skip
    return render(request, "nodes/invite.html", title=t("msg.title_join_node", name=node["name"]), node=node, token=token, snippets=snippets,
                  target=sync.node_target(gateway))  # fmt: skip


@router.post("/nodes/direct")
async def add_direct(
    request: Request,
    name: str = Form(""),
    url: str = Form(...),
    code: str = Form(...),
    proxy_address: str = Form(""),
    gateway_id: int | None = Form(None),
    panel: Panel = Depends(get_panel),
    user: dict = Depends(require(Permission.ALLOW_ADD_DOCKERS)),
):
    node = await sync.add_direct_node(panel, name, url, code, proxy_address, gateway_id=gateway_id)
    return redirect(request, f"/nodes/{node['id']}", t("msg.node_paired", name=node["name"]))


@router.post("/nodes/external-wg")
async def add_external_wg(
    request: Request,
    name: str = Form(""),
    address: str = Form(...),
    subnet: str = Form(""),
    container: str = Form(""),
    proxy_address: str = Form(""),
    gateway_id: int | None = Form(None),
    panel: Panel = Depends(get_panel),
    user: dict = Depends(require(Permission.ALLOW_ADD_DOCKERS)),
):
    from ..services import external_wg

    try:
        node_id = external_wg.create(panel, name, address, subnet, container, proxy_address, gateway_id)
    except ValueError as exc:
        return toast(str(exc), "err", status=400)
    return redirect(request, f"/nodes/{node_id}/external-wg")


def _external_node(node: dict = Depends(node_or_404)) -> dict:
    if not node.get("external_wg"):
        raise HTTPException(404)
    return node


@router.get("/nodes/{node_id}/external-wg")
def external_wg_page(request: Request, node: dict = Depends(_external_node), panel: Panel = Depends(get_panel),
                     user: dict = Depends(require(Permission.ALLOW_ADD_DOCKERS))):  # fmt: skip
    from ..services import external_wg

    images = panel.db.setting("image_prefix") or sync.DEFAULT_IMAGES
    gateway = panel.gateway_by_id(node["gateway_id"]) if node.get("gateway_id") else panel.edge()
    return render(request, "nodes/external_wg.html", title=t("extnode.title", name=node["name"]), node=node, conf=node["external_wg"],
                  compose=external_wg.compose_snippet(node, images), gateway=gateway)  # fmt: skip


@router.get("/nodes/{node_id}/external-wg/check")
async def external_wg_check(request: Request, node: dict = Depends(_external_node), panel: Panel = Depends(get_panel),
                            user: dict = Depends(require(Permission.ALLOW_ADD_DOCKERS))):  # fmt: skip
    from ..services import external_wg

    return render(request, "nodes/_external_wg_check.html", node=node, conf=node["external_wg"], check=await external_wg.check(panel, node))


@router.post("/nodes/{node_id}/external-wg/client-conf")
async def external_wg_client_conf(request: Request, conf: str = Form(...), node: dict = Depends(_external_node),
                                  user: dict = Depends(require(Permission.ALLOW_ADD_DOCKERS))):  # fmt: skip
    """wg0.conf węzła z pliku klienta wg-easy — tylko w odpowiedzi, klucz prywatny nie trafia do bazy panelu."""
    from ..services import external_wg

    try:
        wg0 = external_wg.client_conf(node, conf)
    except ValueError as exc:
        return toast(str(exc), "err", status=400)
    return render(request, "nodes/_external_wg_conf.html", wg0=wg0, install=external_wg.install_snippet(wg0))


@router.post("/nodes/{node_id}/external-wg/pair")
async def external_wg_pair(request: Request, code: str = Form(...), node: dict = Depends(_external_node), panel: Panel = Depends(get_panel),
                           user: dict = Depends(require(Permission.ALLOW_ADD_DOCKERS))):  # fmt: skip
    try:
        node = await sync.pair_node(panel, node, code)
    except PermissionError as exc:  # zły kod albo odpowiedź innego węzła
        return toast(str(exc), "err", status=400)
    return redirect(request, f"/nodes/{node['id']}", t("msg.node_paired", name=node["name"]))


@router.get("/nodes/{node_id}")
async def node_page(request: Request, node: dict = Depends(node_or_404), panel: Panel = Depends(get_panel), user: dict = Depends(current_user)):
    if node_join.pending(node) and has(user, Permission.ALLOW_ADD_DOCKERS):
        return redirect(request, f"/nodes/{node['id']}/join")
    gateway = panel.gateway_by_id(node.get("gateway_id")) or panel.gateway()
    has_wg = bool(gateway and gateway.get("wg_enabled", 1) and gateway.get("role") != "proxy")
    target = sync.node_target(gateway) if (gateway and has_wg) else None
    token = request.query_params.get("token")
    snippets = None
    if node["status"] != "paired" and node.get("transport") == "tunnel" and gateway and has_wg:
        if token:
            from ..services import updates
            images = panel.db.setting("image_prefix") or sync.DEFAULT_IMAGES
            args = (gateway, token, node["name"])
            snippets = {
                "compose": sync.compose_snippet(*args, images),
                "shell": sync.shell_snippet(*args, images),
                "run": sync.docker_run_snippet(*args, images),
                "native": sync.native_snippet(*args, updates.source(panel) or "PanS4ge/deployra"),
            }
        else:
            expires = float(node.get("token_expires") or 0)
            if expires < time.time() or request.query_params.get("reinvite") == "1":
                try:
                    token, snippets = await sync.reinvite_node(panel, node)
                except Exception:
                    pass
    return render(request, "nodes/overview.html", title=node["name"], node=node, tab="overview",
                  gateway=gateway, has_wg=has_wg, target=target, snippets=snippets, token=token,
                  **resources.health(node["id"]))  # fmt: skip


@router.post("/nodes/{node_id}/reinvite")
async def reinvite(
    request: Request,
    node: dict = Depends(node_or_404),
    panel: Panel = Depends(get_panel),
    user: dict = Depends(require(Permission.ALLOW_ADD_DOCKERS)),
):
    if node["status"] == "paired":
        return redirect(request, f"/nodes/{node['id']}", t("msg.node_already_paired", default="Węzeł jest już sparowany."))
    token, _ = await sync.reinvite_node(panel, node)
    return redirect(request, f"/nodes/{node['id']}?token={token}")


@router.get("/nodes/{node_id}/vitals")
async def vitals(request: Request, node: dict = Depends(node_or_404), panel: Panel = Depends(get_panel)):
    data, error = None, None
    if node["status"] != "paired":
        error = t("nodes.not_paired")
    else:
        try:
            data = await asyncio.wait_for(panel.node_client(node).get("/api/vitals"), timeout=8)
            if node.get("ram_limit_mb"):  # zużycie RAM liczone z kontenerów — potrzebny odczyt z /api/usage (najwyżej co 90 s)
                usage = await asyncio.wait_for(resources.current(panel, node), timeout=25)
                data = resources.apply_limits(node, data, (usage or {}).get("containers"))
        except (RemoteError, httpx.HTTPError, asyncio.TimeoutError) as exc:
            error = getattr(exc, "detail", None) or t("msg.node_not_responding")
    compact = request.query_params.get("compact") == "1"
    counts = resources.container_counts(node["id"]) if data else None
    return render(request, "partials/vitals.html", node=node, v=data, error=error, compact=compact, counts=counts,
                  stuck=resources.health(node["id"])["stuck"])  # fmt: skip


def history_labels(starts: list[float], step: float) -> list[str]:
    fmt = "%H:%M" if step < 3600 else "%d.%m %H:00" if step == 3600 else "%d.%m"
    return [clock.local(ts).strftime(fmt) for ts in starts]


@router.get("/nodes/{node_id}/resources")
def node_resources(request: Request, range: str = "24h", node: dict = Depends(node_or_404), panel: Panel = Depends(get_panel)):
    span = range if range in resources.RANGES else "24h"
    data = resources.node_history(panel, node["id"], span)
    chart, cut = None, resources.trimmed(data, ("cpu", "ram", "disk"))
    if cut:
        starts, v = cut
        chart = charts.area_chart(history_labels(starts, data["step"]), [
            ("CPU %", v["cpu"], "#8b5cf6", True), ("RAM %", v["ram"], "#22d3ee", False), (t("res.disk") + " %", v["disk"], "#f472b6", False),
        ], height=200, scale_max=100)  # fmt: skip
    latest = resources.LATEST.get(node["id"]) or {}
    apps = {a["slug"]: a for a in panel.db.fetchall("SELECT id, slug, name FROM apps WHERE node_id = ?", [node["id"]])}
    rows = []
    for c in latest.get("containers") or []:
        if c.get("state") != "running":
            continue
        rows.append({**c, "app_row": apps.get(c.get("app") or "")})
    rows.sort(key=lambda c: -(c.get("mem") or 0))
    return render(request, "partials/node_resources.html", node=node, chart=chart, span=span, ranges=list(resources.RANGES),
                  rows=rows[:12], host=latest.get("host") or {}, updated=latest.get("ts"))  # fmt: skip


@router.post("/nodes/{node_id}/info")
async def refresh_info(request: Request, node: dict = Depends(node_or_404), panel: Panel = Depends(get_panel)):
    info = await panel.node_client(node).get("/api/info", params={"refresh": "true"})
    panel.db.update("nodes", node["id"], info=info)
    target = request.headers.get("referer") or f"/nodes/{node['id']}"
    return redirect(request, target, t("msg.node_refreshed"))


@router.post("/nodes/{node_id}/rps")
async def rps(request: Request, choice: str = Form(...), node: dict = Depends(node_or_404), panel: Panel = Depends(get_panel)):
    if choice not in RPS:
        choice = random.choice(list(RPS))
    started = time.perf_counter()
    try:
        answer = (await panel.node_client(node).post("/api/rps"))["chosen"]
    except (RemoteError, httpx.HTTPError):
        return render(request, "partials/rps.html", walkover=True)
    elapsed = (time.perf_counter() - started) * 1000
    result = "draw" if answer == choice else ("win" if BEATS[choice] == answer else "lose")
    return render(request, "partials/rps.html", you=RPS[choice], node=RPS[answer], result=result, ms=round(elapsed, 1), walkover=False)


@router.post("/nodes/{node_id}/rename")
def rename(request: Request, name: str = Form(...), node: dict = Depends(node_or_404), panel: Panel = Depends(get_panel),
           user: dict = Depends(require(Permission.ALLOW_MODIFY_DOCKERS))):  # fmt: skip
    panel.db.update("nodes", node["id"], name=name.strip()[:60] or node["name"])
    return redirect(request, f"/nodes/{node['id']}", t("msg.renamed"))


@router.post("/nodes/{node_id}/limits")
def limits(request: Request, ram_limit_mb: str = Form(""), disk_limit_gb: str = Form(""), node: dict = Depends(node_or_404),
           panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_MODIFY_DOCKERS))):  # fmt: skip
    ram = int(ram_limit_mb) if ram_limit_mb.strip().isdigit() and int(ram_limit_mb) >= 64 else None
    disk = int(disk_limit_gb) if disk_limit_gb.strip().isdigit() and int(disk_limit_gb) >= 1 else None
    panel.db.update("nodes", node["id"], ram_limit_mb=ram, disk_limit_gb=disk)
    latest = resources.LATEST.get(node["id"])
    if latest:  # ostatni odczyt od razu z nowymi limitami (zużycie kontenerów już w nim jest)
        latest["host"] = resources.apply_limits({**node, "ram_limit_mb": ram, "disk_limit_gb": disk}, latest.get("host"), latest.get("containers") or [])
    return redirect(request, f"/nodes/{node['id']}/settings", t("nodes.limits_saved"))


@router.post("/nodes/{node_id}/builder")
def save_builder(request: Request, builder: str = Form(""), node: dict = Depends(node_or_404), panel: Panel = Depends(get_panel),
                 user: dict = Depends(require(Permission.ALLOW_MODIFY_DOCKERS))):  # fmt: skip
    try:
        chosen = remote_build.clean(panel, builder, node)
    except ValueError as exc:
        return toast(str(exc), "err", status=400)
    panel.db.update("nodes", node["id"], build_node_id=int(chosen) if chosen and chosen.isdigit() else None)
    return redirect(request, f"/nodes/{node['id']}/settings", t("build.saved"))


@router.post("/nodes/{node_id}/cleanup")
async def save_cleanup(request: Request, node: dict = Depends(node_or_404), panel: Panel = Depends(get_panel),
                       user: dict = Depends(require(Permission.ALLOW_DELETE_DOCKERS))):  # fmt: skip
    disk_care.save(panel, node, await request.form())
    return redirect(request, f"/nodes/{node['id']}/images", t("diskcare.saved"))


@router.post("/nodes/{node_id}/cleanup/now")
async def cleanup_now(request: Request, deep: str = Form(""), node: dict = Depends(node_or_404), panel: Panel = Depends(get_panel),
                      user: dict = Depends(require(Permission.ALLOW_DELETE_DOCKERS))):  # fmt: skip
    result = await disk_care.clean(panel, node, bool(deep))
    if result.get("busy"):
        return toast(t("diskcare.busy"), "warn", status=409)
    return redirect(request, f"/nodes/{node['id']}/images", t("diskcare.done", size=human_bytes(result.get("freed") or 0)))


@router.post("/nodes/{node_id}/open-ports")
def open_ports(request: Request, ports: str = Form(""), node: dict = Depends(node_or_404), panel: Panel = Depends(get_panel),
               user: dict = Depends(require(Permission.ALLOW_MODIFY_DOCKERS))):  # fmt: skip
    node_join.open_ports(ports)  # ValueError przy złym zapisie
    panel.db.update("nodes", node["id"], open_ports=ports.strip() or None)
    return redirect(request, f"/nodes/{node['id']}/settings", t("nodes.ports_saved"))


@router.post("/nodes/{node_id}/ram-balance")
async def ram_balance_switch(request: Request, on: str = Form(""), node: dict = Depends(node_or_404), panel: Panel = Depends(get_panel),
                             user: dict = Depends(require(Permission.ALLOW_MODIFY_DOCKERS))):  # fmt: skip
    """Automatyczny podział RAM-u; wyłączenie przywraca limity z ustawień aplikacji."""
    if on and node_limits.lacks_memory(node):
        return toast(t("nolimit.ram_balance"), "err", status=400)
    panel.db.update("nodes", node["id"], ram_balance=int(bool(on)), ram_error=None)
    if on:
        return redirect(request, f"/nodes/{node['id']}/settings", t("ram.on_done"))
    try:
        await ram_balance.restore(panel, node)
    except (RemoteError, httpx.HTTPError, OSError):
        return redirect(request, f"/nodes/{node['id']}/settings", t("ram.off_offline"), "warn")
    return redirect(request, f"/nodes/{node['id']}/settings", t("ram.off_done"))


@router.post("/nodes/{node_id}/address")
def address(request: Request, proxy_address: str = Form(""), node: dict = Depends(node_or_404), panel: Panel = Depends(get_panel),
            user: dict = Depends(require(Permission.ALLOW_MODIFY_DOCKERS))):  # fmt: skip
    panel.db.update("nodes", node["id"], proxy_address=proxy_address.strip() or LOCAL_UPSTREAM)
    return redirect(request, f"/nodes/{node['id']}/settings", t("msg.address_saved"))


@router.post("/nodes/{node_id}/ingress")
async def ingress_on(request: Request, port: int = Form(...), node: dict = Depends(node_or_404), panel: Panel = Depends(get_panel),
                     user: dict = Depends(require(Permission.ALLOW_MODIFY_DOCKERS))):  # fmt: skip
    from ..services import node_ingress

    try:
        res = await node_ingress.enable(panel, node, port)
    except ValueError as exc:
        return toast(str(exc), "err", status=400)
    return redirect(request, f"/nodes/{node['id']}/settings", t("nodes.ingress.done", port=res["port"], routes=res["routes"] or 0))


@router.post("/nodes/{node_id}/ingress/off")
async def ingress_off(request: Request, node: dict = Depends(node_or_404), panel: Panel = Depends(get_panel),
                      user: dict = Depends(require(Permission.ALLOW_MODIFY_DOCKERS))):  # fmt: skip
    from ..services import node_ingress

    await node_ingress.disable(panel, node)
    return redirect(request, f"/nodes/{node['id']}/settings", t("nodes.ingress.off_done"))


@router.post("/nodes/{node_id}/gateway")
async def node_gateway(
    request: Request,
    gateway_id: int | None = Form(None),
    node: dict = Depends(node_or_404),
    panel: Panel = Depends(get_panel),
    user: dict = Depends(require(Permission.ALLOW_MODIFY_DOCKERS)),
):
    panel.db.update("nodes", node["id"], gateway_id=gateway_id)
    from ..services import proxy_state
    try:
        await proxy_state.push(panel)
    except Exception:
        pass
    return redirect(request, f"/nodes/{node['id']}/settings", t("msg.gateway_saved"))


@router.post("/nodes/{node_id}/subnets")
async def subnets(request: Request, lan_subnets: str = Form(""), node: dict = Depends(node_or_404), panel: Panel = Depends(get_panel),
                  user: dict = Depends(require(Permission.ALLOW_TUNNEL))):  # fmt: skip
    result = await sync.set_node_lan(panel, node, [s for s in lan_subnets.replace(",", "\n").splitlines()])
    if not result["node"]:  # starszy węzeł: hub i bramka już wiedzą, NAT na węźle po aktualizacji / ręcznie
        return toast(t("msg.subnets_saved_node_old"), "warn")
    return toast(t("msg.subnets_saved"), "ok")


@router.post("/nodes/{node_id}/repair")
async def repair(request: Request, code: str = Form(...), node: dict = Depends(node_or_404), panel: Panel = Depends(get_panel),
                 user: dict = Depends(require(Permission.ALLOW_ADD_DOCKERS))):  # fmt: skip
    await sync.pair_node(panel, node, code)
    return redirect(request, f"/nodes/{node['id']}", t("msg.repaired"))


@router.get("/nodes/{node_id}/ports")
async def node_ports(request: Request, node: dict = Depends(node_or_404), ep: str = "local", panel: Panel = Depends(get_panel)):
    try:
        ports_data = await panel.node_client(node).get("/api/ports")
    except Exception:
        ports_data = {"pool": [20000, 29999], "used": []}
    return render(request, "nodes/ports.html", title=f"{node['name']} · Porty", node=node, tab="ports", ports_data=ports_data)


@router.get("/nodes/{node_id}/proxmox")
async def node_proxmox(request: Request, node: dict = Depends(node_or_404), ep: str = "local", panel: Panel = Depends(get_panel)):
    client = panel.node_client(node)
    error = None
    try:
        entities = await client.get("/api/proxmox/entities", timeout=45)  # Proxmox po SSH może odpowiadać wolniej
    except RemoteError as exc:
        entities, error = [], exc.detail
    except Exception:
        entities = []
    pve_url = (node.get("info") or {}).get("proxmox_url")
    return render(request, "nodes/proxmox.html", title=f"{node['name']} · Proxmox VE", node=node, tab="proxmox", entities=entities, proxmox_url=pve_url,
                  error=error)  # fmt: skip


@router.post("/nodes/{node_id}/proxmox/{kind}/{vmid}/action/{action}")
async def proxmox_action(request: Request, node_id: int, kind: str, vmid: int, action: str, node: dict = Depends(node_or_404), panel: Panel = Depends(get_panel),
                         user: dict = Depends(require(Permission.ALLOW_MODIFY_DOCKERS))):
    client = panel.node_client(node)
    await client.post(f"/api/proxmox/{kind}/{vmid}/action/{action}", timeout=120)  # łagodne zamykanie trwa do minuty
    return toast(f"Wykonano: {action} na #{vmid}")


@router.post("/nodes/{node_id}/proxmox/config")
async def proxmox_config(request: Request, node_id: int, url: str = Form(...), node: dict = Depends(node_or_404), panel: Panel = Depends(get_panel),
                         user: dict = Depends(require(Permission.ALLOW_MODIFY_DOCKERS))):
    client = panel.node_client(node)
    await client.post("/api/proxmox/config", json={"url": url.strip()})
    info = node.get("info") or {}
    info["proxmox_url"] = url.strip()
    panel.db.update("nodes", node["id"], info=info)
    return toast(t("msg.pve_address_saved"))


@router.post("/nodes/{node_id}/delete")
async def delete(request: Request, node: dict = Depends(node_or_404), panel: Panel = Depends(get_panel),
                 user: dict = Depends(require(Permission.ALLOW_DELETE_DOCKERS))):  # fmt: skip
    apps = panel.db.fetchall("SELECT slug FROM apps WHERE node_id = ?", [node["id"]])
    if apps:
        raise LookupError(t("msg.node_has_apps", apps=", ".join(a["slug"] for a in apps)))
    copies = panel.db.fetchall("SELECT a.name FROM app_standby s JOIN apps a ON a.id = s.app_id WHERE s.node_id = ? ORDER BY a.name", [node["id"]])
    if copies:
        raise LookupError(t("standby.node_in_use", apps=", ".join(a["name"] for a in copies)))
    await sync.remove_node(panel, node)
    return redirect(request, "/nodes", t("msg.node_deleted", name=node["name"]))
