"""Docker na węźle (zamiennik Portainera): kontenery, logi, statystyki, obrazy, wolumeny, sieci, stacki, SFTP."""

from __future__ import annotations

import asyncio
import contextvars
import json
import re
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from fastapi.sse import EventSourceResponse, ServerSentEvent
from pydantic import ValidationError

from deployra_common import container_profiles
from deployra_common.client import RemoteError, SignedClient
from deployra_common.jobs import Job
from deployra_common.schemas import ContainerSpec, NetworkSpec, PortMap, StackSpec, VolumeMount, VolumeSpec

from ..context import Panel, get_panel
from ..deps import current_user, node_or_404, require, require_any
from ..i18n import t
from ..permissions import Permission, has
from ..services import disk_care, ram_balance, relay, resources, sftp_access, stack_files
from ..web import host_access_denied, redirect, render, templates, toast, toast_headers
from .jobs import line_html

router = APIRouter(dependencies=[Depends(current_user)])


def _client(panel: Panel, node: dict) -> SignedClient:
    return panel.node_client(node)


def relay_job(panel: Panel, node: dict, title: str, method: str, path: str, body: Any = None) -> Job:
    """Uruchamia zadanie na węźle i przepisuje jego log do zadania panelu."""
    client = _client(panel, node)

    async def work(job: Job) -> Any:
        if method == "DELETE":
            started = await client.delete(path)
        elif method == "PUT":
            started = await client.put(path, json=body)
        else:
            started = await client.post(path, json=body)
        return await relay.follow_remote_job(client, started["job"]["id"], job)

    return panel.jobs.start("node", title, work)


def app_slugs(panel: Panel, node_id: int) -> dict[str, int]:
    """Aplikacje węzła: identyfikator → numer. Stack o tej samej nazwie to aplikacja compose, a nie zwykły stack."""
    return {a["slug"]: a["id"] for a in panel.db.fetchall("SELECT id, slug FROM apps WHERE node_id = ?", [node_id])}


def ep_param(ep: str = "local") -> str:
    """Endpoint Dockera: `local` (host) albo `ct-<vmid>` (kontener LXC na Proxmoxie)."""
    ep = (ep or "local").strip()
    if not ep or ep == "None":
        ep = "local"
    if not re.match(r"^(local|ct-\d{1,9})$", ep):
        raise HTTPException(400, t("msg.bad_endpoint"))
    return ep


def _p(path: str, ep: str) -> str:
    return f"{path}{'&' if '?' in path else '?'}ep={ep}"


def _q(ep: str) -> str:
    return "" if ep == "local" else f"?ep={ep}"


def _errors(exc: ValidationError) -> str:
    return "\n".join(f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors())


# --- kontenery -------------------------------------------------------------------------


@router.get("/nodes/{node_id}/containers")
async def containers(request: Request, node: dict = Depends(node_or_404), ep: str = Depends(ep_param), panel: Panel = Depends(get_panel)):
    health = resources.health(node["id"]) if ep == "local" else {"stuck": False, "cut_off": []}
    # zacięty Docker: lista i tak by nie przyszła, a strona czekałaby na nią do limitu czasu
    items = [] if health["stuck"] else await _client(panel, node).get(_p("/api/containers", ep))
    cut = {str(c["id"])[:12] for c in health["cut_off"]}
    for c in items or []:
        c["cut_off"] = c.get("short_id") in cut
        c["profile"] = container_profiles.detect_profile(c.get("image", ""), ports=c.get("ports"))
    from ..services import uptime

    monitors = uptime.container_stats(panel, node["id"], ep)
    proxy_map: dict[int, list[str]] = {}
    for site in panel.db.all("sites"):
        tg = site.get("target") or {}
        tg_node = tg.get("node_id") if tg.get("type") == "node" else tg.get("via_node")
        if tg_node == node["id"] and tg.get("port") and site.get("domains"):
            try:
                proxy_map.setdefault(int(tg["port"]), []).extend(site["domains"])
            except (ValueError, TypeError):
                pass
    template = "nodes/_containers_table.html" if request.headers.get("HX-Target") == "containers" else "nodes/containers.html"
    return render(request, template, title=f"{node['name']} · {t('containers.crumb')}", node=node, tab="containers", items=items, monitors=monitors, proxy_map=proxy_map,
                  app_slugs=app_slugs(panel, node["id"]), **health)  # fmt: skip


@router.post("/nodes/{node_id}/containers/{cid}/action/{action}")
async def container_action(request: Request, cid: str, action: str, node: dict = Depends(node_or_404), ep: str = Depends(ep_param), panel: Panel = Depends(get_panel),
                           user: dict = Depends(require(Permission.ALLOW_MODIFY_DOCKERS))):  # fmt: skip
    await _client(panel, node).post(_p(f"/api/containers/{cid}/action/{action}", ep))
    known = ("start", "stop", "restart", "kill", "pause", "unpause")
    from ..services import sleep

    if action in ("stop", "kill", "pause"):
        from ..services import alerts, uptime

        for row in panel.db.fetchall("SELECT * FROM monitors WHERE kind = 'container' AND node_id = ?", [node["id"]]):
            target = row.get("target") or {}
            if target.get("name") == cid and target.get("ep", "local") == ep:
                panel.db.update("monitors", row["id"], status="paused", last_message=t("uptime.msg.stopped"))
                active = alerts._active(panel).get(("monitor_down", "monitor", row["id"]))
                if active:
                    await alerts.resolve(panel, active, t("uptime.msg.stopped"))

        for app in panel.db.fetchall("SELECT * FROM apps WHERE node_id = ?", [node["id"]]):
            if cid in (app["slug"], f"app-{app['slug']}") or cid == app.get("name"):
                await sleep.container_action(panel, app, action)
                panel.db.update("apps", app["id"], status="stopped" if action in ("stop", "kill") else "paused")
                monitor = uptime.monitor_for(panel, "app", app["id"])
                if monitor:
                    panel.db.update("monitors", monitor["id"], status="paused", last_message=t("uptime.msg.stopped"))
                    active = alerts._active(panel).get(("monitor_down", "monitor", monitor["id"]))
                    if active:
                        await alerts.resolve(panel, active, t("uptime.msg.stopped"))
    elif action in ("start", "unpause"):
        from ..services import uptime

        for row in panel.db.fetchall("SELECT * FROM monitors WHERE kind = 'container' AND node_id = ?", [node["id"]]):
            target = row.get("target") or {}
            if target.get("name") == cid and target.get("ep", "local") == ep and row.get("status") == "paused":
                panel.db.update("monitors", row["id"], status="unknown")
        for app in panel.db.fetchall("SELECT * FROM apps WHERE node_id = ?", [node["id"]]):
            if cid in (app["slug"], f"app-{app['slug']}") or cid == app.get("name"):
                await sleep.container_action(panel, app, action)
                panel.db.update("apps", app["id"], status="running")
                monitor = uptime.monitor_for(panel, "app", app["id"])
                if monitor and monitor.get("status") == "paused":
                    panel.db.update("monitors", monitor["id"], status="unknown")

    return toast(t("msg.container_" + action) if action in known else action, extra={"containers-changed": True})


@router.post("/nodes/{node_id}/containers/{cid}/reattach")
async def container_reattach(request: Request, cid: str, node: dict = Depends(node_or_404), panel: Panel = Depends(get_panel),
                             user: dict = Depends(require(Permission.ALLOW_MODIFY_DOCKERS))):  # fmt: skip
    """„Napraw” przy kontenerze odciętym od sieci: węzeł restartuje go albo odtwarza w sieci nowego właściciela."""
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", cid):
        raise HTTPException(404, cid)
    from ..services import netfix

    _client(panel, node)  # węzeł bez połączenia: komunikat od razu, nie dopiero w zadaniu
    return redirect(request, f"/jobs/{netfix.start(panel, node, cid).id}")


@router.post("/nodes/{node_id}/containers/{cid}/remove")
async def container_remove(request: Request, cid: str, volumes: str = Form(""), node: dict = Depends(node_or_404), ep: str = Depends(ep_param),
                           panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_DELETE_DOCKERS))):  # fmt: skip
    await _client(panel, node).delete(_p(f"/api/containers/{cid}", ep), params={"force": "true", "volumes": "true" if volumes else "false"})
    return redirect(request, f"/nodes/{node['id']}/containers{_q(ep)}", t("msg.container_removed"))


@router.get("/nodes/{node_id}/containers/new")
def container_new(request: Request, node: dict = Depends(node_or_404), ep: str = Depends(ep_param), user: dict = Depends(require(Permission.ALLOW_MODIFY_DOCKERS))):
    return render(request, "nodes/container_new.html", title=t("containers.new"), node=node, tab="containers")


@router.post("/nodes/{node_id}/containers/new")
async def container_create(request: Request, node: dict = Depends(node_or_404), ep: str = Depends(ep_param), panel: Panel = Depends(get_panel),
                           user: dict = Depends(require(Permission.ALLOW_MODIFY_DOCKERS))):  # fmt: skip
    form = await request.form()
    try:
        spec = ContainerSpec(
            name=str(form.get("name", "")).strip(),
            image=str(form.get("image", "")).strip(),
            command=str(form.get("command", "")).split() or None,
            env=_kv_lines(str(form.get("env", ""))),
            ports=[PortMap(host=int(h) if h else None, container=int(c)) for h, c in _pairs(str(form.get("ports", "")))],
            volumes=[VolumeMount(source=s, target=t) for s, t in _pairs(str(form.get("volumes", "")))],
            restart=str(form.get("restart", "unless-stopped")),
            memory_mb=int(form["memory_mb"]) if form.get("memory_mb") else None,
            network=str(form.get("network") or "deployra"),
        )
    except (ValidationError, ValueError) as exc:
        return toast(_errors(exc) if isinstance(exc, ValidationError) else str(exc), "err", status=400)

    from deployra_common import hostaccess

    if denied := host_access_denied(user, hostaccess.spec_problems(spec.volumes, spec.network)):
        return denied

    # Sprawdzenie kolizji portów hosta
    host_ports = [p.host for p in spec.ports if p.host is not None]
    if host_ports:
        try:
            ports_resp = await _client(panel, node).get("/api/ports")
            occupied = ports_resp.get("ports", [])
            for hp in host_ports:
                conflict = next((u for u in occupied if u.get("port") == hp), None)
                if conflict:
                    owner = conflict.get("owner", "system")
                    return toast(t("msg.port_collision", port=hp, owner=owner), "err", status=409)
        except Exception:
            pass

    job = relay_job(panel, node, t("jobs.title_container", name=spec.name, node=node["name"]), "POST", _p("/api/containers", ep), spec.model_dump(mode="json"))
    return redirect(request, f"/jobs/{job.id}")


@router.get("/nodes/{node_id}/containers/{cid}")
async def container(request: Request, cid: str, node: dict = Depends(node_or_404), ep: str = Depends(ep_param), panel: Panel = Depends(get_panel),
                    user: dict = Depends(require(Permission.ALLOW_SEEKING_CONTAINER))):  # fmt: skip
    try:
        info = await _client(panel, node).get(_p(f"/api/containers/{cid}", ep))
    except RemoteError as exc:
        if exc.status == 404:
            # Fuzzy match: maybe cid was app-slug or a short id or compose service
            try:
                all_c = await _client(panel, node).get(_p("/api/containers", ep))
                slug = cid[4:] if cid.startswith("app-") else cid
                match = next((c for c in (all_c or []) if c.get("id", "").startswith(cid) or c.get("name") == cid or c.get("app") == slug or c.get("name") == f"app-{slug}" or slug in (c.get("name") or "")), None)
                if match:
                    target_id = match.get("id") or match.get("Id") or match.get("name")
                    return redirect(request, f"/nodes/{node['id']}/containers/{target_id}{_q(ep)}")
            except Exception:
                pass
            return render(request, "error.html", status_code=404, title=t("containers.not_found"),
                          message=t("containers.not_found_text", name=cid, node=node["name"]), icon="box-seam")
        raise
    name = info.get("Name", "").lstrip("/")
    cfg = info.get("Config") or {}
    env = cfg.get("Env") or []
    ports = []
    for p in (cfg.get("ExposedPorts") or {}).keys():
        try:
            ports.append({"container": int(p.split("/")[0])})
        except (ValueError, IndexError):
            pass
    for p in ((info.get("NetworkSettings") or {}).get("Ports") or {}).keys():
        try:
            ports.append({"container": int(p.split("/")[0])})
        except (ValueError, IndexError):
            pass
    profile = container_profiles.detect_profile(cfg.get("Image", ""), env, ports)
    initial_logs = ""
    if not (info.get("State") or {}).get("Running"):  # działający dostaje logi strumieniem (SSE z ogonem)
        try:
            logs_res = await _client(panel, node).get(_p(f"/api/containers/{cid}/logs", ep), params={"tail": 300})
            initial_logs = "\n".join(logs_res.get("lines", []))
        except Exception:
            pass

    connected_sites = []
    host_ports = []
    ports_map = (info.get("NetworkSettings") or {}).get("Ports") or {}
    for port_str, bindings in ports_map.items():
        if bindings:
            for b in bindings:
                if b.get("HostPort") and str(b["HostPort"]).isdigit():
                    host_ports.append(int(b["HostPort"]))
        else:
            try:
                host_ports.append(int(port_str.split("/")[0]))
            except (ValueError, IndexError):
                pass

    if host_ports:
        for s in panel.db.all("sites"):
            tg = s.get("target") or {}
            tg_node = tg.get("node_id") if tg.get("type") == "node" else tg.get("via_node")
            try:
                if tg_node == node["id"] and int(tg.get("port") or 0) in host_ports:
                    connected_sites.append(s)
            except (ValueError, TypeError):
                pass

    web_port = None
    common_web = [80, 8080, 3000, 8000, 5000, 9000, 8096, 8123, 8006, 443]
    for cp in common_web:
        if cp in host_ports:
            web_port = cp
            break
    if web_port is None and host_ports:
        web_port = host_ports[0]

    return render(request, "nodes/container.html", title=name, node=node, tab="containers", c=info, name=name,
                  profile=profile, initial_logs=initial_logs, raw=json.dumps(info, indent=2, ensure_ascii=False), ep=ep,
                  connected_sites=connected_sites, web_port=web_port,
                  own_app=((info.get("Config") or {}).get("Labels") or {}).get("com.docker.compose.project") in app_slugs(panel, node["id"]))  # fmt: skip


async def quick_action(request: Request, panel: Panel, node: dict, cid: str, ep: str, action_id: str) -> Response:
    """Szybka akcja profilu (np. VACUUM, df -h) — wspólna dla kontenera i aplikacji; pełny wynik w ramce pod przyciskami."""
    res = await _client(panel, node).post(_p(f"/api/containers/{cid}/action/quick/{action_id}", ep))
    output = (res or {}).get("output", "")
    code = (res or {}).get("exit_code", 0)
    label = str((await request.form()).get("label") or action_id)[:80]
    response = render(request, "partials/quick_output.html", label=label, code=code, output=output.rstrip())
    if code != 0:
        response.headers.update(toast_headers(t("containers.quick_failed", code=code, output=output.strip()[:120]), "err"))
    return response


async def _dump(panel: Panel, node: dict, cid: str, ep: str) -> tuple[bytes, str]:
    res = await _client(panel, node).request("GET", _p(f"/api/containers/{cid}/action/quick/dump_sql", ep), timeout=300)
    name = res.headers.get("content-disposition", "").split("filename=")[-1].strip('"') or f"dump_{cid[:12]}.sql.gz"
    return res.content, name


async def dump_download(panel: Panel, node: dict, cid: str, ep: str) -> Response:
    content, name = await _dump(panel, node, cid, ep)
    return Response(content=content, media_type="application/gzip", headers={"Content-Disposition": f'attachment; filename="{name}"'})


async def dump_to_storage(panel: Panel, node: dict, cid: str, ep: str) -> Response:
    from ..services import backup_storage

    driver = backup_storage.get_driver(panel)
    if not driver:
        return toast(t("containers.no_backup_storage"), "err")
    try:
        content, name = await _dump(panel, node, cid, ep)
    except RemoteError as exc:
        return toast(t("containers.dump_failed", error=str(exc.detail)[:100]), "err")
    await asyncio.to_thread(driver.put, f"database/{node['name']}/{name}", content)  # put tworzy podkatalogi
    return toast(t("containers.dump_saved", name=name))


@router.post("/nodes/{node_id}/containers/{cid}/action/quick/{action_id}")
async def container_quick_action(request: Request, cid: str, action_id: str, node: dict = Depends(node_or_404), ep: str = Depends(ep_param),
                                 panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_MODIFY_DOCKERS))):  # fmt: skip
    return await quick_action(request, panel, node, cid, ep, action_id)


@router.get("/nodes/{node_id}/containers/{cid}/dump")
async def container_dump_download(cid: str, node: dict = Depends(node_or_404), ep: str = Depends(ep_param),
                                  panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_MODIFY_DOCKERS))):  # fmt: skip
    return await dump_download(panel, node, cid, ep)


@router.post("/nodes/{node_id}/containers/{cid}/backup-dump")
async def container_backup_to_storage(cid: str, node: dict = Depends(node_or_404), ep: str = Depends(ep_param),
                                      panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_MODIFY_DOCKERS))):  # fmt: skip
    return await dump_to_storage(panel, node, cid, ep)


@router.get("/nodes/{node_id}/containers/{cid}/logs/stream", response_class=EventSourceResponse)
async def logs_stream(cid: str, tail: int = 300, node: dict = Depends(node_or_404), ep: str = Depends(ep_param), panel: Panel = Depends(get_panel),
                      user: dict = Depends(require(Permission.ALLOW_SEEKING_CONTAINER))):  # fmt: skip
    client = _client(panel, node)
    try:
        async with client.stream("GET", _p(f"/api/containers/{cid}/logs/stream", ep), params={"tail": tail}) as response:
            async for event, data in relay.iter_sse(response):
                if event == "line":
                    yield ServerSentEvent(raw_data=line_html(data), event="line")
    except RemoteError as exc:
        err_msg = line_html("⚠️ " + t("containers.logs_stream_failed", error=exc.detail))
        yield ServerSentEvent(raw_data=err_msg, event="line")
    except (httpx.HTTPError, asyncio.TimeoutError):
        err_msg = line_html("⚠️ " + t("containers.node_silent", node=node["name"]))
        yield ServerSentEvent(raw_data=err_msg, event="line")
    except Exception as exc:
        err_msg = line_html("⚠️ " + t("containers.logs_stream_failed", error=exc))
        yield ServerSentEvent(raw_data=err_msg, event="line")


@router.get("/nodes/{node_id}/containers/{cid}/stats/stream", response_class=EventSourceResponse)
async def stats_stream(cid: str, node: dict = Depends(node_or_404), ep: str = Depends(ep_param), panel: Panel = Depends(get_panel),
                       user: dict = Depends(require(Permission.ALLOW_SEEKING_CONTAINER))):  # fmt: skip
    client = _client(panel, node)
    template = templates.get_template("partials/container_stats.html")
    try:
        async with client.stream("GET", _p(f"/api/containers/{cid}/stats/stream", ep)) as response:
            async for event, data in relay.iter_sse(response):
                if event == "stats":
                    yield ServerSentEvent(raw_data=" ".join(template.render(s=json.loads(data)).split()), event="stats")
    except (RemoteError, httpx.HTTPError, asyncio.TimeoutError, Exception):
        pass


# --- obrazy -------------------------------------------------------------------------------


@router.get("/nodes/{node_id}/images")
async def images(request: Request, node: dict = Depends(node_or_404), ep: str = Depends(ep_param), panel: Panel = Depends(get_panel)):
    items = await _client(panel, node).get(_p("/api/images", ep))
    return render(request, "nodes/images.html", title=f"{node['name']} · {t('nodes.tab_images').lower()}", node=node, tab="images", items=items,
                  care=disk_care.settings(node), cleans=disk_care.node_since(node, disk_care.SINCE), used=(resources.recent(node["id"]).get("host") or {}).get("disk"))  # fmt: skip


@router.post("/nodes/{node_id}/images/pull")
async def image_pull(request: Request, image: str = Form(...), node: dict = Depends(node_or_404), ep: str = Depends(ep_param), panel: Panel = Depends(get_panel),
                     user: dict = Depends(require(Permission.ALLOW_PULL_IMAGES))):  # fmt: skip
    from ..services import registries

    image_name = image.strip()
    auth = registries.auth_for_image(panel, image_name)
    body: dict[str, Any] = {"image": image_name}
    if auth:
        body["auth"] = auth
    job = relay_job(panel, node, t("jobs.title_pull", image=image_name, node=node["name"]), "POST", _p("/api/images/pull", ep), body)
    return redirect(request, f"/jobs/{job.id}")


@router.post("/nodes/{node_id}/images/remove")
async def image_remove(request: Request, image_id: str = Form(...), node: dict = Depends(node_or_404), ep: str = Depends(ep_param), panel: Panel = Depends(get_panel),
                       user: dict = Depends(require(Permission.ALLOW_DELETE_DOCKERS))):  # fmt: skip
    await _client(panel, node).delete(_p(f"/api/images/{image_id}", ep), params={"force": "false"})
    return redirect(request, f"/nodes/{node['id']}/images{_q(ep)}", t("msg.image_removed"))


@router.post("/nodes/{node_id}/images/prune")
async def image_prune(request: Request, all: str = Form(""), node: dict = Depends(node_or_404), ep: str = Depends(ep_param), panel: Panel = Depends(get_panel),
                      user: dict = Depends(require(Permission.ALLOW_DELETE_DOCKERS))):  # fmt: skip
    result = await _client(panel, node).post(_p("/api/images/prune", ep), json={"all": bool(all)}, timeout=300.0)
    from ..web import human_bytes

    return redirect(request, f"/nodes/{node['id']}/images{_q(ep)}", f"Odzyskano {human_bytes(result.get('SpaceReclaimed', 0))}")


# --- wolumeny i sieci ---------------------------------------------------------------------


@router.get("/nodes/{node_id}/volumes")
async def volumes(request: Request, node: dict = Depends(node_or_404), ep: str = Depends(ep_param), panel: Panel = Depends(get_panel)):
    items = await _client(panel, node).get(_p("/api/volumes", ep))
    return render(request, "nodes/volumes.html", title=f"{node['name']} · {t('nodes.tab_volumes').lower()}", node=node, tab="volumes", items=items)


@router.post("/nodes/{node_id}/volumes")
async def volume_create(request: Request, name: str = Form(...), driver: str = Form("local"), node: dict = Depends(node_or_404), ep: str = Depends(ep_param),
                        panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_CREATING_VOLUMES))):  # fmt: skip
    spec = VolumeSpec(name=name.strip(), driver=driver.strip() or "local")
    await _client(panel, node).post(_p("/api/volumes", ep), json=spec.model_dump())
    return redirect(request, f"/nodes/{node['id']}/volumes{_q(ep)}", t("msg.volume_created", name=spec.name))


@router.post("/nodes/{node_id}/volumes/remove")
async def volume_remove(request: Request, name: str = Form(...), node: dict = Depends(node_or_404), ep: str = Depends(ep_param), panel: Panel = Depends(get_panel),
                        user: dict = Depends(require(Permission.ALLOW_DELETING_VOLUMES))):  # fmt: skip
    await _client(panel, node).delete(_p(f"/api/volumes/{name}", ep))
    return redirect(request, f"/nodes/{node['id']}/volumes{_q(ep)}", t("msg.volume_removed", name=name))


@router.get("/nodes/{node_id}/networks")
async def networks(request: Request, node: dict = Depends(node_or_404), ep: str = Depends(ep_param), panel: Panel = Depends(get_panel)):
    items = await _client(panel, node).get(_p("/api/networks", ep))
    return render(request, "nodes/networks.html", title=f"{node['name']} · {t('nodes.tab_networks').lower()}", node=node, tab="networks", items=items)


@router.post("/nodes/{node_id}/networks")
async def network_create(request: Request, name: str = Form(...), driver: str = Form("bridge"), subnet: str = Form(""),
                         gateway: str = Form(""), internal: str = Form(""), node: dict = Depends(node_or_404), ep: str = Depends(ep_param),
                         panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_CREATING_NETWORKS))):  # fmt: skip
    try:
        spec = NetworkSpec(name=name.strip(), driver=driver.strip() or "bridge", subnet=subnet.strip() or None,
                           gateway=gateway.strip() or None, internal=bool(internal))  # fmt: skip
    except ValidationError as exc:
        return toast(_errors(exc), "err", status=400)
    await _client(panel, node).post(_p("/api/networks", ep), json=spec.model_dump())
    return redirect(request, f"/nodes/{node['id']}/networks{_q(ep)}", t("msg.network_created", name=spec.name))


@router.post("/nodes/{node_id}/networks/remove")
async def network_remove(request: Request, network_id: str = Form(...), node: dict = Depends(node_or_404), ep: str = Depends(ep_param), panel: Panel = Depends(get_panel),
                         user: dict = Depends(require(Permission.ALLOW_DELETING_NETWORKS))):  # fmt: skip
    await _client(panel, node).delete(_p(f"/api/networks/{network_id}", ep))
    return redirect(request, f"/nodes/{node['id']}/networks{_q(ep)}", t("msg.network_removed"))


# --- stacki --------------------------------------------------------------------------------


@router.get("/nodes/{node_id}/stacks")
async def stacks(request: Request, node: dict = Depends(node_or_404), ep: str = Depends(ep_param), panel: Panel = Depends(get_panel)):
    items = await _client(panel, node).get(_p("/api/stacks", ep))
    apps = app_slugs(panel, node["id"])
    return render(request, "nodes/stacks.html", title=f"{node['name']} · {t('stacks.crumb')}", node=node, tab="stacks", items=items, apps=apps)


@router.get("/nodes/{node_id}/stacks/new")
def stack_new(request: Request, node: dict = Depends(node_or_404), ep: str = Depends(ep_param),
              user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT))):  # fmt: skip
    sample = "services:\n  web:\n    image: nginx:alpine\n    restart: unless-stopped\n    ports:\n      - \"20080:80\"\n"
    return render(request, "nodes/stack_edit.html", title=t("stacks.new"), node=node, tab="stacks", stack={"name": "", "compose": sample, "env": {}}, new=True,
                  files_since=None if stack_files.supported(node) else stack_files.since_text())


@router.get("/nodes/{node_id}/stacks/{name}")
async def stack_edit(request: Request, name: str, node: dict = Depends(node_or_404), ep: str = Depends(ep_param), panel: Panel = Depends(get_panel),
                     user: dict = Depends(require_any(Permission.ALLOW_DEPLOYMENT, Permission.ALLOW_MODIFY_DOCKERS))):  # compose i .env = hasła
    stack = await _client(panel, node).get(_p(f"/api/stacks/{name}", ep))
    return render(request, "nodes/stack_edit.html", title=f"Stack {name}", node=node, tab="stacks", stack=stack, new=False,
                  files_since=None if stack_files.supported(node) else stack_files.since_text(),
                  stack_dir_files=await stack_files.listing(panel, node, name, ep))


@router.post("/nodes/{node_id}/stacks/save")
async def stack_save(request: Request, name: str = Form(...), compose: str = Form(...), env: str = Form(""), pull: str = Form(""),
                     node: dict = Depends(node_or_404), ep: str = Depends(ep_param), panel: Panel = Depends(get_panel),
                     user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT))):  # fmt: skip
    name = name.strip().lower()
    try:
        spec = StackSpec(compose=compose.replace("\r\n", "\n"), env=_kv_lines(env))
    except (ValidationError, ValueError) as exc:
        return toast(_errors(exc) if isinstance(exc, ValidationError) else str(exc), "err", status=400)

    from deployra_common import hostaccess

    if denied := host_access_denied(user, hostaccess.compose_problems(spec.compose, spec.env)):
        return denied

    # Sprawdzenie kolizji portów hosta w compose
    compose_ports = extract_compose_host_ports(compose)
    if compose_ports:
        try:
            ports_resp = await _client(panel, node).get("/api/ports")
            occupied = ports_resp.get("ports", [])
            for hp in compose_ports:
                conflict = next(
                    (u for u in occupied if u.get("port") == hp and not (
                        u.get("owner", "").startswith(f"{name}_") or
                        u.get("owner", "").startswith(f"{name}-") or
                        u.get("owner") == name
                    )),
                    None,
                )
                if conflict:
                    owner = conflict.get("owner", "system")
                    return toast(t("msg.port_collision_compose", port=hp, owner=owner), "err", status=409)
        except Exception:
            pass

    try:  # pliki przed wdrożeniem: `build: .` i `./conf` muszą już leżeć na węźle
        await stack_files.send(panel, node, name, stack_files.chosen(await request.form()), spec.compose, ep)
    except ValueError as exc:
        return toast(str(exc), "err", status=400)
    except RemoteError as exc:
        return toast(str(exc.detail), "err", status=400)

    job = relay_job(panel, node, t("jobs.title_stack", name=name, node=node["name"]), "PUT", _p(f"/api/stacks/{name}?pull={'true' if pull else 'false'}", ep),
                    spec.model_dump())  # fmt: skip
    return redirect(request, f"/jobs/{job.id}")


@router.post("/nodes/{node_id}/stacks/{name}/{verb}")
async def stack_action(request: Request, name: str, verb: str, node: dict = Depends(node_or_404), ep: str = Depends(ep_param), panel: Panel = Depends(get_panel),
                       user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT))):  # fmt: skip
    if verb == "remove":
        if not has_perm(user, Permission.ALLOW_DEPLOYMENT_DELETE):
            return toast(t("msg.no_perm_delete"), "err", status=403)
        job = relay_job(panel, node, t("jobs.title_stack_remove", name=name), "DELETE", _p(f"/api/stacks/{name}", ep))
    else:
        job = relay_job(panel, node, f"Stack {name}: {verb}", "POST", _p(f"/api/stacks/{name}/{verb}", ep))
    return redirect(request, f"/jobs/{job.id}")


# --- SFTP ---------------------------------------------------------------------------------


@router.get("/nodes/{node_id}/sftp")
async def sftp(request: Request, node: dict = Depends(node_or_404), ep: str = Depends(ep_param), panel: Panel = Depends(get_panel),
               user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT_MODIFICATIONS))):  # fmt: skip
    data = await _client(panel, node).get(_p("/api/sftp", ep))
    apps = panel.db.fetchall("SELECT slug, name FROM apps WHERE node_id = ? AND kind IN ('static', 'git', 'runtime') ORDER BY slug", [node["id"]])
    return render(request, "nodes/sftp.html", title=f"{node['name']} · SFTP", node=node, tab="sftp", data=data, apps=apps,
                  addr=sftp_access.address(panel, node, data["port"]) if ep == "local" else None)


@router.post("/nodes/{node_id}/sftp")
async def sftp_save(request: Request, username: str = Form(...), slug: str = Form(...), password: str = Form(""), keys: str = Form(""),
                    node: dict = Depends(node_or_404), ep: str = Depends(ep_param), panel: Panel = Depends(get_panel),
                    user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT_MODIFICATIONS))):  # fmt: skip
    body = {"slug": slug, "password": password or None, "keys": [k.strip() for k in keys.splitlines() if k.strip()] or None}
    await _client(panel, node).put(_p(f"/api/sftp/{username.strip().lower()}", ep), json=body)
    sftp_access.forget(panel)
    return redirect(request, f"/nodes/{node['id']}/sftp{_q(ep)}", t("msg.sftp_saved", name=username))


@router.post("/nodes/{node_id}/sftp/{username}/delete")
async def sftp_delete(request: Request, username: str, node: dict = Depends(node_or_404), ep: str = Depends(ep_param), panel: Panel = Depends(get_panel),
                      user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT_MODIFICATIONS))):  # fmt: skip
    await _client(panel, node).delete(_p(f"/api/sftp/{username}", ep))
    sftp_access.forget(panel)
    return redirect(request, f"/nodes/{node['id']}/sftp{_q(ep)}", t("msg.sftp_deleted", name=username))


@router.post("/nodes/{node_id}/sftp/port")
async def sftp_port_save(request: Request, port: int = Form(...), redirect_url: str = Form(None), node: dict = Depends(node_or_404), ep: str = Depends(ep_param), panel: Panel = Depends(get_panel),
                         user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT_MODIFICATIONS))):  # fmt: skip
    if not (1 <= port <= 65535):
        raise HTTPException(400, t("containers.bad_port"))
    try:
        ports_resp = await _client(panel, node).get("/api/ports")
        occupied = ports_resp.get("ports", [])
        conflict = next((u for u in occupied if u.get("port") == port and u.get("owner") != "SFTP"), None)
        if conflict:
            owner = conflict.get("owner", "system")
            return toast(t("msg.port_collision", port=port, owner=owner), "err", status=409)
    except Exception:
        pass
    await _client(panel, node).post(_p("/api/sftp/config", ep), json={"port": port})
    sftp_access.forget(panel)
    target = redirect_url or f"/nodes/{node['id']}/sftp{_q(ep)}"
    return redirect(request, target, t("msg.sftp_port_saved", port=port))


@router.post("/nodes/{node_id}/wg/port")
async def wg_port_save(request: Request, port: int = Form(...), redirect_url: str = Form(None), node: dict = Depends(node_or_404), ep: str = Depends(ep_param), panel: Panel = Depends(get_panel),
                       user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT_MODIFICATIONS))):  # fmt: skip
    if not (1 <= port <= 65535):
        raise HTTPException(400, t("containers.bad_port"))
    try:
        await _client(panel, node).post(_p("/api/wg/config", ep), json={"port": port})
    except Exception:
        pass
    gw = panel.gateway()
    if gw:
        panel.db.update("gateway", gw["id"], wg_port=port)
    target = redirect_url or f"/nodes/{node['id']}/ports"
    return redirect(request, target, f"Zmieniono port WireGuard na {port}")


# --- ustawienia węzła ------------------------------------------------------------------------


@router.get("/nodes/{node_id}/settings")
def node_settings(request: Request, node: dict = Depends(node_or_404), ep: str = Depends(ep_param), panel: Panel = Depends(get_panel),
                  user: dict = Depends(require_any(Permission.ALLOW_MODIFY_DOCKERS, Permission.ALLOW_SETTINGS, Permission.ALLOW_TUNNEL, Permission.ALLOW_NODE_SSH))):  # fmt: skip
    return render(request, "nodes/settings.html", title=f"{node['name']} · {t('nav.settings').lower()}", node=node, tab="settings", gateways=panel.gateways(),
                  ram=ram_balance.table(panel, node))  # fmt: skip


# --- pomocnicze -------------------------------------------------------------------------------


def has_perm(user: dict, perm: Permission) -> bool:
    from ..permissions import has

    return has(user, perm)


def _kv_lines(text: str) -> dict[str, str]:
    out = {}
    for line in text.replace("\r\n", "\n").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if not sep:
            raise ValueError(t("msg.bad_env", line=line))
        out[key.strip()] = value.strip()
    return out


def _pairs(text: str) -> list[tuple[str, str]]:
    """Linie „a:b” (porty host:kontener, wolumeny źródło:cel)."""
    out = []
    for line in text.replace("\r\n", "\n").splitlines():
        line = line.strip()
        if not line:
            continue
        left, sep, right = line.rpartition(":")
        if not sep:
            left, right = "", line
        out.append((left.strip(), right.strip()))
    return out


def extract_compose_host_ports(compose_text: str) -> list[int]:
    """Wyciąga porty hosta zdefiniowane w docker-compose."""
    try:
        import yaml
        data = yaml.safe_load(compose_text)
        if not isinstance(data, dict):
            return []
        services = data.get("services")
        if not isinstance(services, dict):
            return []
        host_ports: list[int] = []
        for svc in services.values():
            if not isinstance(svc, dict):
                continue
            ports = svc.get("ports") or []
            for p in ports:
                if isinstance(p, dict):
                    pub = p.get("published")
                    if pub and str(pub).isdigit():
                        host_ports.append(int(pub))
                elif isinstance(p, str):
                    p = p.split("/")[0]
                    parts = p.split(":")
                    if len(parts) >= 2:
                        host_p = parts[-2]
                        if host_p.isdigit():
                            host_ports.append(int(host_p))
        return host_ports
    except Exception:
        return []


# --- Menedżer plików kontenera ------------------------------------------------


# Menedżer plików pod innym adresem (np. /servers/{id}/files dla konta z przypisanym serwerem): baza adresów i przypisanie
FILES_VIEW: contextvars.ContextVar[dict | None] = contextvars.ContextVar("files_view", default=None)


def files_base(node_id: int, cid: str) -> str:
    view = FILES_VIEW.get()
    return view["base"] if view else f"/nodes/{node_id}/containers/{cid}/files"


def files_url(node_id: int, cid: str, path: str, ep: str, action: str = "") -> str:
    """Adres menedżera plików z poprawnie zakodowaną ścieżką i endpointem."""
    from urllib.parse import urlencode

    query = {"path": path or "/"}
    if ep != "local" and not FILES_VIEW.get():
        query["ep"] = ep
    return f"{files_base(node_id, cid)}{action}?{urlencode(query)}"


SYSTEM_MOUNTS = ("/var/run/docker.sock", "/run/docker.sock", "/etc/localtime", "/etc/timezone", "/etc/hosts", "/etc/hostname", "/etc/resolv.conf")


def start_path(info: dict) -> str:
    """Gdzie otworzyć pliki kontenera: folder z danymi aplikacji (podpięty folder albo katalog roboczy), a nie cały system plików."""
    workdir = ((info.get("Config") or {}).get("WorkingDir") or "").rstrip("/")
    mounts = [m["Destination"].rstrip("/") for m in info.get("Mounts") or []
              if m.get("Destination") and m["Destination"] not in SYSTEM_MOUNTS and not m["Destination"].startswith(("/proc", "/sys", "/dev"))
              and not re.search(r"\.[A-Za-z0-9]{1,5}$", m["Destination"])]  # fmt: skip  — pojedyncze pliki (np. /app/config.yml) pomijamy
    for mount in mounts:  # katalog roboczy w podpiętym folderze albo folder z danymi w katalogu roboczym — pokaż katalog roboczy
        if workdir and (workdir == mount or workdir.startswith(mount + "/") or mount.startswith(workdir + "/")):
            return workdir
    if mounts:
        return sorted(mounts, key=lambda m: (m.count("/"), m))[0]
    return workdir or "/"


def _parent(path: str) -> str | None:
    if path in ("", "/"):
        return None
    return path.rstrip("/").rpartition("/")[0] or "/"


@router.get("/nodes/{node_id}/containers/{cid}/files")
async def container_files(request: Request, cid: str, path: str | None = None, node: dict = Depends(node_or_404), ep: str = Depends(ep_param),
                          panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_CONTAINER_FILES))):  # fmt: skip
    client = _client(panel, node)
    try:
        info = await client.get(_p(f"/api/containers/{cid}", ep))
    except RemoteError as exc:
        if exc.status == 404:
            try:
                all_c = await client.get(_p("/api/containers", ep))
                slug = cid[4:] if cid.startswith("app-") else cid
                match = next((c for c in (all_c or []) if c.get("id", "").startswith(cid) or c.get("name") == cid or c.get("app") == slug or c.get("name") == f"app-{slug}"), None)
                if match:
                    return redirect(request, files_url(node["id"], match["id"], path or "/", ep))
            except Exception:  # noqa: BLE001 — zostaje zwykłe 404
                pass
            return render(request, "error.html", status_code=404, title=t("containers.not_found"),
                          message=t("containers.not_found_text", name=cid, node=node["name"]), icon="box-seam")  # fmt: skip
        raise
    c_name = info.get("Name", "").lstrip("/") or cid[:12]
    path = path or start_path(info)  # bez ?path= — od razu do plików aplikacji
    try:
        data = await client.get(_p(f"/api/containers/{cid}/files", ep), params={"path": path})
    except RemoteError as exc:
        data = {"path": path, "items": [], "error": exc.detail}
    except (httpx.HTTPError, asyncio.TimeoutError):
        data = {"path": path, "items": [], "error": t("containers.node_silent", node=node["name"])}

    cur = data.get("path") or path or "/"
    url = lambda target: files_url(node["id"], cid, target, ep)  # noqa: E731
    crumbs, acc = [], ""
    for part in [x for x in cur.strip("/").split("/") if x]:
        acc += "/" + part
        crumbs.append({"name": part, "url": url(acc)})
    items = [{**item, "url": url(item["path"]) if item.get("is_dir") else None,
              "download": files_url(node["id"], cid, item["path"], ep, "/download")}  # folder pobiera się jako ZIP
             for item in data.get("items") or []]  # fmt: skip
    mounts = [{**m, "url": url(m["destination"])} for m in data.get("mounts") or []]
    parent = _parent(cur)
    ctx = {
        "node": node, "cid": cid, "c_name": c_name, "ep": ep, "epa": _q(ep), "cur_path": cur, "crumbs": crumbs, "items": items,
        "error": data.get("error"), "mounts": mounts, "mode": data.get("mode", "container"), "running": data.get("running", True),
        "can_modify": data.get("can_modify", True), "partial": bool(data.get("partial")),  # starszy węzeł tych pól nie zna
        "self_url": url(cur), "root_url": url("/"), "parent_url": url(parent) if parent else None,
        "fbase": files_base(node["id"], cid), "server": (FILES_VIEW.get() or {}).get("server"),
        "can_write": bool(FILES_VIEW.get()) or has(user, Permission.ALLOW_CONTAINER_FILES_WRITE),
    }  # fmt: skip
    partial = request.headers.get("HX-Target") == "files-browser" and not request.headers.get("HX-History-Restore-Request")
    if partial:
        return render(request, "nodes/_container_files_table.html", **ctx)
    return render(request, "nodes/container_files.html", title=f"{t('containers.files')}: {c_name}", tab="containers", **ctx)


@router.get("/nodes/{node_id}/containers/{cid}/editor")
async def container_visual_editor(
    request: Request,
    node_id: int,
    cid: str,
    path: str | None = None,
    node: dict = Depends(node_or_404),
    ep: str = Depends(ep_param),
    panel: Panel = Depends(get_panel),
    user: dict = Depends(require(Permission.ALLOW_CONTAINER_FILES)),
):
    from ..services.web_detector import detect_web_file

    client = _client(panel, node)
    try:
        info = await client.get(_p(f"/api/containers/{cid}", ep))
    except RemoteError as exc:
        if exc.status == 404:
            try:
                all_c = await client.get(_p("/api/containers", ep))
                slug = cid[4:] if cid.startswith("app-") else cid
                match = next((c for c in (all_c or []) if c.get("id", "").startswith(cid) or c.get("name") == cid or c.get("app") == slug or c.get("name") == f"app-{slug}"), None)
                if match:
                    q_path = f"?path={quote(path)}" if path else ""
                    sep = "&" if q_path else "?"
                    ep_q = f"{sep}ep={ep}" if ep != "local" else ""
                    return redirect(request, f"/nodes/{node['id']}/containers/{match['id']}/editor{q_path}{ep_q}")
            except Exception:
                pass
            return render(request, "error.html", status_code=404, title=t("containers.not_found"),
                          message=t("containers.not_found_text", name=cid, node=node["name"]), icon="box-seam")
        raise

    c_name = info.get("Name", "").lstrip("/") or cid[:12]

    detected = False
    if not path:
        detected_path = await detect_web_file(client, cid, ep)
        if detected_path:
            path = detected_path
            detected = True

    file_content = ""
    file_size = 0
    is_binary = False
    is_truncated = False
    error = None

    if path:
        try:
            file_data = await client.get(_p(f"/api/containers/{cid}/files/read", ep), params={"path": path})
            file_content = file_data.get("content") or ""
            file_size = file_data.get("size") or len(file_content)
            is_binary = bool(file_data.get("is_binary"))
            is_truncated = bool(file_data.get("truncated"))
        except Exception as exc:
            error = getattr(exc, "detail", str(exc))

    cur_dir = "/" + "/".join(part for part in (path or "/").rsplit("/", 1)[0].split("/") if part)
    try:
        dir_listing = await client.get(_p(f"/api/containers/{cid}/files", ep), params={"path": cur_dir or "/"})
        dir_items = (dir_listing or {}).get("items") or []
    except Exception:
        dir_items = []

    slug = c_name[4:] if c_name.startswith("app-") else c_name
    app = panel.db.fetchone("SELECT * FROM apps WHERE slug = ?", [slug])

    preview_url = None
    if app and app.get("domains"):
        first_domain = app["domains"][0]
        preview_url = f"http://{first_domain}"
    ports_map = (info.get("NetworkSettings") or {}).get("Ports") or {}

    ctx = {
        "node": node,
        "cid": cid,
        "c_name": c_name,
        "ep": ep,
        "epa": _q(ep),
        "file_path": path or "",
        "file_content": file_content,
        "file_size": file_size,
        "is_binary": is_binary,
        "is_truncated": is_truncated,
        "error": error,
        "detected": detected,
        "dir_items": dir_items,
        "app": app,
        "ports": ports_map,
        "preview_url": preview_url,
        "can_write": has(user, Permission.ALLOW_CONTAINER_FILES_WRITE),
    }
    return render(request, "nodes/editor.html", title=f"{t('editor.title')}: {path or c_name}", tab="containers", **ctx)


@router.get("/nodes/{node_id}/containers/{cid}/editor/detect")
async def container_editor_detect(
    node_id: int,
    cid: str,
    node: dict = Depends(node_or_404),
    ep: str = Depends(ep_param),
    panel: Panel = Depends(get_panel),
    user: dict = Depends(require(Permission.ALLOW_CONTAINER_FILES)),
):
    from ..services.web_detector import detect_web_file

    client = _client(panel, node)
    path = await detect_web_file(client, cid, ep)
    return {"path": path}


@router.get("/nodes/{node_id}/containers/{cid}/files/read")
async def container_file_read(
    request: Request,
    node_id: int,
    cid: str,
    path: str,
    node: dict = Depends(node_or_404),
    ep: str = Depends(ep_param),
    panel: Panel = Depends(get_panel),
    user: dict = Depends(require(Permission.ALLOW_CONTAINER_FILES)),
):
    client = _client(panel, node)
    try:
        data = await client.get(_p(f"/api/containers/{cid}/files/read", ep), params={"path": path})
        return Response(content=json.dumps(data, ensure_ascii=False), media_type="application/json")
    except Exception as exc:
        raise HTTPException(400, getattr(exc, "detail", str(exc)))


@router.get("/nodes/{node_id}/containers/{cid}/files/download")
async def container_file_download(
    request: Request,
    node_id: int,
    cid: str,
    path: str,
    node: dict = Depends(node_or_404),
    ep: str = Depends(ep_param),
    panel: Panel = Depends(get_panel),
    user: dict = Depends(require(Permission.ALLOW_CONTAINER_FILES)),
):
    res = await _client(panel, node).request("GET", _p(f"/api/containers/{cid}/files/download", ep), params={"path": path}, timeout=300)
    disposition = res.headers.get("content-disposition") or "attachment"
    return Response(content=res.content, media_type=res.headers.get("content-type", "application/octet-stream"),
                    headers={"Content-Disposition": disposition})  # fmt: skip


@router.post("/nodes/{node_id}/containers/{cid}/files/write")
async def container_file_write(
    request: Request,
    node_id: int,
    cid: str,
    node: dict = Depends(node_or_404),
    ep: str = Depends(ep_param),
    panel: Panel = Depends(get_panel),
    user: dict = Depends(require(Permission.ALLOW_CONTAINER_FILES_WRITE)),
):
    ct = request.headers.get("content-type", "")
    is_json = "application/json" in ct
    if is_json:
        try:
            body = await request.json()
        except Exception:
            body = {}
        path = str(body.get("path") or "").strip()
        content = str(body.get("content") or "")
    else:
        form = await request.form()
        path = str(form.get("path") or "").strip()
        content = str(form.get("content") or "")

    if not path:
        if is_json:
            raise HTTPException(400, t("common.required_field"))
        return toast(t("common.required_field"), "err", status=400)

    client = _client(panel, node)
    try:
        await client.post(_p(f"/api/containers/{cid}/files/write", ep), json={"path": path, "content": content})
        if is_json:
            return JSONResponse({"ok": True, "message": t("containers.file_saved")})
        return toast(t("containers.file_saved"))
    except Exception as exc:
        msg = getattr(exc, "detail", str(exc))
        if is_json:
            raise HTTPException(400, msg)
        return toast(msg, "err", status=400)


@router.post("/nodes/{node_id}/containers/{cid}/files/upload")
async def container_file_upload(
    request: Request,
    node_id: int,
    cid: str,
    node: dict = Depends(node_or_404),
    ep: str = Depends(ep_param),
    panel: Panel = Depends(get_panel),
    user: dict = Depends(require(Permission.ALLOW_CONTAINER_FILES_WRITE)),
):
    form = await request.form()
    dir_path = str(form.get("dir_path") or "/").strip()
    files = [f for f in form.getlist("files") if getattr(f, "filename", None)]
    if not files:
        return toast(t("common.required_field"), "err", status=400)
    client = _client(panel, node)
    try:
        if all("/" not in f.filename.replace("\\", "/") and (f.size or 0) <= SINGLE_UPLOAD for f in files):
            # pojedyncze pliki po jednym: węzeł zachowuje właściciela i tryb nadpisywanych, a w pamięci jest naraz jeden plik
            for f in files:
                await client.request("POST", _p(f"/api/containers/{cid}/files/upload", ep), data={"dir_path": dir_path},
                                     files=[("files", (f.filename, await f.read(), f.content_type or "application/octet-stream"))])  # fmt: skip
        else:
            # folder albo duże pliki: archiwum tar na dysku i wysyłka strumieniem (wczytanie całości kończyło się OOM i 502)
            with tempfile.TemporaryDirectory() as tmp:
                archive = Path(tmp) / "upload.tar"
                await asyncio.to_thread(_pack_upload, files, archive)
                await client.upload_file(_p(f"/api/containers/{cid}/files/upload-tar?dir_path={quote(dir_path, safe='/')}", ep),
                                         str(archive), timeout=1800)  # fmt: skip
    except ValueError as exc:
        return toast(str(exc), "err", status=400)
    except RemoteError as exc:
        return toast(str(exc.detail), "err", status=400)
    return redirect(request, files_url(node["id"], cid, dir_path, ep), t("containers.files_uploaded", count=len(files)))


SINGLE_UPLOAD = 16 * 1024 * 1024  # większe pliki idą strumieniem w archiwum


def _pack_upload(files: list[Any], archive: Path) -> None:
    """Wgrywane pliki (z podfolderami z „Wgraj folder”) → archiwum tar na dysku, kawałkami z plików tymczasowych Starlette."""
    import tarfile
    import time

    now, dirs = int(time.time()), set()
    with tarfile.open(archive, "w") as tar:
        for f in files:
            parts = [p for p in f.filename.replace("\\", "/").split("/") if p not in ("", ".")]
            if not parts or ".." in parts:
                raise ValueError(t("containers.upload_bad_name", name=f.filename))
            for depth in range(1, len(parts)):
                folder = "/".join(parts[:depth])
                if folder not in dirs:
                    dirs.add(folder)
                    info = tarfile.TarInfo(folder)
                    info.type, info.mode, info.mtime = tarfile.DIRTYPE, 0o755, now
                    tar.addfile(info)
            fh = f.file
            fh.seek(0, 2)
            info = tarfile.TarInfo("/".join(parts))
            info.size, info.mode, info.mtime = fh.tell(), 0o644, now
            fh.seek(0)
            tar.addfile(info, fh)


@router.post("/nodes/{node_id}/containers/{cid}/files/delete")
async def container_file_delete(
    request: Request,
    node_id: int,
    cid: str,
    node: dict = Depends(node_or_404),
    ep: str = Depends(ep_param),
    panel: Panel = Depends(get_panel),
    user: dict = Depends(require(Permission.ALLOW_CONTAINER_FILES_WRITE)),
):
    form = await request.form()
    path = str(form.get("path") or "").strip()
    dir_path = str(form.get("dir_path") or "/").strip()
    if not path:
        return toast(t("common.required_field"), "err", status=400)

    client = _client(panel, node)
    try:
        await client.delete(_p(f"/api/containers/{cid}/files", ep), params={"path": path})
        return redirect(request, files_url(node["id"], cid, dir_path, ep), t("containers.file_deleted", path=path))
    except Exception as exc:
        return toast(getattr(exc, "detail", str(exc)), "err", status=400)


@router.post("/nodes/{node_id}/containers/{cid}/files/mkdir")
async def container_file_mkdir(
    request: Request,
    node_id: int,
    cid: str,
    node: dict = Depends(node_or_404),
    ep: str = Depends(ep_param),
    panel: Panel = Depends(get_panel),
    user: dict = Depends(require(Permission.ALLOW_CONTAINER_FILES_WRITE)),
):
    form = await request.form()
    name = str(form.get("name") or "").strip()
    dir_path = str(form.get("dir_path") or "/").strip()
    if not name:
        return toast(t("common.required_field"), "err", status=400)

    target_path = f"{dir_path.rstrip('/')}/{name.strip('/')}"
    client = _client(panel, node)
    try:
        await client.post(_p(f"/api/containers/{cid}/files/mkdir", ep), json={"path": target_path})
        return redirect(request, files_url(node["id"], cid, dir_path, ep), t("containers.folder_created"))
    except Exception as exc:
        return toast(getattr(exc, "detail", str(exc)), "err", status=400)


@router.post("/nodes/{node_id}/containers/{cid}/files/rename")
async def container_file_rename(
    request: Request,
    node_id: int,
    cid: str,
    node: dict = Depends(node_or_404),
    ep: str = Depends(ep_param),
    panel: Panel = Depends(get_panel),
    user: dict = Depends(require(Permission.ALLOW_CONTAINER_FILES_WRITE)),
):
    """Nowa nazwa pliku albo folderu w tym samym katalogu (węzeł sprawdza nazwę i nie nadpisuje istniejącego)."""
    form = await request.form()
    path, name = str(form.get("path") or "").strip(), str(form.get("name") or "").strip()
    dir_path = str(form.get("dir_path") or "/").strip()
    if not path or not name:
        return toast(t("common.required_field"), "err", status=400)
    try:
        await _client(panel, node).post(_p(f"/api/containers/{cid}/files/rename", ep), json={"path": path, "name": name})
    except RemoteError as exc:
        return toast(str(exc.detail), "err", status=400)
    except (httpx.HTTPError, LookupError) as exc:
        return toast(str(exc) or type(exc).__name__, "err", status=502)
    return redirect(request, files_url(node["id"], cid, dir_path, ep), t("containers.renamed", name=name))

