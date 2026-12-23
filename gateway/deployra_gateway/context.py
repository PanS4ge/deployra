"""Kontekst bramki i logika synchronizacji / dołączania."""

from __future__ import annotations

import base64
import time
from typing import Any

from fastapi import Request
from loguru import logger

from deployra_common import pairing, wg
from deployra_common.hmac_auth import NonceCache
from deployra_common.i18n import tr
from deployra_common.jobs import JobRegistry
from deployra_common.schemas import ProxyState
from deployra_common.server import SignatureGuard
from deployra_common.updates import UpdateAgent

from . import __version__, certs, nginx_driver
from .config import Config
from .nginx_ctl import ApplyResult, NginxControl
from .state import State
from .wg_hub import Hub

PANEL_CONTEXT = "panel-gateway"


class Gate:
    """Ogranicza zgadywanie kodów i tokenów."""

    def __init__(self, limit: int = 10, lockout: int = 600) -> None:
        self.limit, self.lockout = limit, lockout
        self.failures, self.locked_until = 0, 0.0

    def check(self) -> None:
        if time.time() < self.locked_until:
            raise PermissionError(tr("gw.locked"))

    def fail(self) -> None:
        self.failures += 1
        if self.failures >= self.limit:
            self.failures, self.locked_until = 0, time.time() + self.lockout


class Context:
    def __init__(self, config: Config, wg_control: wg.WgControl | None = None) -> None:
        self.config = config
        config.ensure_dirs()
        self.state = State(config.data_dir / "state.json")
        self.hub = Hub(config, self.state, wg_control)
        from .edge import EdgeTunnel

        self.edge = EdgeTunnel(config, self.state, wg_control) if config.edge else None
        from .wg_external import ExternalTunnels

        self.external = ExternalTunnels(config, self.state)
        from .wg_server import WgServer

        self.wg_server = WgServer(config, self.state, self.external)
        self.nginx = NginxControl(config.nginx_dir, config.nginx_reload, config.reload_timeout)
        self.jobs = JobRegistry(origin=f"wg {__version__}")
        self.guard = SignatureGuard(lambda key: self.state.panel_secret if key == "panel" else None, NonceCache())
        self.gate = Gate()
        self.updates = UpdateAgent(config.update_dir)
        self.last_apply: dict[str, Any] | None = None
        from .activity import Activity
        from .analytics import Analytics
        from .cloudflared import Cloudflared

        from .bans import Bans, BanWall
        from .geoip import GeoIP
        from .ipwatch import IpWatch

        self.analytics = Analytics(config.data_dir, bytes.fromhex(self.state.get("analytics_secret")))
        self.activity = Activity()
        self.cloudflared = Cloudflared(self.state, config.cloudflared_bin)
        self.ipwatch = IpWatch(config.data_dir, config.ip_retention_days)
        self.geoip = GeoIP(config.data_dir, config.geoip)
        self.bans = Bans(self.state, protected=[config.wg_subnet])
        self.banwall = BanWall(config.ban_firewall)
        from .watchdog import Watchdog

        self.watchdog = Watchdog(config.data_dir / "watchdog.json", lambda: bool(self.state.panel_secret))

    # --- synchronizacja z panelem -------------------------------------------------

    def ensure_pairing_code(self) -> str | None:
        if self.state.panel_secret:
            return None
        code = self.state.get("pairing_code")
        if not code:
            code = pairing.new_code()
            self.state.update(pairing_code=code)
        return code

    def reset_pairing(self) -> str:
        code = pairing.new_code()
        self.state.update(panel_secret=None, pairing_code=code)
        self.watchdog.clear()  # poprzedni panel nie ma już czego tu pilnować
        return code

    def pair_panel(self, body: dict) -> dict:
        if self.state.panel_secret:
            raise LookupError(tr("gw.already_synced"))
        code = self.state.get("pairing_code")
        if not code:
            raise LookupError(tr("gw.not_waiting"))
        self.gate.check()
        try:
            request = pairing.unseal(code, body, "pair-gateway")
            if not wg.valid_key(request.get("x25519", "")):
                raise ValueError
        except ValueError:
            self.gate.fail()
            raise PermissionError(tr("gw.bad_code")) from None
        tunnel = None
        if request.get("wg_public_key") and not self.edge and not self.config.pure:  # bramka brzegowa nie jest hubem — panel ma tunel z hubem
            address = self.hub.add_peer("panel", "panel", str(request.get("name") or "Deployra")[:40], request["wg_public_key"])
            tunnel = self.hub.tunnel_config(address).model_dump()
        private, public = pairing.new_keypair()
        secret = pairing.derive_secret(private, request["x25519"], code, PANEL_CONTEXT)
        self.state.update(panel_secret=base64.b64encode(secret).decode(), pairing_code=None)
        logger.success(tr("gw.log.synced"))
        return pairing.seal(
            code,
            {
                "kind": "pair-gateway-ok",
                "nonce": request.get("nonce"),
                "x25519": public,
                "tunnel": tunnel,
                "gateway": self.public_info(),
            },
        )

    @property
    def api_url(self) -> str:
        if self.edge and self.edge.address:
            return f"http://{self.edge.address}:{self.config.api_port}"
        return self.config.api_url

    def public_info(self) -> dict:
        role = "proxy" if self.config.pure else ("edge" if self.edge else "hub")
        return {
            "role": role,
            "tunnel_address": self.edge.address if self.edge else (None if self.config.pure else self.config.hub_address),
            "version": __version__,
            "public_host": self.config.public_host,
            "wg_port": None if self.config.pure else self.config.wg_port,
            "bootstrap_port": self.config.bootstrap_port,
            "subnet": None if self.config.pure else self.config.wg_subnet,
            "hub_address": None if self.config.pure else self.config.hub_address,
            "hub_public_key": None if self.config.pure else self.hub.public_key,
            "api_url": self.api_url,
            "wg_enabled": not self.config.pure,
            "http3": self.http3_capable(),
        }

    # --- dołączanie węzłów ----------------------------------------------------------

    def register_token(self, token_id: str, join_secret: str, name: str, lan_subnets: list[str], ttl_minutes: int, kind: str = "node") -> dict:
        if self.edge:
            raise LookupError(tr("gw.edge.not_hub"))
        if self.config.pure:
            raise LookupError(tr("gw.err.no_wireguard", default="Ta bramka ma wyłączony WireGuard (brak możliwości dołączania przez tunel)."))
        if not token_id.isalnum() or len(token_id) > 32 or len(join_secret) < 16 or kind not in ("node", "edge"):
            raise ValueError(tr("gw.bad_token"))
        for subnet in lan_subnets:
            wg.WgPeer(self.hub.public_key, [subnet])  # walidacja podsieci
        entry = {
            "join_secret": join_secret,
            "name": name[:60],
            "lan_subnets": lan_subnets if kind == "node" else [],
            "kind": kind,
            "expires": time.time() + ttl_minutes * 60,
            "used_by": None,
        }
        self.state.mutate("join_tokens", lambda tokens: {**(tokens or {}), token_id: entry})
        return {"id": token_id, "expires": entry["expires"]}

    def drop_token(self, token_id: str) -> None:
        self.state.mutate("join_tokens", lambda tokens: {k: v for k, v in (tokens or {}).items() if k != token_id})

    def join_node(self, body: dict) -> dict:
        self.gate.check()
        if self.config.pure:
            raise LookupError(tr("gw.err.no_wireguard", default="Ta bramka ma wyłączony WireGuard."))
        token_id = str(body.get("token_id", ""))
        token = self.state.get("join_tokens", {}).get(token_id)
        if not token:
            self.gate.fail()
            raise PermissionError(tr("gw.unknown_token"))
        try:
            request = pairing.unseal(token["join_secret"], body, "join")
        except ValueError:
            self.gate.fail()
            raise PermissionError(tr("srv.pair.bad_token")) from None
        public_key = request.get("wg_public_key", "")
        if token["used_by"] and token["used_by"] != public_key:
            raise LookupError(tr("gw.token_used"))
        if not token["used_by"] and time.time() > token["expires"]:
            raise PermissionError(tr("gw.token_expired"))
        kind = token.get("kind", "node")
        address = self.hub.add_peer(token_id, kind, token["name"] or str(request.get("name", ""))[:60], public_key, token["lan_subnets"])

        def mark(tokens: dict) -> dict:
            tokens[token_id] = {**tokens[token_id], "used_by": public_key, "joined_at": time.time()}
            return tokens

        self.state.mutate("join_tokens", mark)
        logger.success(tr("gw.log.node_joined", name=token["name"], address=address))
        return pairing.seal(
            token["join_secret"],
            {
                "kind": "join-ok",
                "nonce": request.get("nonce"),
                "tunnel": self.hub.tunnel_config(address).model_dump(),
                "lan_subnets": token["lan_subnets"],
            },
        )

    # --- proxy ------------------------------------------------------------------------

    def http3_capable(self) -> bool:
        """Czy nginx ma `--with-http_v3_module` — kontener nginx zapisuje to do base/http3 przy starcie (brak pliku = nie)."""
        try:
            return (self.config.nginx_dir / "base" / "http3").read_text(encoding="utf-8").strip() == "1"
        except OSError:
            return False

    def apply_proxy(self, proxy: ProxyState | None = None) -> ApplyResult:
        if proxy is None:
            stored = self.state.get("proxy_state")
            proxy = ProxyState.model_validate(stored) if stored else ProxyState()
        self._listen_for_wake(proxy)  # przed przeładowaniem: pierwsze wejście może przyjść zaraz po nim
        files = nginx_driver.render(
            proxy, lambda cid: certs.is_ready(self.config.certs_dir, cid), self.config.ipv6, bans=self.bans.nets(), http3=self.http3_capable(),
            networks=self.geoip.networks,
        )  # fmt: skip
        result = self.nginx.apply(files)
        if result.status != "rejected":
            self.state.update(proxy_state=proxy.model_dump(mode="json"))
        else:
            self._listen_for_wake(ProxyState.model_validate(self.state.get("proxy_state") or {}))
        self.last_apply = {"ok": result.ok, "status": result.status, "message": result.message, "at": time.time()}
        return result


    def _listen_for_wake(self, proxy: ProxyState) -> None:
        self.activity.set_asleep(d for site in proxy.sites if site.enabled and site.asleep for d in site.domains)

    def country_rules_waiting(self) -> bool:
        """Któryś host ma blokadę krajów, a lista sieci pochodzi ze starej bazy albo jeszcze jej nie ma."""
        sites = (self.state.get("proxy_state") or {}).get("sites") or []
        wanted = any((site.get("guard") or {}).get("countries") for site in sites)
        return wanted and self.geoip.enabled and self.geoip.path("country").is_file() and not self.geoip.networks_ready()

    def apply_bans(self) -> ApplyResult:
        """Bany zmienione: nowy plik geo dla nginx + zestawy ipset."""
        result = self.apply_proxy()
        self.banwall.sync(self.bans.nets())
        return result


def get_ctx(request: Request) -> Context:
    return request.app.state.ctx
