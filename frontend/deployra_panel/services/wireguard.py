"""Serwer WireGuard dla klientów (zakładka „WireGuard”) — zastępstwo wg-easy prowadzone przez Deployrę.

Panel jest źródłem prawdy: serwer (klucz, podsieci, port, adres publiczny) i klienci (klucze, PSK, wygasanie,
linki jednorazowe) leżą w bazie panelu, klucze prywatne zaszyfrowane. Bramka dostaje gotowy stan
(`PUT /api/wg-server`) i sama podnosi interfejs z NAT-em — patrz deployra_gateway/wg_server.py.

Import z wg-easy (v15) czyta `wg0.conf` (działająca konfiguracja: klucz serwera, PSK, adresy — zawsze tekstowy)
i, jeśli się da, `wg-easy.db` (klucze prywatne klientów do QR, wyłączeni klienci, wygasanie, DNS, adres publiczny).
Przełączenie zatrzymuje kontener wg-easy i podnosi serwer na bramce z tymi samymi kluczami i portem, a jeśli
klienci, którzy byli połączeni, nie wrócą w ciągu dwóch minut — wszystko wraca do wg-easy.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import re
import secrets
import sqlite3
import tempfile
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

from loguru import logger

from deployra_common import wg
from deployra_common.jobs import Job, JobFailed

from ..db import now
from ..i18n import t

LINK_TTL = 300  # jak w wg-easy: link jednorazowy ważny 5 minut
CUTOVER_WAIT = 120
WG_EASY_DIR = "/etc/wireguard"
_CLIENT_COMMENT = re.compile(r"^#\s*Client:\s*(.+?)\s*(?:\((\d+)\))?\s*$")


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


async def preflight(panel: Any, srv: dict) -> None:
    """Przed zatrzymaniem wg-easy: bramka musi stać na maszynie wg-easy, znać serwer WireGuard (nowa wersja) i móc go uruchomić."""
    place = await placement(panel, srv)
    if place and not place["ok"]:
        raise JobFailed(wrong_gateway_text(panel, srv, place))
    client = _gateway_client(panel, srv)
    try:
        status = await client.get("/api/wg-server", timeout=15)
    except Exception as exc:  # noqa: BLE001
        status = {"_error": str(exc) or type(exc).__name__}
    if not isinstance(status, dict) or "available" not in status:
        try:
            version = (await client.get("/api/update", timeout=10)).get("version") or "?"
        except Exception:  # noqa: BLE001
            version = "?"
        raise JobFailed(t("wg.err_gateway_old", version=version))
    if not status["available"]:
        raise JobFailed(t("wg.err_gateway_unavailable", error=status.get("unavailable") or "?"))
    gw = panel.gateway_by_id(srv["gateway_id"]) or {}
    gw_host = gw.get("public_host") or urlparse(gw.get("api_url") or "").hostname
    clients_ips, gateway_ips = await _resolve(srv.get("host")), await _resolve(gw_host)
    if clients_ips and gateway_ips and not clients_ips & gateway_ips:
        raise JobFailed(t("wg.err_gateway_elsewhere", host=srv["host"], ip=", ".join(sorted(clients_ips)), gateway=gw.get("name") or gw_host,
                          gateway_ip=", ".join(sorted(gateway_ips))))  # fmt: skip


async def _resolve(host: str | None) -> set[str]:
    """Adresy IP nazwy (pusty zbiór, gdy się nie da — wtedy nie blokujemy)."""
    if not host:
        return set()
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host.strip("[]"), None)
    except OSError:
        return set()
    return {info[4][0] for info in infos}


async def live_status(panel: Any, srv: dict) -> dict[str, Any] | None:
    try:
        return await _gateway_client(panel, srv).get("/api/wg-server", timeout=10)
    except Exception as exc:  # noqa: BLE001 — strona ma się wyświetlić także bez bramki
        logger.debug(f"WireGuard: status bramki: {exc}")
        return None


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
    """Następny wolny adres (jak wg-easy: IPv6 z tym samym numerem hosta co IPv4)."""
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
    """Plik .conf klienta (None — klucz prywatny nie został przeniesiony z wg-easy)."""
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


# --- import z wg-easy ----------------------------------------------------------------------------


def parse_server_conf(text: str) -> dict[str, Any]:
    """wg0.conf z wg-easy: [Interface] serwera + [Peer] z komentarzem „# Client: nazwa (id)”."""
    iface: dict[str, str] = {}
    peers: list[dict[str, Any]] = []
    section, pending_name, current = None, None, None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            m = _CLIENT_COMMENT.match(line)
            if m:
                pending_name = m.group(1)
            continue
        if line.lower() == "[interface]":
            section = "interface"
            continue
        if line.lower() == "[peer]":
            section, current = "peer", {"name": pending_name}
            peers.append(current)
            pending_name = None
            continue
        key, sep, value = line.partition("=")
        if not sep:
            continue
        key, value = key.strip().lower(), value.strip()
        if section == "interface":
            iface[key] = value
        elif section == "peer" and current is not None:
            current[key] = value
    if not wg.valid_key(iface.get("privatekey", "")):
        raise ValueError(t("wg.err_conf_key"))
    out_peers = []
    for p in peers:
        if not wg.valid_key(p.get("publickey", "")):
            continue
        allowed = [a.strip() for a in p.get("allowedips", "").split(",") if a.strip()]
        v4 = next((str(ipaddress.ip_interface(a).ip) for a in allowed if ipaddress.ip_interface(a).version == 4), None)
        v6 = next((str(ipaddress.ip_interface(a).ip) for a in allowed if ipaddress.ip_interface(a).version == 6), None)
        if not v4:
            continue
        out_peers.append({"name": p.get("name") or v4, "public_key": p["publickey"], "psk": p.get("presharedkey") or None,
                          "ipv4": v4, "ipv6": v6, "allowed_ips": allowed})  # fmt: skip
    addresses = [a.strip() for a in iface.get("address", "").split(",") if a.strip()]
    return {"private_key": iface["privatekey"], "addresses": addresses, "port": int(iface.get("listenport") or 51820),
            "mtu": int(iface["mtu"]) if iface.get("mtu", "").isdigit() else None, "peers": out_peers}  # fmt: skip


def _json_list(value: Any) -> list[str] | None:
    if value in (None, ""):
        return None
    try:
        data = json.loads(value) if isinstance(value, str) else value
    except ValueError:
        return None
    return [str(v) for v in data] if isinstance(data, list) else None


def _ts(value: Any) -> float | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00").replace(" ", "T"))
    except ValueError:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()


def parse_wg_easy_db(data: bytes, iface: str = "wg0") -> dict[str, Any]:
    """Baza wg-easy v15 (SQLite, drizzle): interfaces_table, user_configs_table, clients_table."""
    fd, path = tempfile.mkstemp(suffix=".db")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            rows = lambda sql, args=(): [dict(r) for r in con.execute(sql, args)]  # noqa: E731
            interface = (rows("SELECT * FROM interfaces_table WHERE name = ?", (iface,)) or rows("SELECT * FROM interfaces_table"))[0]
            name = interface["name"]
            user = (rows("SELECT * FROM user_configs_table WHERE id = ?", (name,)) or [{}])[0]
            client_rows = rows("SELECT * FROM clients_table WHERE interface_id = ?", (name,))
        finally:
            con.close()
    finally:
        os.unlink(path)
    out_clients = []
    for c in client_rows:
        out_clients.append({
            "name": c.get("name") or c.get("ipv4_address"), "ipv4": c.get("ipv4_address"), "ipv6": c.get("ipv6_address") or None,
            "public_key": c.get("public_key"), "private_key": c.get("private_key") or None, "psk": c.get("pre_shared_key") or None,
            "enabled": bool(c.get("enabled", 1)), "expires_at": _ts(c.get("expires_at")), "dns": _json_list(c.get("dns")),
            "allowed_ips": _json_list(c.get("allowed_ips")), "keepalive": c.get("persistent_keepalive"), "mtu": c.get("mtu"),
        })  # fmt: skip
    return {
        "iface": name, "private_key": interface.get("private_key"), "port": interface.get("port"), "mtu": interface.get("mtu"),
        "ipv4_cidr": interface.get("ipv4_cidr"), "ipv6_cidr": interface.get("ipv6_cidr") or None, "host": user.get("host"),
        "public_port": user.get("port"), "dns": _json_list(user.get("default_dns")), "allowed_ips": _json_list(user.get("default_allowed_ips")),
        "keepalive": user.get("default_persistent_keepalive"), "default_mtu": user.get("default_mtu"), "clients": out_clients,
    }  # fmt: skip


def merge_import(conf: dict[str, Any], db: dict[str, Any] | None) -> tuple[dict[str, Any], list[dict[str, Any]], list[str]]:
    """Działający wg0.conf wygrywa przy kluczach i adresach; baza dokłada to, czego w pliku nie ma."""
    warnings: list[str] = []
    v4 = next(a for a in conf["addresses"] if ipaddress.ip_interface(a).version == 4)
    v6 = next((a for a in conf["addresses"] if ipaddress.ip_interface(a).version == 6), None)
    srv = {"private_key": conf["private_key"], "port": conf["port"], "mtu": conf["mtu"],
           "ipv4_cidr": str(ipaddress.ip_interface(v4).network), "ipv6_cidr": str(ipaddress.ip_interface(v6).network) if v6 else None,
           "host": None, "public_port": None, "dns": ["1.1.1.1"], "allowed_ips": ["0.0.0.0/0", "::/0"], "keepalive": 0}  # fmt: skip
    by_key: dict[str, dict[str, Any]] = {}
    if db:
        if db.get("private_key") and db["private_key"] != conf["private_key"]:
            warnings.append(t("wg.warn_key_mismatch"))
        srv.update({k: db[k] for k in ("host", "public_port", "dns", "allowed_ips", "keepalive") if db.get(k) is not None})
        for c in db["clients"]:
            if c.get("public_key") and c.get("ipv4"):
                by_key[c["public_key"]] = {**c, "source": "db"}
    else:
        warnings.append(t("wg.warn_no_db"))
    for p in conf["peers"]:
        c = by_key.get(p["public_key"])
        if c:
            c["psk"] = p.get("psk") or c.get("psk")  # PSK z działającej konfiguracji
            c["enabled"] = True  # jest w wg0.conf — działa
            extra = [a for a in p["allowed_ips"] if ipaddress.ip_interface(a).ip not in (ipaddress.ip_address(p["ipv4"]),)
                     and (not p.get("ipv6") or ipaddress.ip_interface(a).ip != ipaddress.ip_address(p["ipv6"]))]
        else:
            c = by_key[p["public_key"]] = {"name": p["name"], "ipv4": p["ipv4"], "ipv6": p.get("ipv6"), "public_key": p["public_key"],
                                           "private_key": None, "psk": p.get("psk"), "enabled": True, "source": "conf"}  # fmt: skip
            extra = []
        if extra:
            warnings.append(t("wg.warn_extra_nets", name=c["name"], nets=", ".join(extra)))
    return srv, list(by_key.values()), warnings


async def read_wg_easy(panel: Any, node: dict, container: str) -> tuple[dict, dict | None]:
    client = panel.node_client(node)
    conf = await client.get(f"/api/containers/{container}/files/read", params={"path": f"{WG_EASY_DIR}/wg0.conf"})
    parsed = parse_server_conf(conf.get("content") or "")
    try:
        raw = await client.request("GET", f"/api/containers/{container}/files/download", params={"path": f"{WG_EASY_DIR}/wg-easy.db"},
                                   timeout=60)  # fmt: skip
        db = await asyncio.to_thread(parse_wg_easy_db, raw.content)
    except Exception as exc:  # noqa: BLE001 — stara wersja wg-easy (v14, bez bazy) albo uszkodzony plik
        logger.warning(f"WireGuard import: wg-easy.db: {exc}")
        db = None
    return parsed, db


_FOUND: dict[str, Any] = {}
FIND_TTL = 120


async def find_wg_easy(panel: Any, fresh: bool = False) -> list[dict[str, Any]]:
    """Kontenery wg-easy na węzłach, jeszcze nie zaimportowane — import pokazujemy tylko wtedy, gdy jest co importować."""
    if not fresh and _FOUND.get("at", 0) > time.monotonic() - FIND_TTL and _FOUND.get("panel") is panel:
        found = _FOUND["items"]
    else:
        async def scan(node: dict) -> list[dict[str, Any]]:
            try:
                containers = await panel.node_client(node).get("/api/containers", timeout=5)
            except Exception:  # noqa: BLE001 — węzeł offline: pomijamy
                return []
            return [{"node_id": node["id"], "node": node["name"], "container": c["name"], "state": c.get("state")}
                    for c in containers if "wg-easy" in str(c.get("image") or "")]  # fmt: skip

        nodes = [n for n in panel.db.all("nodes") if n["status"] == "paired"]
        found = [item for items in await asyncio.gather(*(scan(n) for n in nodes)) for item in items]
        _FOUND.update(at=time.monotonic(), panel=panel, items=found)
    done = {((s.get("origin") or {}).get("node_id"), (s.get("origin") or {}).get("container")) for s in servers(panel)}
    return [f for f in found if (f["node_id"], f["container"]) not in done]


async def import_wg_easy(panel: Any, node_id: int, container: str, gateway_id: int, name: str = "") -> tuple[int, list[str]]:
    node = panel.node(node_id)
    if not node:
        raise ValueError(t("wg.err_node"))
    conf, db = await read_wg_easy(panel, node, container)
    srv, client_rows, warnings = merge_import(conf, db)
    if not srv.get("host"):
        srv["host"] = (node.get("info") or {}).get("ip") or node.get("proxy_address") or ""
        warnings.append(t("wg.warn_no_host"))
    here = await gateways_on_node(panel, node)
    if here and not any(g["id"] == gateway_id for g in here):  # serwer musi stać tam, dokąd łączą się klienci wg-easy
        chosen = panel.gateway_by_id(gateway_id) or {}
        gateway_id = here[0]["id"]
        warnings.append(t("wg.warn_gateway_switched", chosen=chosen.get("name") or "?", gateway=here[0]["name"], node=node["name"]))
    elif here == []:
        warnings.append(t("wg.warn_no_gateway_on_node", node=node["name"]))
    private = srv["private_key"]
    sid = panel.db.insert(
        "wg_servers", name=(name or node["name"]).strip()[:60], gateway_id=gateway_id, iface="wgsrv0", private_key=panel.sealer.seal(private),
        public_key=wg.pubkey(private), port=srv["port"], public_port=srv.get("public_port"), host=srv.get("host"),
        ipv4_cidr=srv["ipv4_cidr"], ipv6_cidr=srv.get("ipv6_cidr"), mtu=srv.get("mtu"), keepalive=srv.get("keepalive"),
        default_dns=srv.get("dns"), default_allowed_ips=srv.get("allowed_ips"), nat=1, status="draft",
        origin={"kind": "wg-easy", "node_id": node_id, "container": container, "imported_at": now(), "db": db is not None},
        created_at=now(),
    )  # fmt: skip
    for c in client_rows:
        panel.db.insert("wg_clients", server_id=sid, name=str(c["name"])[:60], ipv4=c["ipv4"], ipv6=c.get("ipv6"), public_key=c["public_key"],
                        private_key=panel.sealer.seal(c["private_key"]) if c.get("private_key") else None,
                        psk=panel.sealer.seal(c["psk"]) if c.get("psk") else None, enabled=int(bool(c.get("enabled"))),
                        expires_at=c.get("expires_at"), client_dns=c.get("dns"), client_allowed_ips=c.get("allowed_ips"),
                        keepalive=c.get("keepalive"), mtu=c.get("mtu"), imported=1, created_at=now())  # fmt: skip
    return sid, warnings


# --- przełączenie z wg-easy (z automatycznym cofnięciem) ------------------------------------------


async def _wg_easy_online(panel: Any, node: dict, container: str) -> set[str]:
    """Klienci z handshake'iem w ostatnich 3 min (z `wg show` w kontenerze wg-easy) — po nich poznamy, że wrócili."""
    try:
        res = await panel.node_client(node).post(f"/api/containers/{container}/exec/run", json={"cmd": ["wg", "show", "all", "dump"], "timeout": 20})
    except Exception:  # noqa: BLE001
        return set()
    online, at = set(), time.time()
    for line in str((res or {}).get("output") or "").splitlines():
        cols = line.split("\t")
        if len(cols) >= 9 and cols[5].isdigit() and int(cols[5]) and at - int(cols[5]) < 180:
            online.add(cols[1])  # `wg show all dump`: interfejs, klucz publiczny peera, psk, endpoint, allowed, handshake…
    return online


async def cutover(panel: Any, job: Job, sid: int, wait: float = CUTOVER_WAIT) -> None:
    srv = server(panel, sid)
    origin = (srv or {}).get("origin") or {}
    if not srv or origin.get("kind") != "wg-easy":
        raise JobFailed(t("wg.err_not_imported"))
    node = panel.node(origin["node_id"])
    container = origin["container"]
    node_client = panel.node_client(node)
    before = await _wg_easy_online(panel, node, container)
    known = {c["public_key"] for c in clients(panel, sid)}
    watch = before & known
    job.log(t("wg.log_online_before", count=len(before), known=len(watch)))

    job.log(t("wg.log_preflight"))
    await preflight(panel, srv)
    job.log(t("wg.log_step1"))
    pushed = await push(panel, srv, enabled=False)
    if not pushed.get("configured"):
        raise JobFailed(t("wg.err_gateway_rejected", error=pushed.get("error") or pushed))
    job.log(t("wg.log_step2", container=container, node=node["name"]))
    await node_client.post(f"/api/containers/{container}/action/stop", timeout=60)

    async def rollback(reason: str) -> None:
        job.log(t("wg.log_rollback", reason=reason))
        try:
            await _gateway_client(panel, srv).post("/api/wg-server/enabled", json={"enabled": False}, timeout=60)
        except Exception as exc:  # noqa: BLE001
            job.log(t("wg.log_gateway_error", error=exc))
        await node_client.post(f"/api/containers/{container}/action/start", timeout=60)
        panel.db.update("wg_servers", sid, status="draft", last_error=reason)
        job.log(t("wg.log_restored", container=container))
        raise JobFailed(reason)

    job.log(t("wg.log_step3"))
    try:
        status = await _gateway_client(panel, srv).post("/api/wg-server/enabled", json={"enabled": True}, timeout=60)
    except Exception as exc:  # noqa: BLE001
        await rollback(t("wg.err_gateway_up", error=exc))
    if status.get("error") or not status.get("up"):
        await rollback(t("wg.err_gateway_up", error=status.get("error") or t("wg.iface_down")))
    for name in status.get("client_tunnels_suspended") or []:
        job.log(t("wg.log_suspended", name=name))

    if watch:
        job.log(t("wg.log_step4", seconds=int(wait)))
        deadline = time.monotonic() + wait
        back: set[str] = set()
        while time.monotonic() < deadline:
            live = await live_status(panel, srv) or {}
            back = {p["public_key"] for p in live.get("peers", []) if p.get("online")} & watch
            if back:
                break
            await asyncio.sleep(5)
        if not back:
            await rollback(t("wg.err_no_return", count=len(watch), seconds=int(wait), port=srv["port"]))
        job.log(t("wg.log_back", count=len(back), total=len(watch)))
    else:
        job.log(t("wg.log_nobody"))
    panel.db.update("wg_servers", sid, status="active", last_error=None)
    job.log(t("wg.log_done", container=container))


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


async def _gateway_container(panel: Any, gw: dict) -> str | None:
    client = panel.client_for_gateway(gw)
    if not client:
        return None
    try:
        return (await client.get("/api/update", timeout=8)).get("container") or None
    except Exception:  # noqa: BLE001 — bramka offline albo bardzo stara
        return None


def _same_container(a: str | None, b: str | None) -> bool:
    return bool(a and b) and (a.startswith(b) or b.startswith(a))


async def gateways_on_node(panel: Any, node: dict) -> list[dict] | None:
    """Znane panelowi bramki, których kontener działa na tym węźle (None — węzeł nie odpowiada)."""
    try:
        ids = [c["id"] for c in await panel.node_client(node).get("/api/containers", timeout=15)]
    except Exception:  # noqa: BLE001
        return None
    gateways = [g for g in panel.gateways() if g.get("secret")]
    owns = await asyncio.gather(*(_gateway_container(panel, g) for g in gateways))
    return [g for g, own in zip(gateways, owns, strict=True) if own and any(_same_container(own, i) for i in ids)]


async def placement(panel: Any, srv: dict) -> dict[str, Any] | None:
    """Serwer zaimportowany z wg-easy: czy jego bramka działa na tej samej maszynie co wg-easy? None — nie dotyczy / nie wiadomo."""
    origin = srv.get("origin") or {}
    node = panel.node(origin["node_id"]) if origin.get("kind") == "wg-easy" and origin.get("node_id") else None
    if not node:
        return None
    gw = panel.gateway_by_id(srv["gateway_id"]) if srv.get("gateway_id") else None
    if gw and not await _gateway_container(panel, gw):
        return None  # bramka nie podaje swojego kontenera — nie zgadujemy
    here = await gateways_on_node(panel, node)
    if here is None:
        return None
    return {"ok": any(g["id"] == srv.get("gateway_id") for g in here), "node": node, "candidates": here, "gateway": gw}


def wrong_gateway_text(panel: Any, srv: dict, place: dict, gateway_node: str | None = None) -> str:
    gw = place.get("gateway") or panel.gateway_by_id(srv.get("gateway_id") or 0) or {}
    text = t("wg.err_wrong_gateway", gateway=gw.get("name") or "?", where=gateway_node or "?", node=place["node"]["name"])
    names = ", ".join(g["name"] for g in place["candidates"])
    return text + " " + (t("wg.wrong_gateway_pick", names=names) if names else t("wg.wrong_gateway_pair", node=place["node"]["name"]))


async def gateway_host(panel: Any, srv: dict) -> tuple[dict, dict] | None:
    """Węzeł i kontener, w którym działa bramka serwera (po ID kontenera, który bramka podaje o sobie)."""
    try:
        own = (await _gateway_client(panel, srv).get("/api/update", timeout=10)).get("container")
    except Exception:  # noqa: BLE001
        own = None
    if not own:
        return None
    for node in panel.db.all("nodes"):
        if node["status"] != "paired":
            continue
        try:
            containers = await panel.node_client(node).get("/api/containers", timeout=15)
        except Exception:  # noqa: BLE001 — węzeł offline: szukamy dalej
            continue
        for c in containers:
            if c["id"].startswith(own) or own.startswith(c["id"]):
                return node, c
    return None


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
    node, container = found
    origin = srv.get("origin") or {}
    if origin.get("kind") == "wg-easy" and origin.get("node_id") and node["id"] != origin["node_id"]:
        place = await placement(panel, srv) or {"node": panel.node(origin["node_id"]) or {"name": "?"}, "candidates": []}
        raise JobFailed(wrong_gateway_text(panel, srv, place, gateway_node=node["name"]))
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
