"""Serwer WireGuard dla klientów (zastępstwo wg-easy) — klucze i adresy przeniesione 1:1."""

import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from deployra_common import wg
from deployra_gateway.state import State
from deployra_gateway.wg_external import ExternalTunnels
from deployra_gateway.wg_server import WgServer

SERVER_PRIV, _ = wg.genkey()
SERVER_PUB = wg.pubkey(SERVER_PRIV)
_, PHONE = wg.genkey()
_, LAPTOP = wg.genkey()
PSK = wg.genpsk()


class Runner:
    def __init__(self, ipv6=True):
        self.calls, self.up, self.ipv6 = [], set(), ipv6

    def __call__(self, args, **_):
        self.calls.append(args)
        out, code, err = "", 0, ""
        if args[:2] == ["wg", "show"]:
            code = 0 if args[2] in self.up else 1
            if len(args) == 4 and args[2] in self.up:
                out = f"priv\tpub\t30178\toff\n{PHONE}\t{PSK}\t5.6.7.8:1234\t10.8.0.2/32\t{int(time.time()) - 5}\t100\t200\t0\n"
        elif args[0] == "wg-quick" and args[1] == "up":
            text = Path(args[2]).read_text(encoding="utf-8")
            if not self.ipv6 and "fdcc:" in text:
                return subprocess.CompletedProcess(args, 1, "", "RTNETLINK answers: Permission denied")
            self.up.add(Path(args[2]).stem)
        elif args[0] == "wg-quick" and args[1] == "down":
            self.up.discard(Path(args[2]).stem)
        return subprocess.CompletedProcess(args, code, out, err)


def body(peers=None, **kw):
    return {"iface": "wgsrv0", "private_key": SERVER_PRIV, "addresses": ["10.8.0.1/24", "fdcc:ad94:bacf:61a4::cafe:1/112"],
            "port": 30178, "mtu": 1420, "peers": peers if peers is not None else [
                {"public_key": PHONE, "preshared_key": PSK, "allowed_ips": ["10.8.0.2/32"], "comment": "telefon"}], **kw}  # fmt: skip


@pytest.fixture
def srv(tmp_path, monkeypatch):
    monkeypatch.setattr(wg.WgControl, "tools_available", staticmethod(lambda: True))
    runner = Runner()
    config = SimpleNamespace(wg_enabled=True, wg_iface="wg0", wg_subnet="10.66.0.0/24")
    state = State(tmp_path / "state.json")
    factory = lambda name: wg.WgControl(name, conf_dir=str(tmp_path / "wg"), runner=runner)  # noqa: E731
    ext = ExternalTunnels(config, state, factory)
    return SimpleNamespace(server=WgServer(config, state, ext, factory), ext=ext, runner=runner, state=state, dir=tmp_path / "wg",
                           config=config, factory=factory)  # fmt: skip


def test_server_comes_up_with_same_keys_nat_and_forwarding(srv):
    status = srv.server.put(body())
    conf = (srv.dir / "wgsrv0.conf").read_text(encoding="utf-8")
    assert f"PrivateKey = {SERVER_PRIV}" in conf and "ListenPort = 30178" in conf and "MTU = 1420" in conf
    assert "Address = 10.8.0.1/24, fdcc:ad94:bacf:61a4::cafe:1/112" in conf
    assert f"PresharedKey = {PSK}" in conf and "AllowedIPs = 10.8.0.2/32" in conf
    assert "iptables -t nat -I POSTROUTING -s 10.8.0.0/24 ! -o %i -j MASQUERADE" in conf  # internet dla klientów
    assert "iptables -I FORWARD -i %i -j ACCEPT" in conf and "iptables -I INPUT -p udp --dport 30178 -j ACCEPT" in conf
    assert status["up"] and status["public_key"] == SERVER_PUB and status["peers"][0]["online"]
    assert SERVER_PRIV not in str(status) and PSK not in str(status)


def test_peer_change_uses_syncconf_without_restart(srv):
    srv.server.put(body())
    srv.runner.calls.clear()
    srv.server.put(body(peers=[{"public_key": PHONE, "preshared_key": PSK, "allowed_ips": ["10.8.0.2/32"]},
                               {"public_key": LAPTOP, "allowed_ips": ["10.8.0.3/32"]}]))  # fmt: skip
    assert any(c[:2] == ["wg", "syncconf"] for c in srv.runner.calls)
    assert not any(c[0] == "wg-quick" for c in srv.runner.calls)  # sesje pozostałych klientów nietknięte


def test_host_without_ipv6_falls_back_to_ipv4(srv):
    srv.runner.ipv6 = False
    status = srv.server.put(body())
    assert status["up"] and status["ipv6"] is False and status["error"] is None
    assert "fdcc:" not in (srv.dir / "wgsrv0.conf").read_text(encoding="utf-8")


def test_gateway_client_tunnel_to_same_server_is_suspended_and_restored(srv):
    client_priv, _ = wg.genkey()
    srv.ext.put("wg1", f"[Interface]\nPrivateKey = {client_priv}\nAddress = 10.8.0.4/24\n\n[Peer]\nPublicKey = {SERVER_PUB}\n"
                       "AllowedIPs = 0.0.0.0/0\nEndpoint = cezary.example.com:30178\n")  # fmt: skip
    assert "wg1" in srv.runner.up
    status = srv.server.put(body())
    assert "wg1" not in srv.runner.up and status["client_tunnels_suspended"] == ["wg1"]
    srv.server.set_enabled(False)  # cofnięcie przełączenia
    assert "wgsrv0" not in srv.runner.up and "wg1" in srv.runner.up


def test_validation_and_restart_after_reboot(srv):
    with pytest.raises(ValueError):
        srv.server.put(body(addresses=["fdcc::1/112"]))
    with pytest.raises(ValueError):
        srv.server.put(body(peers=[{"public_key": PHONE, "allowed_ips": ["10.8.0.2/32"]}] * 2))
    srv.server.put(body())
    srv.runner.up.clear()
    WgServer(srv.config, State(srv.state.path), srv.ext, srv.factory).up_all()
    assert "wgsrv0" in srv.runner.up


def test_pure_gateway_without_net_admin_says_what_to_add(srv):
    srv.config.wg_enabled = False  # DEPLOYRA_ROLE=proxy — czysta bramka bez huba
    srv.server.capability = lambda: False
    srv.server.put(body(enabled=False))
    status = srv.server.set_enabled(True)
    assert not status["up"] and not status["available"] and status["unavailable_code"] == "no_net_admin"
    assert "NET_ADMIN" in status["unavailable"] and status["error"] == status["unavailable"]
    assert not any(c[0] == "wg-quick" for c in srv.runner.calls)


def test_pure_gateway_with_net_admin_serves_clients(srv):
    """Serwer dla klientów nie potrzebuje huba — czysta bramka z NET_ADMIN zastępuje wg-easy."""
    srv.config.wg_enabled = False
    srv.server.capability = lambda: True
    status = srv.server.put(body())
    assert status["available"] and status["error"] is None and status["pure"]
    assert "wgsrv0" in srv.runner.up


def test_net_admin_is_read_from_capabilities(tmp_path):
    from deployra_gateway.wg_server import net_admin

    (tmp_path / "self").mkdir()
    (tmp_path / "self" / "status").write_text("Name:\tx\nCapEff:\t00000000a80425fb\n")
    assert net_admin(tmp_path) is False  # domyślne uprawnienia Dockera
    (tmp_path / "self" / "status").write_text("CapEff:\t00000000a80435fb\n")
    assert net_admin(tmp_path) is True
    assert net_admin(tmp_path / "brak") is None


def test_deferred_state_waits_for_the_next_start(srv):
    """`defer`: bramka tylko zapisuje serwer — interfejs wstaje dopiero po odtworzeniu jej kontenera we własnej sieci."""
    server = srv.server
    status = server.put(body(defer=True))
    assert status["deferred"] and status["enabled"] and not status["up"]
    server.up_all()
    assert server.status()["up"]
