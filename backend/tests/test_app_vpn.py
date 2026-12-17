"""Internet aplikacji przez WireGuard: kontener tunelu, cofanie, pilnowanie i skrypt z zaporą."""

import shutil
import subprocess
import time

import pytest

from deployra_backend.services import transfer, vpn
from deployra_common import wg
from deployra_common.schemas import AppSpec, AppVpn

PRIVATE, _ = wg.genkey()
_, SERVER = wg.genkey()
CONF = {"private_key": PRIVATE, "address": "10.9.0.7/32", "public_key": SERVER, "preshared_key": wg.genpsk(), "endpoint": "198.51.100.5:51820"}


def app_spec(**extra):
    return {"slug": "bot", "source": {"kind": "image", "image": "nginx:1.27"}, "container_port": 80, **extra}


@pytest.fixture
def fast(ctx):
    ctx.listen_wait, ctx.vpn_start_wait, ctx.vpn_handshake_wait = 0, 0.1, 0.1


def deploy(api, spec):
    response = api.request("POST", "/api/apps/deploy", json=spec)
    return api.wait_job(response.json()["job"]["id"])


def by_name(ctx):
    return {c["name"]: c for c in ctx.docker.api.containers_.values()}


def test_app_shares_network_with_tunnel(api, ctx, fast):
    result = deploy(api, app_spec(vpn=CONF))
    assert result["job"]["status"] == "ok", result["lines"]
    port = result["job"]["result"]["host_port"]
    found = by_name(ctx)
    assert set(found) == {"app-bot", "deployra-vpn-bot"}
    tunnel, app = found["deployra-vpn-bot"], found["app-bot"]
    assert tunnel["ports"] == {"80/tcp": port} and app["ports"] == {}  # port hosta trzyma tunel
    assert app["host_config"]["network_mode"] == f"container:{tunnel['id']}"
    assert tunnel["host_config"]["cap_add"] == ["NET_ADMIN"] and not app["host_config"].get("cap_add")
    assert tunnel["host_config"]["dns"] == ["1.1.1.1"]
    assert tunnel["networking"] == {"deployra": {"aliases": ["app-bot"]}}  # wspólne wejście dalej trafia pod tę nazwę
    assert tunnel["labels"] == {"deployra.system": "vpn"}
    assert any("203.0.113.50" in line for line in result["lines"])
    conf = ctx.docker.api._files["/etc/deployra-vpn/wg.conf"].decode()
    assert PRIVATE in conf and "Endpoint = 198.51.100.5:51820" in conf and "AllowedIPs = 0.0.0.0/0" in conf
    assert PRIVATE not in str(ctx.state.get("apps")) and PRIVATE not in "\n".join(result["lines"])

    status = api.request("GET", "/api/apps/bot/vpn").json()
    assert status["active"] and status["online"] and status["ip"] == "203.0.113.50"


def test_turning_off_and_removing(api, ctx, fast):
    port = deploy(api, app_spec(vpn=CONF))["job"]["result"]["host_port"]
    result = deploy(api, app_spec())
    assert result["job"]["result"]["host_port"] == port
    assert set(by_name(ctx)) == {"app-bot"} and by_name(ctx)["app-bot"]["ports"] == {"80/tcp": port}
    assert api.request("GET", "/api/apps/bot/vpn").json() == {"active": False}

    deploy(api, app_spec(vpn=CONF))
    api.wait_job(api.request("POST", "/api/apps/bot/remove", json={"delete_data": True}).json()["job"]["id"])
    assert by_name(ctx) == {}


def test_dead_server_keeps_previous_version(api, ctx, fast):
    deploy(api, app_spec())
    before = by_name(ctx)["app-bot"]["id"]
    ctx.docker.api.wg_connected = False
    result = deploy(api, app_spec(vpn=CONF))
    assert result["job"]["status"] == "error" and "198.51.100.5:51820" in result["job"]["error"]
    assert {n: (c["id"], c["state"]) for n, c in by_name(ctx).items()} == {"app-bot": (before, "running")}


def test_failed_update_restores_old_tunnel_first(api, ctx, fast):
    deploy(api, app_spec(vpn=CONF))
    before = {n: c["id"] for n, c in by_name(ctx).items()}
    ctx.docker.api.crash_images.add("nginx:zly")
    result = deploy(api, app_spec(vpn=CONF, source={"kind": "image", "image": "nginx:zly"}))
    assert result["job"]["status"] == "error"
    after = by_name(ctx)
    assert {n: c["id"] for n, c in after.items()} == before and all(c["state"] == "running" for c in after.values())
    assert all(c["host_config"]["restart_policy"]["Name"] == "unless-stopped" for c in after.values())


def test_wrong_port_moves_to_tunnel(api, ctx, fast, monkeypatch):
    from deployra_backend.services import apps

    answers = iter([{3000: True}, {3000: True}])
    monkeypatch.setattr(apps, "listening_ports", lambda client, cid: next(answers))
    result = deploy(api, app_spec(vpn=CONF))
    assert result["job"]["status"] == "ok", result["lines"]
    assert by_name(ctx)["deployra-vpn-bot"]["ports"] == {"3000/tcp": result["job"]["result"]["host_port"]}


def test_zero_downtime_is_skipped(api, ctx, fast):
    result = deploy(api, app_spec(vpn=CONF, zero_downtime=True))
    assert not result["job"]["result"].get("handover") and "app-bot" in by_name(ctx)


def test_host_without_tun_device(api, ctx, fast, monkeypatch):
    real = ctx.docker.api.start

    def start(cid):
        if ctx.docker.api._find(cid)["host_config"].get("devices"):
            raise RuntimeError('error gathering device information while adding custom device "/dev/net/tun": no such file')
        real(cid)

    monkeypatch.setattr(ctx.docker.api, "start", start)
    assert deploy(api, app_spec(vpn=CONF))["job"]["status"] == "ok"
    assert by_name(ctx)["deployra-vpn-bot"]["host_config"]["devices"] is None


def test_keep_up(api, ctx, fast, monkeypatch):
    monkeypatch.setattr(vpn, "resolve", lambda endpoint: "198.51.100.9:51820")
    deploy(api, app_spec(vpn={**CONF, "endpoint": "vpn.example.pl:51820"}))
    fake, found = ctx.docker.api, by_name(ctx)
    tunnel, app = found["deployra-vpn-bot"], found["app-bot"]
    restarted = []
    monkeypatch.setattr(fake, "restart", lambda cid: restarted.append(cid))

    vpn.keep_up(ctx)
    assert restarted == []
    tunnel["state"], tunnel["started_at"] = "exited", "2026-10-10T09:00:00Z"  # tunel padł: wstaje, a aplikacja dostaje jego nową sieć
    vpn.keep_up(ctx)
    assert tunnel["state"] == "running" and restarted == [app["id"]]

    app["state"], tunnel["state"] = "exited", "exited"  # zatrzymana ręcznie: zostaje zatrzymana
    vpn.keep_up(ctx)
    assert tunnel["state"] == "exited" and len(restarted) == 1

    app["state"], tunnel["state"], tunnel["started_at"] = "running", "running", None
    fake.wg_connected = False  # serwer pod nazwą zmienił IP
    vpn.keep_up(ctx)
    assert ["wg", "set", "wg0", "peer", SERVER, "endpoint", "198.51.100.9:51820"] in fake._exec_commands.values()


def test_move_stops_tunnel(api, ctx, fast):
    from deployra_common.jobs import Job

    deploy(api, app_spec(vpn=CONF))
    job = Job("power", "t")
    transfer.set_running(ctx, job, "bot", "image", False)
    assert {c["state"] for c in by_name(ctx).values()} == {"exited"}
    transfer.set_running(ctx, job, "bot", "image", True)
    assert {c["state"] for c in by_name(ctx).values()} == {"running"}


def test_script_blocks_before_tunnel():
    text = vpn.script(AppVpn(**CONF))
    assert text.index("-P OUTPUT DROP") < text.index("ip link add wg0") < text.index(f"touch {vpn.READY}")
    assert "192.168.0.0/16" not in text
    limited = vpn.script(AppVpn(**CONF, internet_only=True))
    assert limited.index("-o wg0 -d 10.0.0.0/8 -j DROP") < limited.index("-A OUTPUT -o wg0 -j ACCEPT")
    if shutil.which("sh"):
        for body in (text, limited):
            assert subprocess.run(["sh", "-n"], input=body.encode(), capture_output=True).returncode == 0


@pytest.mark.parametrize("change", [{"endpoint": "[2001:db8::1]:51820"}, {"endpoint": "host;id:1"}, {"private_key": "x"}, {"address": "fd00::2"},
                                    {"dns": ["1.1.1.1\nnameserver 6.6.6.6"]}])  # fmt: skip
def test_bad_config_is_rejected(change):
    with pytest.raises(ValueError):
        AppVpn(**{**CONF, **change})


def test_only_single_container_apps():
    with pytest.raises(ValueError):
        AppSpec(slug="x", source={"kind": "static"}, vpn=CONF)


def test_handshake_age(ctx):
    cid = ctx.docker.api.create_container("x", name="t")["Id"]
    assert abs(vpn.handshake(ctx.docker, cid) - time.time()) < 5
