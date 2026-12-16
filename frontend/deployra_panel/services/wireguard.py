"""Serwer WireGuard dla klientów (zakładka „WireGuard”) prowadzony przez Deployrę.

Panel jest źródłem prawdy: serwer (klucz, podsieci, port, adres publiczny) i klienci (klucze, PSK, wygasanie,
linki jednorazowe) leżą w bazie panelu, klucze prywatne zaszyfrowane. Bramka dostaje gotowy stan
(`PUT /api/wg-server`) i sama podnosi interfejs z NAT-em — patrz deployra_gateway/wg_server.py.

Bramka może siedzieć w sieci cudzego kontenera (np. innego serwera VPN). Nie może wtedy być serwerem, więc
`take_over_network` każe jej węzłowi przestawić ją na sieć hosta — patrz deployra_backend/services/host_network.py.
"""

from __future__ import annotations

import asyncio
import ipaddress
import re
import secrets
import time
from typing import Any

import httpx
from loguru import logger

from deployra_common import wg
from deployra_common.client import RemoteError
from deployra_common.errors import CodedError
from deployra_common.jobs import Job, JobFailed

from ..db import now
from ..i18n import t

LINK_TTL = 300  # link jednorazowy ważny 5 minut


# --- model ---------------------------------------------------------------------------------------


def servers(panel: Any) -> list[dict[str, Any]]:
    return panel.db.fetchall("SELECT * FROM wg_servers ORDER BY id")


def server(panel: Any, sid: int) -> dict[str, Any] | None:
    return panel.db.get("wg_servers", sid)


def _ip_key(c: dict) -> int:
    try:
        return int(ipaddress.ip_address(c["ipv4"]))
    except ValueError:
        return 0


def clients(panel: Any, sid: int) -> list[dict[str, Any]]:
    return sorted(panel.db.fetchall("SELECT * FROM wg_clients WHERE server_id = ?", [sid]), key=_ip_key)


def _unseal(panel: Any, value: str | None) -> str | None:
    return panel.sealer.unseal(value) if value else None


def server_address(cidr: str) -> str:
    net = ipaddress.ip_network(cidr, strict=False)
    return f"{net.network_address + 1}/{net.prefixlen}"


def expired(client: dict, at: float | None = None) -> bool:
    return bool(client.get("expires_at") and client["expires_at"] <= (at or time.time()))


def endpoint(srv: dict) -> str:
    host = srv.get("host") or ""
    return f"{'[' + host + ']' if ':' in host else host}:{srv.get('public_port') or srv['port']}"


def payload(panel: Any, srv: dict, enabled: bool | None = None) -> dict[str, Any]:
    """Stan dla bramki: tylko klucze publiczne i PSK klientów — klucze prywatne klientów zostają w panelu."""
    peers = []
    for c in clients(panel, srv["id"]):
        if not c["enabled"] or expired(c):
            continue
        allowed = [f"{c['ipv4']}/32"] + ([f"{c['ipv6']}/128"] if c.get("ipv6") and srv.get("ipv6_cidr") else [])
        peers.append({"public_key": c["public_key"], "preshared_key": _unseal(panel, c.get("psk")), "allowed_ips": allowed,
                      "comment": c["name"]})  # fmt: skip
    addresses = [server_address(srv["ipv4_cidr"])] + ([server_address(srv["ipv6_cidr"])] if srv.get("ipv6_cidr") else [])
    return {"iface": srv["iface"], "private_key": _unseal(panel, srv["private_key"]), "addresses": addresses, "port": srv["port"],
            "mtu": srv.get("mtu"), "nat": bool(srv.get("nat", 1)), "enabled": srv["status"] == "active" if enabled is None else enabled,
            "peers": peers}  # fmt: skip


def _gateway_client(panel: Any, srv: dict) -> Any:
    gw = panel.gateway_by_id(srv["gateway_id"]) if srv.get("gateway_id") else None
    client = panel.client_for_gateway(gw) if gw else None
    if not client:
        raise LookupError(t("wg.err_no_gateway"))
    return client


async def push(panel: Any, srv: dict, enabled: bool | None = None) -> dict[str, Any]:
    status = await _gateway_client(panel, srv).put("/api/wg-server", json=payload(panel, srv, enabled), timeout=60)
    panel.db.update("wg_servers", srv["id"], last_error=status.get("error"))
    return status


async def live_status(panel: Any, srv: dict) -> dict[str, Any] | None:
    try:
        return await _gateway_client(panel, srv).get("/api/wg-server", timeout=10)
    except Exception as exc:  # noqa: BLE001 — strona ma się wyświetlić także bez bramki
        logger.debug(f"WireGuard: status bramki: {exc}")
        return None


async def switch_on(panel: Any, srv: dict) -> str | None:
    """Włącza serwer na bramce; zwraca błąd albo None. Nieudanego nie zostawia włączonego,
    chyba że ten sam serwer już tam działał — wtedy błąd nie może odciąć połączonych klientów."""
    if not srv.get("host"):
        return t("wg.need_host")
    shared = await shared_network(panel, srv)
    if shared:
        return t("wg.net_text", gateway=shared["gateway"]["name"], owner=shared["owner"]["name"], node=shared["node"]["name"])
    before = await live_status(panel, srv) or {}
    was_up = bool(before.get("up")) and before.get("public_key") == srv["public_key"]
    try:
        status = await push(panel, srv, enabled=True)
        error = status.get("error") or (None if status.get("up") else t("wg.iface_down"))
        if error:
            if not was_up:
                await push(panel, srv, enabled=False)
            panel.db.update("wg_servers", srv["id"], last_error=error)
            return error
    except Exception as exc:  # noqa: BLE001
        return getattr(exc, "detail", None) or str(exc) or type(exc).__name__
    panel.db.update("wg_servers", srv["id"], status="active", last_error=None)
    return None


RETRY = 600  # s między próbami podniesienia tego samego serwera
_RAISED: dict[int, float] = {}


async def keep_up(panel: Any) -> None:
    """Co minutę (watch.tick): serwer WireGuard ma działać zawsze. Podnosi go, gdy interfejs padł albo bramka zgubiła
    ustawienia, i przejmuje serwer, który bramka już prowadzi. Importu z wg-easy nie włącza sam (tamten może jeszcze działać)."""
    rows = servers(panel)
    for srv in rows:
        if time.time() - _RAISED.get(srv["id"], 0) < RETRY:
            continue
        live = await live_status(panel, srv)
        if not live or live.get("available") is False:
            continue
        ours = bool(live.get("configured")) and live.get("public_key") == srv["public_key"]
        running = ours and bool(live.get("enabled")) and bool(live.get("up"))
        if live.get("configured") and not ours:  # bramka prowadzi inny serwer — nie zabieramy mu miejsca
            continue
        if srv["status"] == "active":
            if running:
                continue
            _RAISED[srv["id"]] = time.time()
            logger.warning(f"WireGuard {srv['name']}: nie działa na bramce — podnoszę")
            await push(panel, srv, enabled=True)
            continue
        if any(other["id"] != srv["id"] and other["public_key"] == srv["public_key"] for other in rows):
            continue  # kopia tego samego serwera (np. drugi import) — nie wiadomo, która jest właściwa
        if running:
            mine = {p["public_key"] for p in payload(panel, srv)["peers"]}
            if {p["public_key"] for p in live.get("peers") or []} - mine:
                continue  # bramka zna klientów, których panel nie ma — wysłanie stanu by ich odcięło
        elif srv["status"] != "stopped" and (srv.get("origin") or {}).get("kind") != "new":
            continue
        _RAISED[srv["id"]] = time.time()
        error = await switch_on(panel, srv)
        logger.info(f"WireGuard {srv['name']}: {error or 'włączony'}")


async def sync_if_active(panel: Any, srv: dict) -> str | None:
    """Po zmianie klientów: na działającym serwerze od razu (bramka robi syncconf, bez zrywania sesji)."""
    if srv["status"] != "active":
        return None
    try:
        status = await push(panel, srv)
        return status.get("error")
    except Exception as exc:  # noqa: BLE001
        return str(exc) or type(exc).__name__


# --- klienci -------------------------------------------------------------------------------------


def allocate(panel: Any, srv: dict) -> tuple[str, str | None]:
    """Następny wolny adres (IPv6 z tym samym numerem hosta co IPv4)."""
    net4 = ipaddress.ip_network(srv["ipv4_cidr"], strict=False)
    used = {c["ipv4"] for c in clients(panel, srv["id"])} | {str(net4.network_address + 1)}
    for host in net4.hosts():
        if str(host) not in used:
            offset = int(host) - int(net4.network_address)
            ipv6 = None
            if srv.get("ipv6_cidr"):
                net6 = ipaddress.ip_network(srv["ipv6_cidr"], strict=False)
                ipv6 = str(net6.network_address + offset) if offset < net6.num_addresses else None
            return str(host), ipv6
    raise ValueError(t("wg.err_no_free_ip"))


def create_client(panel: Any, srv: dict, name: str, expires_at: float | None = None) -> int:
    name = " ".join(name.split())[:60]
    if not name:
        raise ValueError(t("wg.err_name"))
    ipv4, ipv6 = allocate(panel, srv)
    private, public = wg.genkey()
    return panel.db.insert("wg_clients", server_id=srv["id"], name=name, ipv4=ipv4, ipv6=ipv6, public_key=public,
                           private_key=panel.sealer.seal(private), psk=panel.sealer.seal(wg.genpsk()), enabled=1,
                           expires_at=expires_at, created_at=now())  # fmt: skip


def client_conf(panel: Any, srv: dict, c: dict) -> str | None:
    """Plik .conf klienta (None — panel nie zna jego klucza prywatnego)."""
    private = _unseal(panel, c.get("private_key"))
    if not private:
        return None
    addresses = [f"{c['ipv4']}/32"] + ([f"{c['ipv6']}/128"] if c.get("ipv6") and srv.get("ipv6_cidr") else [])
    dns = c.get("client_dns") if c.get("client_dns") is not None else srv.get("default_dns")
    allowed = c.get("client_allowed_ips") or srv.get("default_allowed_ips") or ["0.0.0.0/0", "::/0"]
    keepalive = c.get("keepalive") if c.get("keepalive") is not None else srv.get("keepalive")
    mtu = c.get("mtu") or srv.get("mtu")
    lines = ["[Interface]", f"PrivateKey = {private}", f"Address = {', '.join(addresses)}"]
    if dns:
        lines.append(f"DNS = {', '.join(dns)}")
    if mtu:
        lines.append(f"MTU = {mtu}")
    lines += ["", "[Peer]", f"PublicKey = {srv['public_key']}"]
    psk = _unseal(panel, c.get("psk"))
    if psk:
        lines.append(f"PresharedKey = {psk}")
    lines.append(f"AllowedIPs = {', '.join(allowed)}")
    if keepalive:
        lines.append(f"PersistentKeepalive = {keepalive}")
    lines.append(f"Endpoint = {endpoint(srv)}")
    return "\n".join(lines) + "\n"


def qr_svg(text: str) -> str:
    import segno

    return segno.make(text, error="l").svg_inline(scale=4, border=2, dark="#000", light="#fff")


def conf_filename(c: dict) -> str:
    return (re.sub(r"[^A-Za-z0-9_.-]+", "-", c["name"]).strip("-") or f"client-{c['id']}")[:40] + ".conf"


def create_link(panel: Any, c: dict) -> str:
    token = secrets.token_urlsafe(24)
    panel.db.update("wg_clients", c["id"], link_token=token, link_expires=time.time() + LINK_TTL)
    return token


def consume_link(panel: Any, token: str) -> tuple[dict, dict] | None:
    """Link jednorazowy: działa raz i tylko przez 5 minut."""
    if not token or len(token) > 64:
        return None
    rows = panel.db.fetchall("SELECT * FROM wg_clients WHERE link_token = ?", [token])
    if not rows:
        return None
    c = rows[0]
    panel.db.update("wg_clients", c["id"], link_token=None, link_expires=None)
    srv = server(panel, c["server_id"])
    if not srv or (c.get("link_expires") or 0) < time.time() or not c["enabled"] or expired(c):
        return None
    return srv, c


async def expire_tick(panel: Any) -> None:
    """Co minutę (watch.tick): klienci po terminie znikają z bramki."""
    at = time.time()
    for srv in servers(panel):
        if srv["status"] != "active":
            continue
        gone = [c for c in clients(panel, srv["id"]) if c["enabled"] and expired(c, at)]
        if gone:
            for c in gone:
                panel.db.update("wg_clients", c["id"], enabled=0)
            logger.info(f"WireGuard {srv['name']}: wygaśli klienci: {', '.join(c['name'] for c in gone)}")
            await sync_if_active(panel, srv)


_SINCE: dict[int, float] = {}  # klient bez handshake'u (np. po restarcie bramki) → od kiedy go nie widać


async def watch_tick(panel: Any) -> None:
    """Co minutę (watch.tick): alert o kliencie, który zniknął — tylko dla klientów z włączonym dzwonkiem."""
    from . import alerts

    rule, at = alerts.settings(panel)["wg_client_offline"], time.time()
    active = {key[2]: alert for key, alert in alerts._active(panel).items() if key[0] == "wg_client_offline"}
    minutes, wanted = int(rule["minutes"] or 0), set()
    for srv in servers(panel):
        watched = [c for c in clients(panel, srv["id"]) if c.get("watch") and c["enabled"] and not expired(c)]
        if not watched or not rule["enabled"]:
            continue
        wanted |= {c["id"] for c in watched}
        live = await live_status(panel, srv)
        if not live or not live.get("up"):  # nie wiadomo, co z klientami; o samej bramce mówi alert gateway_offline
            continue
        peers = {p["public_key"]: p for p in live.get("peers") or []}
        for c in watched:
            peer = peers.get(c["public_key"]) or {}
            if peer.get("online"):
                _SINCE.pop(c["id"], None)
                if c["id"] in active:
                    await alerts.resolve(panel, active[c["id"]], t("alerts.ok.wg_client_offline"))
                continue
            since = float(peer.get("latest_handshake") or 0) or _SINCE.setdefault(c["id"], at)
            if c["id"] not in active and at - since >= minutes * 60:
                await alerts.fire(panel, "wg_client_offline", "wg_client", c["id"], c["name"], None,
                                  t("alerts.text.wg_client_offline", minutes=max(1, round((at - since) / 60)), server=srv["name"], ip=c["ipv4"]))  # fmt: skip
    for cid in active.keys() - wanted:  # dzwonek wyłączony, klient usunięty, wyłączony albo wygasł
        await alerts.resolve(panel, active[cid], t("alerts.disabled"))
    for cid in _SINCE.keys() - wanted:
        _SINCE.pop(cid)


# --- bramka bez uprawnień do WireGuarda (czysta bramka, DEPLOYRA_ROLE=proxy) ----------------------

GATEWAY_WAIT = 180
_SERVICE = re.compile(r"^(\s+)([A-Za-z0-9._-]+):\s*(#.*)?$")
_WG_IMAGE = re.compile(r"^(\s+image:\s*[\"']?)(\S*deployra-wg)(?::([\w.-]+))?([\"']?\s*(#.*)?)$")


def gateway_compose(compose: str, service: str, version: str) -> str:
    """Stack bramki z `cap_add: [NET_ADMIN]` i obrazem co najmniej w wersji panelu. Edycja tekstowa (komentarze zostają),
    a gdy plik ma nietypowy układ — przez YAML."""
    import yaml

    from deployra_common.updates import is_newer

    lines = compose.splitlines(keepends=True)
    start = end = None
    in_services = False
    for i, line in enumerate(lines):
        if re.match(r"^services:\s*(#.*)?$", line):
            in_services = True
            continue
        if in_services and line.strip() and not line[0].isspace():
            in_services = False
        m = _SERVICE.match(line) if in_services else None
        if m and start is None and m.group(2) == service and len(m.group(1)) <= 4:
            start, indent = i, len(m.group(1))
            continue
        if start is not None and end is None and line.strip() and len(line) - len(line.lstrip()) <= indent:
            end = i
    data = yaml.safe_load(compose) or {}
    spec = (data.get("services") or {}).get(service)
    if spec is None:
        raise ValueError(t("wg.fix_no_service", service=service))
    if start is None or "cap_add" in spec:
        caps = [c for c in spec.get("cap_add") or [] if c != "NET_ADMIN"]
        spec["cap_add"] = [*caps, "NET_ADMIN"]
        image, _, tag = str(spec.get("image") or "").rpartition(":")
        if "deployra-wg" in image and is_newer(version, tag):
            spec["image"] = f"{image}:{version}"
        return yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
    end = len(lines) if end is None else end
    body = lines[start + 1:end]
    child = next((len(x) - len(x.lstrip()) for x in body if x.strip() and not x.lstrip().startswith("#")), indent + 2)
    for i, line in enumerate(body):
        m = _WG_IMAGE.match(line.rstrip("\n"))
        if m and m.group(3) and is_newer(version, m.group(3)):
            body[i] = f"{m.group(1)}{m.group(2)}:{version}{m.group(4)}" + ("\n" if line.endswith("\n") else "")
    body.insert(0, " " * child + "cap_add: [NET_ADMIN]                # serwer WireGuard dla klientów (Deployra)\n")
    out = "".join(lines[:start + 1] + body + lines[end:])
    check = ((yaml.safe_load(out) or {}).get("services") or {}).get(service) or {}
    if "NET_ADMIN" not in (check.get("cap_add") or []):
        raise ValueError(t("wg.fix_no_service", service=service))
    return out


def _pick_gateway(containers: list[dict], own: str) -> tuple[dict, dict | None] | None:
    """(kontener bramki, właściciel sieci albo None). Bramka w sieci innego kontenera podaje o sobie JEGO identyfikator
    (stamtąd Docker podpina jej /etc/hosts) — wtedy właściwa bramka to ta, która z tej sieci korzysta."""
    match = next((c for c in containers if c["id"].startswith(own) or own.startswith(c["id"])), None)
    if not match:
        return None
    if "deployra-wg" in str(match.get("image") or ""):
        return match, None
    inside = [c for c in containers if "deployra-wg" in str(c.get("image") or "") and c.get("network_mode") == f"container:{match['id']}"]
    return (inside[0], match) if len(inside) == 1 else (match, None)


async def gateway_host(panel: Any, srv: dict) -> tuple[dict, dict, dict | None] | None:
    """(węzeł, kontener bramki, właściciel sieci, w której bramka siedzi — zwykle None)."""
    try:
        own = (await _gateway_client(panel, srv).get("/api/update", timeout=10)).get("container")
    except Exception:  # noqa: BLE001
        own = None
    if not own:
        return None

    async def look(node: dict) -> tuple[dict, dict, dict | None] | None:
        try:
            found = _pick_gateway(await panel.node_client(node).get("/api/containers", timeout=10), own)
        except Exception:  # noqa: BLE001 — węzeł offline: szukamy dalej
            return None
        return (node, *found) if found else None

    nodes = [n for n in panel.db.all("nodes") if n["status"] == "paired"]
    return next((hit for hit in await asyncio.gather(*(look(n) for n in nodes)) if hit), None)


async def shared_network(panel: Any, srv: dict) -> dict[str, Any] | None:
    """Bramka serwera siedzi w sieci innego kontenera? → {node, gateway, owner}."""
    found = await gateway_host(panel, srv)
    return {"node": found[0], "gateway": found[1], "owner": found[2]} if found and found[2] else None


async def take_over_network(panel: Any, job: Job, sid: int, wait: float = 240) -> None:
    """Bramka dostaje sieć hosta i od razu wstaje z tym serwerem. Podmianę, sprawdzenie i ewentualne cofnięcie robi węzeł —
    panel może w tym czasie stracić z nim łączność (bywa, że łączy się właśnie przez ten VPN)."""
    from .relay import start_and_follow

    srv = server(panel, sid)
    if not srv:
        raise JobFailed(t("wg.fix_no_server"))
    shared = await shared_network(panel, srv)
    if not shared:
        raise JobFailed(t("wg.net_not_shared"))
    node, gateway, owner = shared["node"], shared["gateway"], shared["owner"]
    client = _gateway_client(panel, srv)
    job.log(t("wg.net_log_config", clients=len(payload(panel, srv, True)["peers"])))
    stored = await client.put("/api/wg-server", json={**payload(panel, srv, True), "defer": True}, timeout=60)
    if not stored.get("deferred"):  # starsza bramka nie zna `defer` i próbowałaby uruchomić serwer od razu
        await client.post("/api/wg-server/enabled", json={"enabled": False}, timeout=60)
        raise JobFailed(t("wg.err_gateway_old"))
    job.log(t("wg.net_log_switch", gateway=gateway["name"], owner=owner["name"], node=node["name"]))
    body = {"container": gateway["id"], "port": srv["port"], "iface": srv["iface"]}
    try:
        await start_and_follow(panel.node_client(node), "/api/gateway/host-network", body, job, "  ")
    except CodedError as exc:  # węzeł skończył i sam wszystko cofnął
        await _forget_deferred(panel, srv)
        panel.db.update("wg_servers", sid, last_error=str(exc))
        raise
    except (JobFailed, RemoteError, httpx.HTTPError) as exc:
        job.log(t("wg.net_log_offline", error=str(exc) or type(exc).__name__))
    deadline = time.monotonic() + wait
    while True:
        live = await live_status(panel, srv)
        if live and live.get("up") and live.get("available") and not live.get("error"):
            break
        if time.monotonic() >= deadline:
            await _forget_deferred(panel, srv)
            panel.db.update("wg_servers", sid, last_error=t("wg.net_failed"))
            raise JobFailed(t("wg.net_failed"))
        await asyncio.sleep(min(5.0, wait / 4))
    panel.db.update("wg_servers", sid, status="active", last_error=None)
    job.log(t("wg.net_log_done", owner=owner["name"]))


async def _forget_deferred(panel: Any, srv: dict) -> None:
    """Po cofnięciu bramka nie może trzymać włączonego serwera — wstałby przy jej najbliższym odtworzeniu."""
    try:
        await push(panel, srv, enabled=False)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"WireGuard {srv['name']}: nie wyłączono odłożonego serwera na bramce: {exc}")


async def _wait_gateway_ready(panel: Any, srv: dict, job: Job, wait: float, client: Any = None, peer_name: str | None = None,
                              container_name: str = "") -> dict | None:  # fmt: skip
    """Czeka na powrót bramki i gotowość serwera WireGuard; przy odtwarzaniu kontenera przerywa od razu na błąd pomocnika."""
    job.log(t("wg.fix_log_wait"))
    deadline, status = time.monotonic() + wait, None
    while time.monotonic() < deadline:
        await asyncio.sleep(min(5.0, wait / 4))
        if client and peer_name:
            try:
                peers = (await client.get("/api/update/peers", timeout=8)).get("peers") or []
                peer = next((p for p in peers if p.get("name") == peer_name), None)
                if peer and peer.get("state") == "error":
                    raise JobFailed(peer.get("message") or t("wg.fix_recreate_failed", container=container_name))
            except JobFailed:
                raise
            except Exception:  # noqa: BLE001 — starszy węzeł albo chwilowa przerwa
                pass
        status = await live_status(panel, srv)
        if status and status.get("available"):
            break
    return status


async def fix_gateway(panel: Any, job: Job, sid: int, wait: float = GATEWAY_WAIT) -> None:
    """Dopisuje bramce NET_ADMIN (i nowszy obraz) w jej stacku na węźle albo odtwarza kontener przez pomocnika."""
    from .. import __version__
    from .relay import start_and_follow

    srv = server(panel, sid)
    if not srv:
        raise JobFailed(t("wg.fix_no_server"))
    job.log(t("wg.fix_log_find"))
    found = await gateway_host(panel, srv)
    if not found:
        raise JobFailed(t("wg.fix_no_host"))
    node, container, owner = found
    if owner:  # samo uprawnienie nie pomoże: port i adres trzyma właściciel sieci
        raise JobFailed(t("wg.net_text", gateway=container["name"], owner=owner["name"], node=node["name"]))
    stack, service = container.get("stack"), container.get("service")
    client = panel.node_client(node)
    current = None
    if stack and service:
        try:
            current = await client.get(f"/api/stacks/{stack}", timeout=15)
        except Exception:  # noqa: BLE001 — stack spoza Deployry (Portainer, docker compose z konsoli)
            current = None

    if current is not None:
        try:
            compose = gateway_compose(current["compose"], service, __version__)
        except ValueError as exc:
            raise JobFailed(str(exc)) from exc
        job.log(t("wg.fix_log_stack", stack=stack, node=node["name"]))
        await start_and_follow(client, f"/api/stacks/{stack}?pull=true", {"compose": compose, "env": current.get("env") or {}}, job, "  ")
        status = await _wait_gateway_ready(panel, srv, job, wait)
        if not status:
            job.log(t("wg.fix_log_restore"))
            await start_and_follow(client, f"/api/stacks/{stack}", {"compose": current["compose"], "env": current.get("env") or {}}, job, "  ")
            raise JobFailed(t("wg.fix_gateway_lost", seconds=int(wait)))
    else:
        try:
            res = await client.post("/api/update/peer", json={"container": container["id"], "version": __version__, "add_caps": ["NET_ADMIN"]}, timeout=15)
        except Exception as exc:  # noqa: BLE001
            if not stack or not service:
                raise JobFailed(t("wg.fix_not_stack", container=container["name"], node=node["name"])) from exc
            raise JobFailed(t("wg.fix_unmanaged", stack=stack, node=node["name"])) from exc
        job.log(t("wg.fix_log_recreate", container=container["name"], node=node["name"]))
        status = await _wait_gateway_ready(panel, srv, job, wait, client=client, peer_name=res.get("name"), container_name=container["name"])
        if not status:
            raise JobFailed(t("wg.fix_recreate_lost", seconds=int(wait)))

    if not status.get("available"):
        raise JobFailed(t("wg.err_gateway_unavailable", error=status.get("unavailable") or "?"))
    panel.db.update("wg_servers", sid, last_error=None)
    job.log(t("wg.fix_log_done"))
