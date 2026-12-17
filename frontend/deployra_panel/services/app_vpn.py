"""Przełącznik „Internet przez WireGuard” aplikacji.

Konfiguracja pochodzi z pliku .conf (dowolny dostawca albo własny serwer) albo z serwera WireGuard prowadzonego przez
Deployrę: wtedy panel sam dodaje aplikację jako klienta, a w internecie widać ją pod publicznym IP bramki.
Ustawienia leżą w opcjach aplikacji (zaszyfrowane razem ze specyfikacją): {on, mode: file|server, conf, client_id}.
Na węzeł trafiają dopiero przy wdrożeniu jako `AppSpec.vpn` — patrz deployra_backend/services/vpn.py.
"""

from __future__ import annotations

import ipaddress
from typing import Any

from deployra_common import wg
from deployra_common.jobs import JobFailed
from deployra_common.schemas import VPN_KINDS, AppSpec, AppVpn

from ..i18n import t
from . import wireguard

SINCE = (4, 2, 0)  # starszy węzeł pominąłby tunel i wypuścił aplikację zwykłym łączem
DEFAULT_DNS = "1.1.1.1"
MAX_CONF = 64 * 1024


def supported(spec: AppSpec) -> bool:
    return spec.source.kind in VPN_KINDS and not spec.source.git_static_dir


def settings(options: dict[str, Any]) -> dict[str, Any]:
    return options.get("vpn") or {}


def enabled(options: dict[str, Any]) -> bool:
    return bool(settings(options).get("on"))


def _ipv4(values: list[str]) -> list[ipaddress.IPv4Address]:
    out = []
    for value in values:
        try:
            out.append(ipaddress.IPv4Address(str(value).partition("/")[0]))
        except ValueError:
            pass  # IPv6 albo domena wyszukiwania
    return out


def from_conf(text: str) -> AppVpn:
    """Plik .conf klienta → sprawdzone pola. AllowedIPs pomijamy: ten przełącznik zawsze kieruje cały ruch do serwera."""
    parsed = wg.parse_client_conf(text)
    addresses = _ipv4(parsed["addresses"])
    if not addresses:
        raise ValueError(t("vpn.need_ipv4"))
    return AppVpn(
        private_key=parsed["private_key"], address=str(addresses[0]), public_key=parsed["peer"]["public_key"],
        preshared_key=parsed["peer"]["preshared_key"], endpoint=parsed["peer"]["endpoint"], mtu=parsed["mtu"],
        dns=[str(ip) for ip in _ipv4(parsed["dns"])[:4]] or [DEFAULT_DNS],
    )  # fmt: skip


# --- klient na serwerze Deployry ------------------------------------------------------------------


def servers(panel: Any) -> list[dict[str, Any]]:
    """Serwery, przez które da się wyjść do internetu: włączone, z adresem i z NAT-em."""
    return [s for s in wireguard.servers(panel) if s["status"] == "active" and s.get("host") and s.get("nat", 1)]


def _from_client(panel: Any, client_id: int | None) -> AppVpn:
    client = panel.db.get("wg_clients", client_id) if client_id else None
    srv = next((s for s in servers(panel) if client and s["id"] == client["server_id"]), None)
    if not client or not srv or not client["enabled"] or wireguard.expired(client) or not client.get("private_key"):
        raise ValueError(t("vpn.client_gone"))
    public = [str(ip) for ip in _ipv4(srv.get("default_dns") or []) if ip.is_global]  # prywatny DNS jest za zaporą internet_only
    return AppVpn(
        private_key=panel.sealer.unseal(client["private_key"]), address=client["ipv4"], public_key=srv["public_key"],
        preshared_key=panel.sealer.unseal(client["psk"]) if client.get("psk") else None, endpoint=wireguard.endpoint(srv),
        mtu=client.get("mtu") or srv.get("mtu"), dns=public[:4] or [DEFAULT_DNS], internet_only=True,
    )  # fmt: skip


async def _drop_client(panel: Any, client_id: int | None) -> None:
    client = panel.db.get("wg_clients", client_id) if client_id else None
    if not client:
        return
    panel.db.delete("wg_clients", client["id"])
    srv = wireguard.server(panel, client["server_id"])
    if srv:
        await wireguard.sync_if_active(panel, srv)  # bramka offline: klient zniknie przy następnej wysyłce stanu


async def _new_client(panel: Any, server_id: int, name: str) -> int:
    srv = next((s for s in servers(panel) if s["id"] == server_id), None)
    if not srv:
        raise ValueError(t("vpn.pick_server"))
    client_id = wireguard.create_client(panel, srv, t("vpn.client_name", name=name))
    try:
        _from_client(panel, client_id)  # np. serwer pod adresem IPv6
        error = await wireguard.sync_if_active(panel, srv)
    except ValueError:
        panel.db.delete("wg_clients", client_id)
        raise
    if error:
        panel.db.delete("wg_clients", client_id)
        raise ValueError(t("wg.sync_failed", error=error))
    return client_id


# --- ustawienia aplikacji -------------------------------------------------------------------------


async def save(panel: Any, app: dict, on: bool, mode: str = "file", conf: str = "", server_id: int = 0) -> bool:
    """Zapisuje przełącznik; zwraca True, gdy coś się zmieniło i aplikację trzeba wdrożyć od nowa."""
    from . import deploy

    spec, options = deploy.load(panel, app)
    old = settings(options)
    if on and not supported(spec):
        raise ValueError(t("vpn.unsupported"))
    if not on:
        new = {**old, "on": False, "client_id": None} if old else {}
    elif mode == "server":
        client = panel.db.get("wg_clients", old["client_id"]) if old.get("client_id") else None
        keep = bool(client and client["server_id"] == server_id and client["enabled"])
        new = {**old, "on": True, "mode": "server", "client_id": client["id"] if keep else await _new_client(panel, server_id, app["name"])}
    else:
        stored = from_conf(conf).model_dump() if conf.strip() else old.get("conf")  # puste pole: zostaje poprzedni plik
        if not stored:
            raise ValueError(t("vpn.need_conf"))
        new = {**old, "on": True, "mode": "file", "conf": stored, "client_id": None}
    if new == old:
        return False
    panel.db.update("apps", app["id"], spec=deploy.store(panel, spec, {**options, "vpn": new}))
    if old.get("client_id") and old["client_id"] != new.get("client_id"):
        await _drop_client(panel, old["client_id"])
    return bool(old.get("on") or on)


def effective(panel: Any, node: dict, spec: AppSpec, options: dict[str, Any]) -> AppSpec:
    """Specyfikacja do wysłania na węzeł: z tunelem, jeśli przełącznik jest włączony."""
    from . import deploy

    current = settings(options)
    if not current.get("on"):
        return spec
    if not supported(spec):
        raise JobFailed(t("vpn.unsupported"))
    if not deploy.node_since(node, SINCE):
        raise JobFailed(t("vpn.old_node", node=node["name"], version=".".join(map(str, SINCE))))
    try:
        vpn = _from_client(panel, current.get("client_id")) if current["mode"] == "server" else AppVpn.model_validate(current["conf"])
    except ValueError as exc:
        raise JobFailed(str(exc)) from exc
    return spec.model_copy(update={"vpn": vpn})


async def forget_app(panel: Any, options: dict[str, Any]) -> None:
    await _drop_client(panel, settings(options).get("client_id"))
