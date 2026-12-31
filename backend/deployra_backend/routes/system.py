"""Informacje o węźle, zasoby, parowanie, zadania, RPS."""

from __future__ import annotations

import ipaddress
import platform
import random
import shutil
import socket
import subprocess
import time
from pathlib import Path
from typing import Any

import psutil
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.sse import EventSourceResponse
from loguru import logger
from pydantic import BaseModel, Field

from deployra_common.i18n import tr
from deployra_common.jobs import Job

from .. import NAME, __version__, enroll
from ..context import Context, get_ctx
from ..services import limits, wg_spoke
from . import job_events, job_response, signed

public = APIRouter()
router = APIRouter(prefix="/api", dependencies=[Depends(signed)])


@public.get("/health")
def health(ctx: Context = Depends(get_ctx)) -> dict:
    state = ctx.state
    return {
        "ok": True,
        "service": NAME,
        "version": __version__,
        "name": ctx.config.name,
        "paired": state.paired,
        "awaiting": "token" if state.get("join") else ("code" if state.get("pairing_code") else None),
    }


@public.post("/pair")
async def pair(request: Request, ctx: Context = Depends(get_ctx)) -> dict:
    try:
        body = await request.json()
        if not isinstance(body, dict):
            raise ValueError
    except ValueError:
        raise HTTPException(400, tr("node.expected_json")) from None
    try:
        return enroll.pair(ctx, ctx.pair_gate, body, request.client.host if request.client else "?")
    except LookupError as exc:
        raise HTTPException(409, str(exc)) from None
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from None


def _tool_version(*cmd: str) -> str | None:
    if not shutil.which(cmd[0]):
        return None
    try:
        out = subprocess.run(list(cmd), capture_output=True, text=True, timeout=10)
        return (out.stdout or out.stderr).strip().splitlines()[0] if out.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, IndexError):
        return None


_CACHED_IP: tuple[float, str | None] = (0.0, None)


def detect_host_ip() -> str | None:
    global _CACHED_IP
    now = time.monotonic()
    if now - _CACHED_IP[0] < 300.0 and _CACHED_IP[1]:
        return _CACHED_IP[1]
    import httpx  # wczytuje się dopiero tutaj: węzeł nie potrzebuje go do niczego innego

    ip = None
    for url in ("https://api.ipify.org", "https://ifconfig.me/ip", "https://icanhazip.com"):
        try:
            with httpx.Client(timeout=1.5) as client:
                res = client.get(url)
                if res.status_code == 200:
                    cand = res.text.strip()
                    ipaddress.ip_address(cand)
                    ip = cand
                    break
        except Exception:
            pass
    if not ip:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("1.1.1.1", 80))
                cand = s.getsockname()[0]
                if cand and not cand.startswith("127."):
                    ip = cand
        except Exception:
            pass
    if not ip:
        try:
            cand = socket.gethostbyname(platform.node())
            if cand and not cand.startswith("127."):
                ip = cand
        except Exception:
            pass
    _CACHED_IP = (now, ip)
    return ip


@router.get("/info")
def info(refresh: bool = False, ctx: Context = Depends(get_ctx)) -> dict:
    try:
        docker_version = ctx.docker.api.version()
    except Exception as exc:  # noqa: BLE001 — pokazujemy, że Docker nie działa
        docker_version = {"error": str(exc)}
    wg_conf = ctx.state.get("wg") or {}
    remote_pve = None if ctx.config.proxmox else ctx.pve.settings
    return {
        "service": NAME,
        "version": __version__,
        "node_id": ctx.state.get("node_id"),
        "name": ctx.config.name,
        "hostname": platform.node(),
        "ip": detect_host_ip(),
        "os": f"{platform.system()} {platform.release()}",
        "python": platform.python_version(),
        "docker": {k: docker_version.get(k) for k in ("Version", "ApiVersion", "Os", "Arch", "KernelVersion", "error")},
        "compose": _tool_version("docker", "compose", "version", "--short"),
        "git": _tool_version("git", "--version"),
        "tunnel": {"address": wg_conf.get("address"), "lan_subnets": wg_conf.get("lan_subnets", []), "peer": wg_spoke.status(ctx.config.wg_iface)}
        if wg_conf
        else None,
        "endpoints": [ep.public() for ep in ctx.endpoints.list(refresh=refresh)],
        "proxmox": ctx.config.proxmox or bool(remote_pve),
        "proxmox_ssh": ctx.pve.public() if remote_pve else None,
        "proxmox_url": ctx.state.get("proxmox_url") or ctx.config.proxmox_url or _proxmox_url(ctx, remote_pve),
        "port_pool": list(ctx.config.port_pool),
        "static_port": ctx.state.get("static_port"),
        "sftp": {"port": ctx.state.get("sftp_port") or ctx.config.sftp_port, "fingerprint": ctx.sftp.fingerprint() if ctx.sftp else None}
        if ctx.config.sftp_enabled
        else None,
        **ctx.vitals.static_info(),
        "hardware": _hardware(ctx),
        "limits": limits.summary(ctx.docker) if "error" not in docker_version else {"missing": [], "notes": []},
    }


def _proxmox_url(ctx: Context, remote: dict | None) -> str | None:
    if remote:
        host = remote["host"]
        return f"https://{f'[{host}]' if ':' in host else host}:8006"
    return f"https://{detect_host_ip() or '127.0.0.1'}:8006" if ctx.config.proxmox else None


def _hardware(ctx: Context) -> dict[str, Any]:
    from ..services import hardware

    try:
        cpus = int(ctx.docker.info().get("NCPU") or 0) or None  # w LXC: tyle rdzeni, ile dostał kontener
    except Exception:  # noqa: BLE001 — bez Dockera zostaje to, co widać w /proc
        cpus = None
    host = ctx.vitals.latest()
    return hardware.read(host.get("ram_total"), psutil.virtual_memory().total, cpus, host.get("disk_total"))


class ProxmoxConfig(BaseModel):
    url: str


@router.get("/proxmox/entities")
def proxmox_entities_route(ctx: Context = Depends(get_ctx)) -> list[dict]:
    if not ctx.config.proxmox:
        entities = [{k: v for k, v in e.items() if k != "socket"} for e in ctx.pve.entities(refresh=True)]
        if ctx.pve.error:
            raise RuntimeError(ctx.pve.error)
        return entities
    from ..services import proxmox
    return proxmox.discover_proxmox_entities(
        ctx.config.proc_dir, ctx.config.pve_dir, getattr(ctx.config, "pve_qemu_dir", Path("/etc/pve/qemu-server"))
    )


@router.post("/proxmox/{kind}/{vmid}/action/{action}")
def proxmox_action_route(kind: str, vmid: int, action: str, ctx: Context = Depends(get_ctx)) -> dict:
    from ..services import proxmox
    if not ctx.config.proxmox and ctx.pve.settings:
        ctx.pve.action(kind, vmid, action)
    else:
        proxmox.execute_proxmox_action(kind, vmid, action)
    return {"ok": True}


@router.post("/proxmox/config")
def proxmox_config_route(body: ProxmoxConfig, ctx: Context = Depends(get_ctx)) -> dict:
    ctx.state.update(proxmox_url=body.url.strip())
    return {"ok": True, "proxmox_url": body.url.strip()}


def collect_node_ports(ctx: Context) -> list[dict[str, Any]]:
    ports: list[dict[str, Any]] = []
    if ctx.config.sftp_enabled:
        sftp_port = ctx.state.get("sftp_port") or ctx.config.sftp_port
        ports.append({"port": sftp_port, "protocol": "tcp", "owner": "SFTP", "kind": "system"})
    if ctx.config.wg_enabled:
        wg_conf = ctx.state.get("wg") or {}
        wg_port = ctx.state.get("wg_port") or (wg_conf.get("listen_port") if isinstance(wg_conf, dict) else None) or 51820
        ports.append({"port": wg_port, "protocol": "udp", "owner": "WireGuard", "kind": "system"})
    try:
        for ep in ctx.endpoints.list():
            try:
                dk = ctx.docker_for(ep.id)
                for c in dk.containers.list(all=True):
                    c_name = c.name
                    net_settings = getattr(c, "attrs", {}).get("NetworkSettings", {})
                    port_bindings = net_settings.get("Ports") or {}
                    for cont_port, bindings in port_bindings.items():
                        proto = "udp" if "/udp" in cont_port else "tcp"
                        if bindings:
                            for b in bindings:
                                host_p = b.get("HostPort")
                                if host_p and str(host_p).isdigit():
                                    ports.append({
                                        "port": int(host_p),
                                        "protocol": proto,
                                        "owner": c_name,
                                        "kind": "container",
                                        "endpoint": ep.id,
                                        "container_port": cont_port,
                                    })
            except Exception:
                pass
    except Exception:
        pass
    ports.sort(key=lambda p: (p["port"], p["protocol"]))
    return ports


class LanBody(BaseModel):
    lan_subnets: list[str] = Field(default_factory=list, max_length=64)


@router.put("/wg/lan")
def set_lan(body: LanBody, ctx: Context = Depends(get_ctx)) -> dict:
    """Podsieci za węzłem (np. sieć serwera WireGuard 10.8.0.0/24): NAT z tunelu na żywo, bez restartu tunelu."""
    from ..services import wg_spoke

    conf = ctx.state.get("wg")
    if not isinstance(conf, dict) or not conf.get("subnet"):
        raise HTTPException(409, tr("node.lan.no_tunnel"))
    try:
        subnets = wg_spoke.check_lan(conf, body.lan_subnets)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    new = {**conf, "lan_subnets": subnets}
    ctx.state.update(wg=new)
    applied = wg_spoke.apply_lan(conf, new, ctx.config.wg_iface)
    return {"ok": True, "lan_subnets": subnets, "applied": applied}


class IngressRoute(BaseModel):
    domains: list[str] = Field(min_length=1, max_length=100)
    upstream: str = Field(max_length=140)


class IngressBody(BaseModel):
    port: int = Field(ge=1, le=65535)
    secret: str = Field(min_length=16, max_length=128)
    routes: list[IngressRoute] = Field(default_factory=list, max_length=2000)


@router.put("/ingress")
def set_ingress(body: IngressBody, ctx: Context = Depends(get_ctx)) -> dict:
    """Wejście HTTP węzła na jednym porcie (nginx w kontenerze deployra-ingress) — patrz services/ingress.py."""
    from ..services import ingress

    try:
        return ingress.apply(ctx, body.port, body.secret, [r.model_dump() for r in body.routes])
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from None
    except Exception as exc:  # noqa: BLE001 — np. port zajęty przy tworzeniu kontenera
        raise HTTPException(409, f"{type(exc).__name__}: {str(exc)[:400]}") from None


@router.delete("/ingress")
def delete_ingress(ctx: Context = Depends(get_ctx)) -> dict:
    from ..services import ingress

    return ingress.remove(ctx)


class ProbeBody(BaseModel):
    host: str
    port: int = Field(ge=1, le=65535)


@router.post("/net/probe")
async def probe(body: ProbeBody, ctx: Context = Depends(get_ctx)) -> dict:
    """Test trasy: czy węzeł łączy się z adresem za sobą (TCP). Tylko adresy prywatne i podsieci tego węzła."""
    import asyncio
    import ipaddress
    import socket
    import time

    try:
        address = ipaddress.ip_address(body.host.strip("[]"))
    except ValueError:
        raise HTTPException(400, tr("node.probe.ip_only")) from None
    conf = ctx.state.get("wg") if isinstance(ctx.state.get("wg"), dict) else {}
    own = [ipaddress.ip_network(n, strict=False) for n in conf.get("lan_subnets") or []]
    if not (address.is_private or any(address in n for n in own)) or address.is_loopback or address.is_link_local:
        raise HTTPException(400, tr("node.probe.not_private"))

    def connect() -> dict:
        started = time.perf_counter()
        try:
            with socket.create_connection((str(address), body.port), timeout=4):
                return {"ok": True, "ms": round((time.perf_counter() - started) * 1000, 1)}
        except OSError as exc:
            return {"ok": False, "error": exc.strerror or str(exc) or type(exc).__name__}

    result = await asyncio.to_thread(connect)
    try:
        route = subprocess.run(["ip", "-o", "route", "get", str(address)], capture_output=True, text=True, timeout=5).stdout.split()
        result["via"] = route[route.index("dev") + 1] if "dev" in route else None
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        result["via"] = None
    return result


@router.get("/ports")
def node_ports(ctx: Context = Depends(get_ctx)) -> dict:
    return {
        "pool": list(ctx.config.port_pool),
        "used": collect_node_ports(ctx),
    }


class UpdateRequest(BaseModel):
    version: str


@router.get("/update")
def update_status(log: int = 0, ctx: Context = Depends(get_ctx)) -> dict:
    return {"service": NAME, "version": __version__, **ctx.updates.info(max(0, min(log, 400)))}


@router.post("/update")
def update_start(body: UpdateRequest, ctx: Context = Depends(get_ctx)) -> dict:
    try:
        info = ctx.updates.request(body.version)
    except LookupError as exc:
        raise HTTPException(409, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    logger.info(tr("node.log.update_requested", version=info["target"], mode=info["mode"]))
    return {"service": NAME, "version": __version__, **info}


class PeerUpdateRequest(BaseModel):
    container: str
    version: str
    add_caps: list[str] = []


@router.get("/update/peers")
def update_peers(log: str = "", ctx: Context = Depends(get_ctx)) -> dict:
    """Panel i bramka na tym hoście Dockera, które ten węzeł umie podmienić (aktualizacje bez sidecara)."""
    peers = ctx.updates.peers() if hasattr(ctx.updates, "peers") else []
    if log:
        for peer in peers:
            if peer["name"] == log:
                peer["log"] = ctx.updates.peer_log(log)
    return {"service": NAME, "version": __version__, "peers": peers}


@router.get("/update/system")
def update_system(ctx: Context = Depends(get_ctx)) -> dict:
    """Usługi węzła na obrazach nginx (wejście, strony statyczne) — do odświeżenia obrazu z panelu."""
    from ..services import system_images

    return {"services": system_images.listing(ctx)}


@router.post("/update/system/{kind}")
def update_system_refresh(kind: str, ctx: Context = Depends(get_ctx)) -> dict:
    from ..services import system_images

    if kind not in system_images.KINDS:
        raise HTTPException(404, kind)
    try:
        return system_images.refresh(ctx, kind)
    except LookupError as exc:
        raise HTTPException(409, str(exc)) from None


@router.post("/update/peer")
def update_peer(body: PeerUpdateRequest, ctx: Context = Depends(get_ctx)) -> dict:
    if not hasattr(ctx.updates, "request_peer"):
        raise HTTPException(409, tr("srv.upd.no_updater"))
    try:
        result = ctx.updates.request_peer(body.container, body.version, add_caps=body.add_caps)
    except LookupError as exc:
        raise HTTPException(409, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    logger.info(tr("node.log.update_requested", version=result["target"], mode=f"peer:{result['name']}"))
    return result


class HostNetworkRequest(BaseModel):
    container: str = Field(max_length=200)
    port: int = Field(ge=1, le=65535)  # port UDP serwera WireGuard
    iface: str = Field("wgsrv0", pattern=r"^wg[a-z0-9_-]{1,13}$")


@router.post("/gateway/host-network")
async def gateway_host_network(body: HostNetworkRequest, ctx: Context = Depends(get_ctx)) -> dict:
    """Bramka z sieci cudzego kontenera → sieć hosta z NET_ADMIN; węzeł sam sprawdza wynik i w razie czego cofa."""
    from ..services import host_network

    return job_response(ctx.jobs.start("deploy", tr("node.job.hostnet"),
                                       lambda job: host_network.run(ctx, job, body.container, body.port, body.iface)))  # fmt: skip


@router.get("/endpoints")
def endpoints(refresh: bool = False, ctx: Context = Depends(get_ctx)) -> list[dict]:
    """Docker hosta i (na Proxmoxie) kontenery LXC z własnym Dockerem."""
    return [ep.public() for ep in ctx.endpoints.list(refresh=refresh)]


@router.get("/vitals")
def vitals(ctx: Context = Depends(get_ctx)) -> dict:
    return ctx.vitals.latest()


@router.get("/usage")
def usage(ctx: Context = Depends(get_ctx)) -> dict:
    """Zasoby hosta i kontenerów aplikacji — panel zbiera je co minutę do historii i alertów."""
    return ctx.usage.collect(ctx)


class MemoryItem(BaseModel):
    name: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")
    limit_mb: int | None = Field(None, ge=16)


class MemoryRequest(BaseModel):
    items: list[MemoryItem] = Field(max_length=200)


@router.post("/containers/memory")
def containers_memory(body: MemoryRequest, ctx: Context = Depends(get_ctx)) -> dict:
    """Limity RAM działających aplikacji, bez restartu (automatyczny podział RAM-u w panelu). Błąd jednego nie blokuje reszty."""
    from ..services.usage import set_memory

    done, failed = {}, {}
    for item in body.items:
        try:
            done[item.name] = set_memory(ctx, item.name, item.limit_mb)
        except Exception as exc:  # noqa: BLE001 — kontener zniknął albo Docker odmówił
            failed[item.name] = str(getattr(exc, "explanation", None) or exc)[:300]
    return {"done": done, "failed": failed}


@router.post("/rps")
def rps() -> dict:
    """Kamień-papier-nożyce: zabawny test opóźnienia węzła."""
    return {"chosen": random.choice(["rock", "paper", "scissors"])}


@router.get("/jobs")
def jobs(ctx: Context = Depends(get_ctx)) -> list[dict]:
    return [job.snapshot() for job in ctx.jobs.list()]


def _job(job_id: str, ctx: Context = Depends(get_ctx)) -> Job:
    found = ctx.jobs.get(job_id)
    if not found:
        raise HTTPException(404, tr("srv.no_job"))
    return found


@router.get("/jobs/{job_id}")
def job(found: Job = Depends(_job)) -> dict:
    return {**job_response(found), "lines": found.lines[-500:]}


@router.get("/jobs/{job_id}/stream", response_class=EventSourceResponse)
async def job_stream(found: Job = Depends(_job), start: int = 0):
    async for event in job_events(found, start):
        yield event
