"""Serwer WireGuard dla klientów (zastępstwo wg-easy): telefony, laptopy, serwery w domu, inne bramki.

Panel jest źródłem prawdy (klienci, klucze, wygasanie) i wysyła tu gotowy stan: klucz serwera, adresy, port
i listę peerów. Bramka podnosi interfejs (wg-quick) z NAT do internetu i przekazywaniem między klientami, a przy
zmianie samych peerów robi `wg syncconf` — dodanie lub wyłączenie klienta nie zrywa sesji pozostałych.
Stan leży w wolumenie bramki, więc interfejs wstaje sam po restarcie.

Jeśli ta bramka była dotąd KLIENTEM tego samego serwera (zewnętrzny tunel z tym samym kluczem serwera), na czas
pracy serwera ten tunel jest zdejmowany, a po wyłączeniu serwera — przywracany.
"""

from __future__ import annotations

import ipaddress
import os
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from loguru import logger

from deployra_common import wg

NAME = re.compile(r"^wg[a-z0-9_-]{1,13}$")
KEY = "wg_server"


def _net(cidr: str) -> str:
    return str(ipaddress.ip_interface(cidr).network)


def net_admin(proc: Path = Path("/proc")) -> bool | None:
    """Czy proces ma CAP_NET_ADMIN (bit 12 CapEff) — None, gdy nie da się sprawdzić (nie Linux)."""
    try:
        match = re.search(r"^CapEff:\s*([0-9a-fA-F]+)", (proc / "self" / "status").read_text(encoding="utf-8"), re.M)
    except OSError:
        return None
    return bool(int(match.group(1), 16) >> 12 & 1) if match else None


REASONS = {
    "no_tools": "wg / wg-quick missing in the gateway image",
    "disabled": "the WireGuard server is turned off in this gateway (DEPLOYRA_WG_SERVER=0)",
    "no_net_admin": "the gateway container has no NET_ADMIN capability — add `cap_add: [NET_ADMIN]` to the gateway service and recreate it",
}


class WgServer:
    def __init__(self, config: Any, state: Any, external: Any = None, control_factory: Callable[[str], wg.WgControl] | None = None,
                 capability: Callable[[], bool | None] = net_admin) -> None:  # fmt: skip
        self.config = config
        self.state = state
        self.external = external
        self.control_factory = control_factory or (lambda name: wg.WgControl(name))
        self.capability = capability

    # --- stan -------------------------------------------------------------------------------------

    def get(self) -> dict[str, Any] | None:
        return self.state.get(KEY) or None

    def _active(self) -> bool:
        return self.unavailable_code() is None

    def unavailable_code(self) -> str | None:
        """Czemu ta bramka nie może być serwerem WireGuard (None = może).

        Serwer dla klientów nie potrzebuje huba: czysta bramka (DEPLOYRA_ROLE=proxy) też nim będzie, jeśli jej kontener
        ma NET_ADMIN — interfejs powstaje w sieci hosta, a jądro hosta ma WireGuarda (jak przy wg-easy)."""
        if not wg.WgControl.tools_available():
            return "no_tools"
        if os.environ.get("DEPLOYRA_WG_SERVER", "").strip().lower() in ("0", "false", "no", "off"):
            return "disabled"
        if not self.config.wg_enabled and self.capability() is False:
            return "no_net_admin"
        return None

    def unavailable_reason(self) -> str | None:
        code = self.unavailable_code()
        return REASONS[code] if code else None

    @staticmethod
    def validate(body: dict[str, Any]) -> dict[str, Any]:
        iface = str(body.get("iface") or "wgsrv0")
        if not NAME.match(iface):
            raise ValueError(f"bad interface name {iface!r}")
        addresses = [str(ipaddress.ip_interface(a.strip())) for a in body.get("addresses") or []]
        if not any(ipaddress.ip_interface(a).version == 4 for a in addresses):
            raise ValueError("server needs an IPv4 address (e.g. 10.8.0.1/24)")
        port = int(body["port"])
        if not 0 < port < 65536:
            raise ValueError("bad port")
        mtu = int(body["mtu"]) if body.get("mtu") else None
        if mtu is not None and not 576 <= mtu <= 9000:
            raise ValueError("bad mtu")
        peers = []
        for p in body.get("peers") or []:
            peer = wg.WgPeer(public_key=p["public_key"], allowed_ips=list(p["allowed_ips"]), preshared_key=p.get("preshared_key") or None,
                             comment=p.get("comment"))  # fmt: skip — walidacja kluczy i sieci
            peers.append({"public_key": peer.public_key, "preshared_key": peer.preshared_key, "allowed_ips": peer.allowed_ips,
                          "comment": peer.comment})  # fmt: skip
        if len({p["public_key"] for p in peers}) != len(peers):
            raise ValueError("duplicate peer public key")
        if not wg.valid_key(body.get("private_key") or ""):
            raise ValueError("bad server private key")
        return {"iface": iface, "private_key": body["private_key"], "addresses": addresses, "port": port, "mtu": mtu,
                "nat": bool(body.get("nat", True)), "enabled": bool(body.get("enabled", True)), "peers": peers}  # fmt: skip

    def put(self, body: dict[str, Any]) -> dict[str, Any]:
        new = self.validate(body)
        old = self.get()
        if body.get("defer"):  # tylko zapis: interfejs wstanie przy następnym starcie kontenera bramki (już w jej własnej sieci)
            self.state.update(**{KEY: {**new, "error": None, "ipv6": None}})
            return {**self.status(), "deferred": True}
        if old and old.get("iface") != new["iface"]:
            self._down(old)
        self.state.update(**{KEY: {**new, "error": None, "ipv6": None}})
        if new["enabled"]:
            self.apply(restart=not old or self._needs_restart(old, new))
        else:
            self._down(new)
        return self.status()

    def set_enabled(self, enabled: bool) -> dict[str, Any]:
        conf = self.get()
        if not conf:
            raise LookupError("no WireGuard server configured")
        self.state.update(**{KEY: {**conf, "enabled": enabled}})
        if enabled:
            self.apply(restart=True)
        else:
            self._down(conf)
        return self.status()

    def remove(self) -> None:
        conf = self.get()
        if conf:
            self._down(conf)
        self.state.update(**{KEY: None})

    @staticmethod
    def _needs_restart(old: dict, new: dict) -> bool:
        keys = ("private_key", "addresses", "port", "mtu", "nat")
        return any(old.get(k) != new.get(k) for k in keys) or not old.get("enabled")

    # --- interfejs --------------------------------------------------------------------------------

    def _interface(self, conf: dict, with_v6: bool = True) -> wg.WgInterface:
        addresses = [a for a in conf["addresses"] if with_v6 or ipaddress.ip_interface(a).version == 4]
        port, up, down = conf["port"], ["sysctl -w net.ipv4.ip_forward=1 || true"], []
        rules = [("FORWARD -i %i -j ACCEPT", 4), ("FORWARD -o %i -j ACCEPT", 4), (f"INPUT -p udp --dport {port} -j ACCEPT", 4)]
        for address in addresses:
            iface = ipaddress.ip_interface(address)
            if conf.get("nat", True):
                rules.append((f"POSTROUTING -t nat -s {iface.network} ! -o %i -j MASQUERADE", iface.version))
            if iface.version == 6:
                up.append("sysctl -w net.ipv6.conf.all.forwarding=1 || true")
                rules += [("FORWARD -i %i -j ACCEPT", 6), ("FORWARD -o %i -j ACCEPT", 6)]
        for rule, version in dict.fromkeys(rules):
            tool = "iptables" if version == 4 else "ip6tables"
            chain, _, rest = rule.partition(" ")
            table = ""
            if rest.startswith("-t nat "):
                table, rest = "-t nat ", rest.removeprefix("-t nat ")
            up.append(f"{tool} {table}-I {chain} {rest}" + (" || true" if version == 6 else ""))
            down.append(f"{tool} {table}-D {chain} {rest} || true")
        return wg.WgInterface(private_key=conf["private_key"], addresses=addresses, listen_port=port, mtu=conf.get("mtu"),
                              post_up=up, post_down=down)  # fmt: skip

    @staticmethod
    def _peers(conf: dict) -> list[wg.WgPeer]:
        return [wg.WgPeer(public_key=p["public_key"], allowed_ips=p["allowed_ips"], preshared_key=p.get("preshared_key"),
                          comment=p.get("comment")) for p in conf["peers"]]  # fmt: skip

    def public_key(self) -> str | None:
        conf = self.get()
        return wg.pubkey(conf["private_key"]) if conf else None

    def _client_tunnels_to_self(self, conf: dict) -> list[str]:
        """Zewnętrzne tunele tej bramki do TEGO serwera (bramka była jego klientem)."""
        if not self.external:
            return []
        mine = wg.pubkey(conf["private_key"])
        return [t["name"] for t in self.external.status() if t.get("server_key") == mine]

    def apply(self, restart: bool = True) -> bool:
        conf = self.get()
        if not conf or not conf.get("enabled"):
            return False
        if reason := self.unavailable_reason():
            self.state.update(**{KEY: {**conf, "error": reason}})
            logger.error(f"WireGuard {conf['iface']}: {reason}")
            return False
        control = self.control_factory(conf["iface"])
        error, ipv6 = None, any(ipaddress.ip_interface(a).version == 6 for a in conf["addresses"])
        for name in self._client_tunnels_to_self(conf):
            self.control_factory(name).down()
            logger.info(f"WireGuard: tunel kliencki {name} zdjęty — ta bramka jest teraz serwerem tej sieci")
        try:
            if restart or not control.is_up():
                try:
                    control.write_conf(wg.render_quick(self._interface(conf), self._peers(conf)))
                    control.up()
                except RuntimeError as exc:
                    if not ipv6:
                        raise
                    logger.warning(f"WireGuard {conf['iface']}: bez IPv6 ({exc})")  # host bez IPv6 — klienci działają po IPv4
                    ipv6 = False
                    control.write_conf(wg.render_quick(self._interface(conf, with_v6=False), self._peers(conf)))
                    control.up()
            else:
                iface = self._interface(conf, with_v6=bool(conf.get("ipv6", True)))
                control.syncconf(wg.render_sync(iface, self._peers(conf)))
                control.write_conf(wg.render_quick(iface, self._peers(conf)))  # na restart bramki
            logger.success(f"WireGuard: serwer {conf['iface']} na porcie {conf['port']}, klientów: {len(conf['peers'])}")
        except (RuntimeError, ValueError) as exc:
            error = str(exc)
            logger.error(f"WireGuard {conf['iface']}: {error}")
        self.state.update(**{KEY: {**conf, "error": error, "ipv6": ipv6 if error is None else conf.get("ipv6")}})
        return error is None

    def _down(self, conf: dict) -> None:
        if self._active():
            self.control_factory(conf["iface"]).down()
            if self.external:
                for name in self._client_tunnels_to_self(conf):
                    self.external.apply(name)  # z powrotem klientem dawnego serwera

    def up_all(self) -> None:
        self.apply(restart=True)

    # --- status -----------------------------------------------------------------------------------

    def status(self) -> dict[str, Any]:
        conf = self.get()
        if not conf:
            return {"configured": False, "available": self.unavailable_code() is None, "unavailable": self.unavailable_reason(),
                    "unavailable_code": self.unavailable_code()}  # fmt: skip
        now = int(time.time())
        live = {p["public_key"]: p for p in self.control_factory(conf["iface"]).dump()} if self._active() else {}
        peers = []
        for p in conf["peers"]:
            info = live.get(p["public_key"], {})
            handshake = info.get("latest_handshake") or 0
            peers.append({"public_key": p["public_key"], "endpoint": info.get("endpoint"), "latest_handshake": handshake or None,
                          "online": bool(handshake and now - handshake < 180), "rx_bytes": info.get("rx_bytes", 0),
                          "tx_bytes": info.get("tx_bytes", 0)})  # fmt: skip
        return {"configured": True, "iface": conf["iface"], "port": conf["port"], "addresses": conf["addresses"], "mtu": conf.get("mtu"),
                "enabled": conf["enabled"], "up": bool(live) or (self._active() and self.control_factory(conf["iface"]).is_up()),
                "public_key": wg.pubkey(conf["private_key"]), "ipv6": conf.get("ipv6"), "error": conf.get("error"),
                "client_tunnels_suspended": self._client_tunnels_to_self(conf) if conf["enabled"] else [], "peers": peers,
                "available": self.unavailable_code() is None, "unavailable": self.unavailable_reason(),
                "unavailable_code": self.unavailable_code(), "pure": not self.config.wg_enabled}  # fmt: skip
