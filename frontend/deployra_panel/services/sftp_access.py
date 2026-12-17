"""Adres SFTP dla użytkownika i jego publiczny port.

SFTP nie przejdzie przez proxy HTTPS, więc potrzebuje portu — ale jednego na całą Deployrę: bramka przekazuje go do
wspólnego wejścia w panelu (`sftp_gate`), a tam login wybiera węzeł. Port ustawia się w panelu, bo dostawcy
przepuszczają różne. Węzeł z publicznym adresem działa też bez wspólnego wejścia: klient łączy się z nim wprost.
"""

from __future__ import annotations

import asyncio
import ipaddress
from typing import Any
from urllib.parse import urlsplit

from loguru import logger

from deployra_common.schemas import Stream

from ..i18n import t
from . import proxy_state

SETTING = "sftp_entry_port"
DEFAULT_PORT = 22200
RESERVED = (80, 443, 2751, 51820, 51821)
_LOCK = asyncio.Lock()


def is_public(host: str | None) -> bool:
    """Czy z adresem połączy się komputer spoza tunelu i sieci lokalnej."""
    host = (host or "").strip("[]").lower()
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        return "." in host and not host.endswith((".local", ".lan", ".internal", ".localhost"))


# --- wspólne wejście ------------------------------------------------------------------------


def entry_gateway(panel: Any) -> dict | None:
    """Bramka z publicznym adresem, która wystawia wspólne wejście."""
    edge = panel.edge_row()
    linked = bool(edge and edge.get("secret"))  # z bramką brzegową hub nie wystawia niczego publicznie
    for gw in [panel.edge(), *panel.gateways()]:
        if gw and gw.get("secret") and is_public(gw.get("public_host")) and not (linked and gw.get("role") == "hub"):
            return gw
    return None


def entry_port(panel: Any) -> int | None:
    return int(panel.db.setting(SETTING) or 0) or None


def panel_host(panel: Any) -> str:
    """Adres panelu widziany z bramki: ten, pod którym bramka już serwuje domenę panelu, inaczej jak przy logowaniu."""
    from .forward_auth import panel_auth

    domain = str(panel.db.setting("panel_domain") or "").strip().lower()
    for site in panel.db.all("sites") if domain else []:
        target = site.get("target") or {}
        if domain in (site.get("domains") or []) and target.get("host") and int(target.get("port") or 0) == panel.config.port:
            return str(target["host"]).strip("[]")
    auth = panel_auth(panel)
    return (urlsplit(auth.base).hostname if auth else None) or "127.0.0.1"


def entry_stream(panel: Any, gateway_id: int | None) -> Stream | None:
    """Stream wspólnego wejścia dla podanej bramki (id 0 — nie ma go w tabeli `streams`)."""
    port, gate, gateway = entry_port(panel), getattr(panel, "sftp_gate", None), entry_gateway(panel)
    if not port or not gate or not gateway or (gateway_id is not None and gateway["id"] != gateway_id):
        return None
    return Stream(id=0, listen_port=port, upstream_host=panel_host(panel), upstream_port=gate.port)


async def start_gate(panel: Any) -> None:
    """Uruchamia serwer wspólnego wejścia (asyncssh ładujemy dopiero, gdy jest potrzebny)."""
    host = panel.config.host
    if host not in ("0.0.0.0", "::"):  # panel tylko lokalnie albo w tunelu: wystarczy adres, z którym łączy się bramka
        host = panel_host(panel)
    current = getattr(panel, "sftp_gate", None)
    if current and current.host == host:
        return
    from .sftp_gate import SftpGate

    await stop_gate(panel)  # adres panelu w tunelu się zmienił
    gate = SftpGate(panel)
    await gate.start(host, panel.config.sftp_port)
    panel.sftp_gate = gate


async def boot(panel: Any) -> None:
    """Start panelu: wejście włączone wcześniej wstaje razem z nim."""
    if not entry_port(panel):
        return
    try:
        await start_gate(panel)
    except OSError as exc:
        logger.error(f"SFTP: {exc}")


async def stop_gate(panel: Any) -> None:
    gate, panel.sftp_gate = getattr(panel, "sftp_gate", None), None
    if gate:
        await gate.stop()


async def _accepts(host: str | None, port: int, banner: bytes = b"", timeout: float = 4) -> bool:
    writer = None
    try:
        async with asyncio.timeout(timeout):
            reader, writer = await asyncio.open_connection((host or "").strip("[]"), port)
            return not banner or (await reader.read(len(banner))) == banner
    except (OSError, TimeoutError):
        return False
    finally:
        if writer:
            writer.close()


async def responds(host: str, port: int) -> bool:
    """Czy pod adresem przedstawia się serwer SSH (samo połączenie nie wystarcza: nginx przyjmie je także bez celu)."""
    return await _accepts(host, port, b"SSH-")


async def port_busy(gateway: dict, port: int) -> bool:
    """Czy na bramce już coś słucha. nginx przyjąłby zajęty port w teście, a potem nie przeładował żadnej zmiany."""
    hosts = {gateway.get("public_host"), urlsplit(gateway.get("api_url") or "").hostname}
    return any(await asyncio.gather(*(_accepts(h, port, timeout=3) for h in hosts if h)))


async def open_entry(panel: Any, port: int | None = None) -> None:
    """Włącza wspólne wejście albo zmienia jego port. Rzuca ValueError z powodem dla użytkownika."""
    async with _LOCK:
        old = entry_port(panel)
        port = port or old or DEFAULT_PORT
        gateway = entry_gateway(panel)
        if not gateway:
            raise ValueError(t("apps.sftp_no_gateway"))
        if not 1 <= port <= 65535 or port in RESERVED:
            raise ValueError(t("msg.port_reserved"))
        if any(row["listen_port"] == port for row in panel.db.all("streams")):
            raise ValueError(t("msg.port_used"))
        if port != old and await port_busy(gateway, port):
            raise ValueError(t("apps.sftp_port_busy", port=port))
        try:
            await start_gate(panel)
        except OSError as exc:
            raise ValueError(t("apps.sftp_gate_failed", port=panel.config.sftp_port, error=exc)) from exc
        panel.db.set_setting(SETTING, port)
        result = await proxy_state.push(panel)
        if result.get("status") == "rejected":
            panel.db.set_setting(SETTING, old or 0)
            await proxy_state.push(panel)
            raise ValueError(t("msg.nginx_rejected", error=result.get("message")))
        if not result.get("ok", True):
            raise ValueError(str(result.get("message") or result.get("status")))


async def close_entry(panel: Any) -> dict:
    async with _LOCK:
        panel.db.set_setting(SETTING, 0)
        await stop_gate(panel)
        return await proxy_state.push(panel)


def forget(panel: Any) -> None:
    """Zmiana kont w panelu — wspólne wejście ma zapytać węzły od nowa."""
    if getattr(panel, "sftp_gate", None):
        panel.sftp_gate.forget()


# --- adres dla użytkownika ------------------------------------------------------------------


def _direct_host(panel: Any, node: dict) -> str | None:
    """Adres samego węzła: ten, którego używa bramka, a dla węzła obok panelu jego adres w sieci lokalnej."""
    host = panel.node_upstream_host(node)
    if not host or host == "127.0.0.1":
        host = (node.get("info") or {}).get("ip") or host or urlsplit(node.get("api_url") or "").hostname
    return host


def address(panel: Any, node: dict, port: int) -> dict[str, Any]:
    """Adres dla klienta SFTP: {host, port, public, shared, can_open}."""
    gateway, entry = entry_gateway(panel), entry_port(panel)
    if gateway and entry:
        return {"host": gateway["public_host"], "port": entry, "public": True, "shared": True, "can_open": False}
    direct = _direct_host(panel, node)
    public = node["transport"] != "tunnel" and is_public(direct)
    return {"host": direct or node["name"], "port": port, "public": public, "shared": False, "can_open": bool(gateway) and not public}
