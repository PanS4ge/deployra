"""Zakładka WireGuard: serwer dla klientów na bramce (import z wg-easy, klienci, QR, linki, ustawienia)."""

from __future__ import annotations

import ipaddress
import time
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import PlainTextResponse, Response

from deployra_common import wg

from ..context import Panel, get_panel
from ..db import now
from ..deps import current_user, require
from ..i18n import t
from ..permissions import Permission
from ..services import wireguard
from ..web import redirect, render, toast

router = APIRouter(dependencies=[Depends(current_user), Depends(require(Permission.ALLOW_MODIFY_DOCKERS))])
public = APIRouter()


def _server(panel: Panel, sid: int) -> dict:
    srv = wireguard.server(panel, sid)
    if not srv:
        raise HTTPException(404)
    return srv


def _client(panel: Panel, srv: dict, cid: int) -> dict:
    c = panel.db.get("wg_clients", cid)
    if not c or c["server_id"] != srv["id"]:
        raise HTTPException(404)
    return c


def _date(value: str) -> float | None:
    """Data z pola <input type=date> → koniec tego dnia (UTC); pusto = bez wygasania."""
    value = (value or "").strip()
    if not value:
        return None
    try:
        day = datetime.strptime(value[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        raise ValueError(t("wg.bad_date")) from None
    return day.timestamp() + 86399


def _list(value: str) -> list[str] | None:
    items = [v.strip() for v in value.replace("\n", ",").split(",") if v.strip()]
    return items or None


@router.get("/wireguard")
async def index(request: Request, panel: Panel = Depends(get_panel)):
    rows = wireguard.servers(panel)
    if len(rows) == 1 and not request.query_params.get("all"):
        return redirect(request, f"/wireguard/{rows[0]['id']}")
    return render(request, "wireguard/index.html", title="WireGuard", servers=rows, found=await wireguard.find_wg_easy(panel), gateways=panel.gateways(),
                  counts={s["id"]: len(wireguard.clients(panel, s["id"])) for s in rows})  # fmt: skip


@router.post("/wireguard/import")
async def import_wg_easy(request: Request, node_id: int = Form(0), container: str = Form("wg-easy"), gateway_id: int = Form(...),
                         name: str = Form(""), target: str = Form(""), panel: Panel = Depends(get_panel)):  # fmt: skip
    if target:  # „węzeł:kontener” z listy wykrytych wg-easy
        node_part, _, container = target.partition(":")
        node_id = int(node_part) if node_part.isdigit() else 0
    try:
        sid, warnings = await wireguard.import_wg_easy(panel, node_id, container.strip() or "wg-easy", gateway_id, name)
    except Exception as exc:  # noqa: BLE001 — komunikat dla użytkownika (zły kontener, brak pliku, węzeł offline)
        return toast(t("wg.import_failed", error=getattr(exc, "detail", None) or str(exc)), "err", status=400)
    count = len(wireguard.clients(panel, sid))
    message = t("wg.imported", count=count) + (" " + " ".join(warnings) if warnings else "")
    return redirect(request, f"/wireguard/{sid}", message)


@router.post("/wireguard/new")
async def new_server(request: Request, name: str = Form(...), gateway_id: int = Form(...), port: int = Form(51820),
                     ipv4_cidr: str = Form("10.9.0.0/24"), host: str = Form(...), panel: Panel = Depends(get_panel)):  # fmt: skip
    try:
        net = ipaddress.ip_network(ipv4_cidr.strip(), strict=False)
        if net.version != 4 or net.prefixlen > 30:
            raise ValueError
    except ValueError:
        return toast(t("wg.bad_cidr"), "err", status=400)
    private, public_key = wg.genkey()
    sid = panel.db.insert("wg_servers", name=name.strip()[:60] or "WireGuard", gateway_id=gateway_id, iface="wgsrv0",
                          private_key=panel.sealer.seal(private), public_key=public_key, port=port, host=host.strip(),
                          ipv4_cidr=str(net), ipv6_cidr=None, mtu=1420, keepalive=0, default_dns=["1.1.1.1"],
                          default_allowed_ips=["0.0.0.0/0", "::/0"], nat=1, status="draft", origin={"kind": "new"}, created_at=now())  # fmt: skip
    return redirect(request, f"/wireguard/{sid}", t("wg.created"))


@router.get("/wireguard/{sid}")
async def show(request: Request, sid: int, panel: Panel = Depends(get_panel)):
    srv = _server(panel, sid)
    live = await wireguard.live_status(panel, srv)
    place = await wireguard.placement(panel, srv) if srv["status"] == "draft" else None
    peers = {p["public_key"]: p for p in (live or {}).get("peers", [])}
    rows = wireguard.clients(panel, sid)
    origin = srv.get("origin") or {}
    node = panel.node(origin["node_id"]) if origin.get("node_id") else None
    return render(request, "wireguard/server.html", title=f"WireGuard · {srv['name']}", srv=srv, live=live, peers=peers,
                  clients=rows, gateways=panel.gateways(), origin=origin, place=place, origin_node=node, now=time.time(),
                  day=lambda ts: datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d"),
                  online=sum(1 for p in peers.values() if p.get("online")))  # fmt: skip


@router.post("/wireguard/{sid}/settings")
async def settings(request: Request, sid: int, name: str = Form(...), gateway_id: int = Form(...), host: str = Form(""),
                   public_port: str = Form(""), dns: str = Form(""), allowed_ips: str = Form(""), keepalive: str = Form(""),
                   mtu: str = Form(""), panel: Panel = Depends(get_panel)):  # fmt: skip
    srv = _server(panel, sid)
    try:
        allowed = _list(allowed_ips)
        for net in allowed or []:
            ipaddress.ip_network(net, strict=False)
        for server in _list(dns) or []:
            ipaddress.ip_address(server)
        values = {"name": name.strip()[:60] or srv["name"], "gateway_id": gateway_id, "host": host.strip() or None,
                  "public_port": int(public_port) if public_port.strip() else None, "default_dns": _list(dns),
                  "default_allowed_ips": allowed, "keepalive": int(keepalive) if keepalive.strip() else 0,
                  "mtu": int(mtu) if mtu.strip() else None}  # fmt: skip
    except ValueError:
        return toast(t("wg.bad_settings"), "err", status=400)
    if srv["status"] == "active" and gateway_id != srv["gateway_id"]:
        return toast(t("wg.gateway_locked"), "err", status=400)
    panel.db.update("wg_servers", sid, **values)
    error = await wireguard.sync_if_active(panel, wireguard.server(panel, sid))
    return redirect(request, f"/wireguard/{sid}", t("wg.saved") if not error else t("wg.sync_failed", error=error))


@router.post("/wireguard/{sid}/cutover")
async def cutover(request: Request, sid: int, panel: Panel = Depends(get_panel)):
    srv = _server(panel, sid)
    if srv["status"] == "active":
        return toast(t("wg.already_active"), "info")
    if not srv.get("host"):
        return toast(t("wg.need_host"), "err", status=400)
    job = panel.jobs.start("wireguard", t("wg.cutover_job", name=srv["name"]), lambda job: wireguard.cutover(panel, job, sid))
    return redirect(request, f"/jobs/{job.id}")


@router.post("/wireguard/{sid}/use-gateway")
async def use_gateway(request: Request, sid: int, gateway_id: int = Form(...), panel: Panel = Depends(get_panel)):
    srv = _server(panel, sid)
    gw = panel.gateway_by_id(gateway_id)
    if not gw:
        return toast(t("wg.err_no_gateway"), "err", status=400)
    if srv["status"] == "active":
        return toast(t("wg.gateway_change_active"), "err", status=400)
    panel.db.update("wg_servers", sid, gateway_id=gateway_id, last_error=None)
    return redirect(request, f"/wireguard/{sid}", t("wg.gateway_changed", name=gw["name"]))


@router.post("/wireguard/{sid}/fix-gateway")
async def fix_gateway(request: Request, sid: int, panel: Panel = Depends(get_panel)):
    srv = _server(panel, sid)
    job = panel.jobs.start("wireguard", t("wg.fix_job", name=srv["name"]), lambda job: wireguard.fix_gateway(panel, job, sid))
    return redirect(request, f"/jobs/{job.id}")


@router.post("/wireguard/{sid}/start")
async def start(request: Request, sid: int, panel: Panel = Depends(get_panel)):
    srv = _server(panel, sid)
    if (srv.get("origin") or {}).get("kind") == "wg-easy" and srv["status"] == "draft":
        return toast(t("wg.use_cutover"), "err", status=400)
    if not srv.get("host"):
        return toast(t("wg.need_host"), "err", status=400)
    panel.db.update("wg_servers", sid, status="active")
    try:
        status = await wireguard.push(panel, wireguard.server(panel, sid))
    except Exception as exc:  # noqa: BLE001
        panel.db.update("wg_servers", sid, status=srv["status"])
        return toast(t("wg.sync_failed", error=getattr(exc, "detail", None) or str(exc)), "err", status=400)
    if status.get("error"):
        return toast(t("wg.sync_failed", error=status["error"]), "err", status=400)
    return redirect(request, f"/wireguard/{sid}", t("wg.started"))


@router.post("/wireguard/{sid}/stop")
async def stop(request: Request, sid: int, panel: Panel = Depends(get_panel)):
    srv = _server(panel, sid)
    panel.db.update("wg_servers", sid, status="stopped")
    try:
        await wireguard.push(panel, wireguard.server(panel, sid), enabled=False)
    except Exception as exc:  # noqa: BLE001
        panel.db.update("wg_servers", sid, status=srv["status"])
        return toast(t("wg.sync_failed", error=getattr(exc, "detail", None) or str(exc)), "err", status=400)
    return redirect(request, f"/wireguard/{sid}", t("wg.stopped"))


@router.post("/wireguard/{sid}/delete")
async def delete(request: Request, sid: int, panel: Panel = Depends(get_panel)):
    srv = _server(panel, sid)
    if srv["status"] == "active":
        return toast(t("wg.stop_first"), "err", status=400)
    panel.db.execute("DELETE FROM wg_clients WHERE server_id = ?", [sid])
    panel.db.delete("wg_servers", sid)
    return redirect(request, "/wireguard?all=1", t("wg.deleted"))


# --- klienci -------------------------------------------------------------------------------------


@router.post("/wireguard/{sid}/clients")
async def add_client(request: Request, sid: int, name: str = Form(...), expires: str = Form(""), panel: Panel = Depends(get_panel)):
    srv = _server(panel, sid)
    try:
        cid = wireguard.create_client(panel, srv, name, _date(expires))
    except ValueError as exc:
        return toast(str(exc), "err", status=400)
    error = await wireguard.sync_if_active(panel, srv)
    return redirect(request, f"/wireguard/{sid}?show={cid}", t("wg.client_added") if not error else t("wg.sync_failed", error=error))


@router.post("/wireguard/{sid}/clients/{cid}/toggle")
async def toggle_client(request: Request, sid: int, cid: int, panel: Panel = Depends(get_panel)):
    srv = _server(panel, sid)
    c = _client(panel, srv, cid)
    panel.db.update("wg_clients", cid, enabled=0 if c["enabled"] else 1)
    error = await wireguard.sync_if_active(panel, srv)
    return redirect(request, f"/wireguard/{sid}", (t("wg.client_disabled") if c["enabled"] else t("wg.client_enabled"))
                    if not error else t("wg.sync_failed", error=error))  # fmt: skip


@router.post("/wireguard/{sid}/clients/{cid}/expires")
async def client_expires(request: Request, sid: int, cid: int, expires: str = Form(""), panel: Panel = Depends(get_panel)):
    srv = _server(panel, sid)
    _client(panel, srv, cid)
    try:
        at = _date(expires)
    except ValueError as exc:
        return toast(str(exc), "err", status=400)
    panel.db.update("wg_clients", cid, expires_at=at, **({"enabled": 1} if at is None or at > time.time() else {}))
    error = await wireguard.sync_if_active(panel, srv)
    return redirect(request, f"/wireguard/{sid}", t("wg.saved") if not error else t("wg.sync_failed", error=error))


@router.post("/wireguard/{sid}/clients/{cid}/delete")
async def delete_client(request: Request, sid: int, cid: int, panel: Panel = Depends(get_panel)):
    srv = _server(panel, sid)
    _client(panel, srv, cid)
    panel.db.delete("wg_clients", cid)
    error = await wireguard.sync_if_active(panel, srv)
    return redirect(request, f"/wireguard/{sid}", t("wg.client_deleted") if not error else t("wg.sync_failed", error=error))


@router.get("/wireguard/{sid}/clients/{cid}/show")
async def client_show(request: Request, sid: int, cid: int, panel: Panel = Depends(get_panel)):
    srv = _server(panel, sid)
    c = _client(panel, srv, cid)
    conf = wireguard.client_conf(panel, srv, c)
    return render(request, "wireguard/_client.html", srv=srv, c=c, conf=conf, qr=wireguard.qr_svg(conf) if conf else None)


@router.get("/wireguard/{sid}/clients/{cid}/conf")
async def client_download(sid: int, cid: int, panel: Panel = Depends(get_panel)):
    srv = _server(panel, sid)
    c = _client(panel, srv, cid)
    conf = wireguard.client_conf(panel, srv, c)
    if not conf:
        raise HTTPException(404, t("wg.no_private_key"))
    return PlainTextResponse(conf, headers={"Content-Disposition": f'attachment; filename="{wireguard.conf_filename(c)}"'})


@router.post("/wireguard/{sid}/clients/{cid}/link")
async def client_link(request: Request, sid: int, cid: int, panel: Panel = Depends(get_panel)):
    srv = _server(panel, sid)
    c = _client(panel, srv, cid)
    if not c.get("private_key"):
        return toast(t("wg.no_private_key"), "err", status=400)
    token = wireguard.create_link(panel, c)
    url = str(request.base_url).rstrip("/") + f"/hooks/wg/{token}"
    return render(request, "wireguard/_link.html", url=url, ttl=wireguard.LINK_TTL // 60)


@public.get("/hooks/wg/{token}")
async def one_time_link(token: str, panel: Panel = Depends(get_panel)):
    found = wireguard.consume_link(panel, token)
    if not found:
        return Response(t("wg.link_gone"), status_code=404, media_type="text/plain; charset=utf-8")
    srv, c = found
    conf = wireguard.client_conf(panel, srv, c)
    if not conf:
        return Response(t("wg.link_gone"), status_code=404, media_type="text/plain; charset=utf-8")
    return PlainTextResponse(conf, headers={"Content-Disposition": f'attachment; filename="{wireguard.conf_filename(c)}"',
                                            "Cache-Control": "no-store"})  # fmt: skip
