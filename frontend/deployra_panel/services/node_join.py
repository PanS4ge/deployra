"""Dodawanie węzła jednym poleceniem, także poza hubem Deployra-WG: panel wymyśla kod parowania, wpisuje go w gotowy
skrypt i sam dokańcza parowanie, gdy węzeł zacznie odpowiadać — nikt nie przepisuje kodu z logów.

Dwa rodzaje serwerów:
- z własnym adresem (`create_direct`) — panel łączy się z API węzła wprost;
- bez publicznego adresu albo bez internetu (`create_behind_wg`) — serwer staje się klientem serwera WireGuard z zakładki
  „WireGuard”: domena → DNS → Deployra ← WireGuard ← serwer, a w drugą stronę (opcjonalnie) wychodzi tędy do internetu.
"""

from __future__ import annotations

import asyncio
import re
import shlex
from typing import Any
from urllib.parse import quote, urlparse

import httpx
from loguru import logger

from deployra_common import pairing
from deployra_common.client import RemoteError

from ..db import now
from ..i18n import lang, t
from . import external_wg, sync, wireguard

IFACE = "wgdeployra"
DOCKER_URL = "https://get.docker.com"


def open_ports(text: str) -> list[int]:
    """„20101, 30101” albo „40000-40009” → numery po kolei; z zakresu wystarczą dwa pierwsze."""
    out: list[int] = []
    for low, high in re.findall(r"(\d+)(?:\s*[-–]\s*(\d+))?", text):
        out += range(int(low), min(int(high or low), int(low) + 1) + 1)
    if any(not 1 <= port <= 65535 for port in out) or (text.strip() and not out):
        raise ValueError(t("nodes.ingress.bad_port"))
    return list(dict.fromkeys(out))


def all_ports(text: str | None) -> list[int]:
    """Cała lista otwartych portów z zakresami; pusta = dostawca nic nie blokuje."""
    out: list[int] = []
    for low, high in re.findall(r"(\d+)(?:\s*[-–]\s*(\d+))?", text or ""):
        out += range(int(low), min(int(high or low), 65535) + 1)
    return list(dict.fromkeys(p for p in out if 1 <= p <= 65535))


def free_for_apps(node: dict) -> list[int] | None:
    """Otwarte porty węzła, które można dać aplikacjom: bez portu samego węzła i wspólnego wejścia stron. None = bez ograniczeń."""
    ports = all_ports(node.get("open_ports"))
    used = {urlparse(node.get("api_url") or "").port or external_wg.NODE_PORT, node.get("ingress_port"), node.get("relay_port")}
    return [p for p in ports if p not in used] if ports else None


def create_direct(panel: Any, name: str, address: str, gateway_id: int | None = None, ports: str = "") -> int:
    """`ports` — gdy dostawca otwiera tylko kilka portów: pierwszy dostaje węzeł, drugi wejście wspólne dla wszystkich stron.
    Port dopisany do adresu jest portem węzła."""
    found = open_ports(ports)
    base = sync._base_url(address, found[0] if found else external_wg.NODE_PORT)
    host = urlparse(base).hostname
    entry = next((port for port in found if port != urlparse(base).port), None)
    if found and entry is None:
        raise ValueError(t("join.ports_one"))
    return panel.db.insert(
        "nodes", name=name.strip()[:60] or host, transport="direct", api_url=base, status="pending", proxy_address=host,
        open_ports=ports.strip() or None, ingress_port=entry,  # bez sekretu = zaplanowane; włącza je open_entry po sparowaniu
        gateway_id=gateway_id or None, pair_secret=panel.sealer.seal(pairing.new_code(groups=6)), created_at=now(),
    )  # fmt: skip


def open_entry(panel: Any, node: dict) -> Any:
    """Po sparowaniu: zaplanowane wejście węzła (jeden port na wszystkie strony). Pobiera obraz nginx, więc jako zadanie."""
    from . import node_ingress

    if not node.get("ingress_port") or node.get("ingress_secret"):
        return None
    port = int(node["ingress_port"])

    async def work(job: Any) -> Any:
        try:
            result = await node_ingress.enable(panel, node, port)
        except Exception:
            panel.db.update("nodes", node["id"], ingress_port=None)  # inaczej ustawienia pokazywałyby wejście, którego nie ma
            raise
        job.log(t("join.entry_done", port=port))
        return result

    return panel.jobs.start("node", t("join.entry_job", port=port, node=node["name"]), work)


def create_behind_wg(panel: Any, srv: dict, name: str, internet: bool = True) -> int:
    """Klient na serwerze WireGuard + węzeł pod jego adresem. `internet` — cały ruch serwera wychodzi przez bramkę (NAT)."""
    name = " ".join(name.split())[:60]
    if not name:
        raise ValueError(t("wg.err_name"))
    if not srv.get("nat", 1):
        internet = False
    cid = wireguard.create_client(panel, srv, name)
    panel.db.update("wg_clients", cid, keepalive=25, client_dns=[], client_allowed_ips=["0.0.0.0/0"] if internet else [srv["ipv4_cidr"]])
    client = panel.db.get("wg_clients", cid)
    node_id = external_wg.create(panel, name, client["ipv4"], srv["ipv4_cidr"])
    conf = {**panel.node(node_id)["external_wg"], "server": srv["id"], "client": cid, "internet": internet}
    panel.db.update("nodes", node_id, external_wg=conf, pair_secret=panel.sealer.seal(pairing.new_code(groups=6)))
    return node_id


def pending(node: dict) -> bool:
    """Węzeł z gotowym skryptem, który czeka na pierwsze uruchomienie (token huba ma własną stronę)."""
    return node["status"] != "paired" and node["transport"] == "direct" and bool(node.get("pair_secret"))


async def _wg_conf(panel: Any, node: dict) -> tuple[dict, str] | None:
    conf = node.get("external_wg") or {}
    srv = wireguard.server(panel, conf["server"]) if conf.get("server") else None
    client = panel.db.get("wg_clients", conf["client"]) if conf.get("client") else None
    if not srv or not client:
        return None
    if conf.get("internet") and srv.get("host"):  # serwer bez internetu nie ma też DNS-u — adres serwera VPN wpisujemy liczbowo
        ips = sorted(ip for ip in await _resolve(srv["host"]) if ":" not in ip)
        srv = {**srv, "host": ips[0]} if ips else srv
    text = wireguard.client_conf(panel, {**srv, "ipv6_cidr": None}, client)
    if text and conf.get("internet"):
        # połączenia przychodzące pod dotychczasowy adres (SSH!) odpowiadają starą trasą, nie tunelem
        rules = [
            "PreUp = S=$(ip -4 route get 1.1.1.1 2>/dev/null | sed -n 's/.* src \\([0-9.]*\\).*/\\1/p'); [ -z \"$S\" ] || ip -4 rule add from $S lookup main priority 100",
            "PostDown = ip -4 rule del priority 100 2>/dev/null || true",
        ]
        text = text.replace("\n\n[Peer]", "\n" + "\n".join(rules) + "\n\n[Peer]", 1)
    return (srv, text) if text else None


async def _resolve(host: str) -> set[str]:
    from .site_doctor import resolve

    return await resolve(host)


def _docker_run(panel: Any, node: dict) -> str:
    images = (panel.db.setting("image_prefix") or sync.DEFAULT_IMAGES).strip().rstrip("-")
    url = urlparse(node["api_url"])
    env = {"DEPLOYRA_NAME": node["name"], "DEPLOYRA_LANG": lang(), "DEPLOYRA_PAIR_CODE": panel.sealer.unseal(node["pair_secret"])}
    if url.port and url.port != external_wg.NODE_PORT:
        env["DEPLOYRA_API_PORT"] = str(url.port)
    if node.get("external_wg"):
        env["DEPLOYRA_API_BIND"] = node["external_wg"]["address"]  # API tylko w tunelu
    lines = [
        "docker run -d --name deployra-backend --restart unless-stopped --network host --memory 192m",
        "  --label deployra.system=backend --log-opt max-size=5m --log-opt max-file=2",
        *[f"  -e {shlex.quote(f'{key}={value}')}" for key, value in env.items()],
        "  -v /var/run/docker.sock:/var/run/docker.sock -v /var/lib/deployra:/var/lib/deployra -v /srv/deployra:/srv/deployra",
        f"  {images}-backend:latest",
    ]
    return " \\\n".join(lines) + "\n"


async def vpn_file(panel: Any, node: dict) -> tuple[str, str] | None:
    """(ścieżka na serwerze, treść) samego pliku VPN — np. do wgrania na serwer całkiem bez internetu."""
    tunnel = await _wg_conf(panel, node)
    return (f"/etc/wireguard/{IFACE}.conf", tunnel[1]) if tunnel else None


async def script(panel: Any, node: dict) -> str:
    """Całość do jednego wklejenia w terminalu (root). Ponowne uruchomienie niczego nie psuje."""
    parts = []
    tunnel = await _wg_conf(panel, node)
    if tunnel:
        srv, text = tunnel
        gateway_ip = wireguard.server_address(srv["ipv4_cidr"]).split("/")[0]
        parts.append(f"""# {t("join.c_wg")}
command -v wg-quick >/dev/null || (apt-get update && apt-get install -y wireguard-tools iproute2 iptables) || dnf install -y wireguard-tools || apk add wireguard-tools
mkdir -p /etc/wireguard
(umask 077; cat > /etc/wireguard/{IFACE}.conf) <<'DEPLOYRA'
{text}DEPLOYRA
systemctl enable wg-quick@{IFACE} 2>/dev/null || true
systemctl restart wg-quick@{IFACE} 2>/dev/null || {{ wg-quick down {IFACE} 2>/dev/null; wg-quick up {IFACE}; }}
ping -c 2 -W 5 {gateway_ip} >/dev/null && echo {shlex.quote("✔ " + t("join.c_wg_ok"))} || echo {shlex.quote("✖ " + t("join.c_wg_fail", endpoint=wireguard.endpoint(srv)))}
""")  # fmt: skip
        if (node.get("external_wg") or {}).get("internet"):
            parts.append(f"""# {t("join.c_dns")}
getent hosts ghcr.io >/dev/null || {{ cp -L /etc/resolv.conf /etc/resolv.conf.deployra 2>/dev/null; rm -f /etc/resolv.conf; echo 'nameserver 1.1.1.1' > /etc/resolv.conf; }}
""")
    parts.append(f"""# {t("join.c_docker")}
command -v docker >/dev/null || command -v curl >/dev/null || {{ apt-get update && apt-get install -y curl; }}
command -v docker >/dev/null || curl -fsSL {DOCKER_URL} | sh
""")
    parts.append(f"# {t('join.c_node')}\ndocker rm -f deployra-backend 2>/dev/null || true\n" + _docker_run(panel, node))
    return "\n".join(parts)


async def try_pair(panel: Any, node: dict) -> str:
    """`paired` — gotowe, `waiting` — jeszcze nie odpowiada, `rejected` — działa tam węzeł z innym kodem (np. starsza
    wersja): panel przestaje próbować, żeby nie zablokować parowania, i prosi o kod z logów."""
    if node["status"] == "paired":
        return "paired"
    if not node.get("pair_secret"):
        return "rejected"
    try:
        await asyncio.wait_for(sync.pair_node(panel, node), 15)
        return "paired"
    except PermissionError:
        panel.db.update("nodes", node["id"], pair_secret=None)
        return "rejected"
    except RemoteError as exc:
        if exc.status in (401, 403, 409):
            panel.db.update("nodes", node["id"], pair_secret=None)
            return "rejected"
        return "waiting"
    except (httpx.HTTPError, asyncio.TimeoutError, LookupError):
        return "waiting"


async def pair_pending(panel: Any) -> int:
    done = 0
    for node in panel.db.fetchall("SELECT * FROM nodes WHERE transport = 'direct' AND status = 'pending' AND pair_secret IS NOT NULL"):
        try:
            done += await try_pair(panel, node) == "paired"
        except Exception as exc:  # noqa: BLE001 — jeden węzeł nie zatrzymuje pozostałych
            logger.warning(f"parowanie węzła {node['name']}: {type(exc).__name__}: {exc}")
    return done


def gateway_to_connect(panel: Any, node: dict) -> dict | None:
    """Bramka, przez którą panel i domeny mają dojść do węzła, a która nie jest jego serwerem WireGuard."""
    conf = node.get("external_wg") or {}
    srv = wireguard.server(panel, conf["server"]) if conf.get("server") else None
    gateway = (panel.gateway_by_id(node["gateway_id"]) if node.get("gateway_id") else panel.edge()) or panel.gateway()
    return gateway if srv and gateway and gateway["id"] != srv["gateway_id"] else None


async def connect_gateway(panel: Any, node: dict) -> str:
    """Dodaje tę bramkę jako klienta serwera WireGuard i od razu zestawia tunel (trasa tylko do jego podsieci)."""
    gateway = gateway_to_connect(panel, node)
    client = panel.client_for_gateway(gateway) if gateway else None
    if not client:
        raise LookupError(t("extwg.no_gateway"))
    srv = wireguard.server(panel, node["external_wg"]["server"])
    label = f"Deployra · {gateway['name']}"
    known = next((c for c in wireguard.clients(panel, srv["id"]) if c["name"] == label and c.get("private_key")), None)
    cid = known["id"] if known else wireguard.create_client(panel, srv, label)
    panel.db.update("wg_clients", cid, keepalive=25, client_dns=[], client_allowed_ips=[srv["ipv4_cidr"]], enabled=1)
    error = await wireguard.sync_if_active(panel, srv)
    if error:
        raise LookupError(t("wg.sync_failed", error=error))
    text = wireguard.client_conf(panel, {**srv, "ipv6_cidr": None}, panel.db.get("wg_clients", cid))
    result = await client.put(f"/api/external-wg/{quote(f'wgsrv-{srv["id"]}', safe='')}",
                              json={"config": text, "routes": [srv["ipv4_cidr"]], "label": srv["name"]})  # fmt: skip
    if result.get("error"):
        raise LookupError(t("extwg.saved_down", name=srv["name"], error=result["error"]))
    return gateway["name"]
