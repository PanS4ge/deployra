"""Proxmox po SSH: zaufanie do klucza hosta, klucz węzła, spis CT i maszyn, akcje pct/qm, Docker w CT i terminal."""

from __future__ import annotations

import asyncio
import threading
import time

import asyncssh
import pytest

from deployra_backend.services import pve_ssh
from deployra_backend.services.endpoints import EndpointRegistry

SCAN = """Witaj na serwerze (z .bashrc)
@pve
@lxc 101
arch: amd64
cores: 2
hostname: nextcloud
memory: 2048
net0: name=eth0,bridge=vmbr0,ip=dhcp
unprivileged: 1

@pid 4242
@sock /proc/4242/root/run/docker.sock
@ip 2: docker0    inet 172.17.0.1/16 brd 172.17.255.255 scope global docker0\\       valid_lft forever
@ip 3: eth0    inet 192.168.1.50/24 brd 192.168.1.255 scope global eth0\\       valid_lft forever
@lxc 102
hostname: pihole
net0: name=eth0,bridge=vmbr0,ip=192.168.1.53/24,gw=192.168.1.1

@qemu 200
name: windows
cores: 4
sockets: 2

@pid 777
"""


class Pve:
    """Udawany Proxmox: prawdziwy serwer SSH w osobnym wątku, który zna tylko zaufany klucz i kilka poleceń."""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.key = asyncssh.generate_private_key("ssh-ed25519")
        self.authorized, self.commands, self.docker_paths, self.logins = "", [], [], 0
        self.conns, self.sizes = [], []
        self.scan, self.port = SCAN, 0
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        self.start()

    def call(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(10)

    def start(self):
        pve = self

        class Server(asyncssh.SSHServer):
            def connection_made(self, conn):
                pve.conns.append(conn)

            def begin_auth(self, username):
                return True

            def public_key_auth_supported(self):
                return True

            def validate_public_key(self, username, key):
                ok = username == "root" and key.export_public_key().decode().split()[1] in pve.authorized
                pve.logins += ok
                return ok

            def unix_connection_requested(self, dest_path):
                pve.docker_paths.append(dest_path)
                return docker

        async def docker(reader, writer):
            request = await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\n\r\n" + request.split(b" ")[1])
            writer.close()

        async def process(p):
            if p.command is None:
                p.stdout.write("root@pve:~# ")
                line = ""
                while "exit" not in line:
                    try:
                        line = await p.stdin.readline()
                    except asyncssh.TerminalSizeChanged as change:  # tak serwer asyncssh zgłasza zmianę okna
                        pve.sizes.append((change.width, change.height))
                        continue
                    if not line:
                        break
                    p.stdout.write(f"echo:{line}")
                p.exit(0)
                return
            pve.commands.append(p.command)
            if p.command == "sh -s":
                script = await p.stdin.read()
                p.stdout.write(pve.scan if "/etc/pve/lxc" in script else "?")
                p.exit(0)
            elif p.command.endswith(" 102"):
                p.stderr.write("CT 102 is locked (backup)\n")
                p.exit(255)
            else:
                p.exit(0)

        async def run():
            self.server = await asyncssh.create_server(Server, "127.0.0.1", self.port, server_host_keys=[self.key], process_factory=process)
            self.port = self.server.sockets[0].getsockname()[1]

        self.call(run())

    def stop(self):
        async def run():
            self.server.close()
            while self.conns:
                self.conns.pop().abort()
            await self.server.wait_closed()

        self.call(run())

    @property
    def fingerprint(self):
        return self.key.get_fingerprint("sha256")


@pytest.fixture
def pve():
    server = Pve()
    yield server
    server.stop()


@pytest.fixture
def remote(ctx, monkeypatch):
    """Na Windowsie nie ma gniazd uniksowych w asyncio, więc test słucha tam na TCP; most do CT jest ten sam."""

    async def listen(vmid):
        server = await asyncio.start_server(lambda r, w: ctx.pve._bridge(vmid, r, w), "127.0.0.1", 0)
        ctx.pve.test_ports[vmid] = server.sockets[0].getsockname()[1]
        return server

    ctx.pve.test_ports = {}
    if not pve_ssh.UNIX_SOCKETS:
        monkeypatch.setattr(ctx.pve, "_listen", listen)
    yield ctx.pve
    ctx.pve.close()


def test_connect_needs_accepted_host_key_and_node_key(api, ctx, remote, pve):
    status = api.request("GET", "/api/proxmox/ssh").json()
    assert status["connected"] is None and status["public_key"].startswith("ssh-ed25519 ")
    assert "PRIVATE" not in str(status)
    target = {"host": "127.0.0.1", "port": pve.port}
    assert api.request("POST", "/api/proxmox/ssh/hostkey", target).json() == {"fingerprint": pve.fingerprint}

    wrong = api.request("POST", "/api/proxmox/ssh/connect", {**target, "fingerprint": "SHA256:inny"})
    assert wrong.status_code == 409 and not pve.logins
    denied = api.request("POST", "/api/proxmox/ssh/connect", {**target, "fingerprint": pve.fingerprint})
    assert denied.status_code == 409 and ctx.state.get("pve_ssh") is None  # klucz węzła nie jest jeszcze wpisany na Proxmoxie

    pve.authorized = status["public_key"]
    done = api.request("POST", "/api/proxmox/ssh/connect", {**target, "fingerprint": pve.fingerprint})
    assert done.json() == {"lxc": 2, "qemu": 1, "docker": 1}
    info = api.request("GET", "/api/info").json()
    assert info["proxmox"] and info["proxmox_ssh"]["host"] == "127.0.0.1" and info["proxmox_url"] == "https://127.0.0.1:8006"
    assert [(e["id"], e["name"], e["ip"]) for e in info["endpoints"]] == [("local", "Host", None), ("ct-101", "nextcloud", "192.168.1.50")]

    rows = api.request("GET", "/api/proxmox/entities").json()
    assert [(e["kind"], e["vmid"], e["status"], e["has_docker"], e["ip"]) for e in rows] == [
        ("lxc", 101, "running", True, "192.168.1.50"), ("lxc", 102, "stopped", False, "192.168.1.53"), ("qemu", 200, "running", False, None)]  # fmt: skip
    assert rows[2]["cores"] == 8 and "socket" not in rows[0]

    api.request("DELETE", "/api/proxmox/ssh")
    assert ctx.state.get("pve_ssh") is None and not remote.key_path.exists()
    assert [e["id"] for e in api.request("GET", "/api/info").json()["endpoints"]] == ["local"]


@pytest.fixture
def connected(api, remote, pve):
    pve.authorized = remote.public_key()
    remote.configure("127.0.0.1", pve.port, pve.fingerprint)
    return remote


def test_actions_run_pct_and_qm(api, connected, pve):
    assert api.request("POST", "/api/proxmox/lxc/101/action/reboot").status_code == 200
    assert api.request("POST", "/api/proxmox/qemu/200/action/shutdown").status_code == 200
    assert [c for c in pve.commands if c != "sh -s"] == ["pct reboot 101", "qm shutdown 200"]
    failed = api.request("POST", "/api/proxmox/lxc/102/action/start")
    assert failed.status_code == 409 and "locked" in failed.json()["detail"]
    assert api.request("POST", "/api/proxmox/lxc/101/action/destroy").status_code == 400


def docker_get(remote, vmid: int) -> bytes:
    import socket

    if pve_ssh.UNIX_SOCKETS:
        sock = socket.socket(socket.AF_UNIX)
        sock.settimeout(10)
        sock.connect(remote.endpoints()[0].socket)
    else:
        sock = socket.create_connection(("127.0.0.1", remote.test_ports[vmid]), 10)
    with sock:
        sock.sendall(b"GET /containers/json HTTP/1.1\r\n\r\n")
        out = b""
        while data := sock.recv(4096):
            out += data
    return out


def test_docker_in_ct_survives_reconnect_and_new_pid(connected, pve):
    assert docker_get(connected, 101).endswith(b"/containers/json")
    assert pve.docker_paths == ["/proc/4242/root/run/docker.sock"]
    pve.stop()  # restart Proxmoxa: zerwane połączenie, ten sam CT ma inny PID
    pve.scan = SCAN.replace("4242", "5151")
    pve.start()
    time.sleep(0.2)
    assert docker_get(connected, 101).endswith(b"/containers/json")
    assert pve.docker_paths[-1] == "/proc/5151/root/run/docker.sock"  # nigdy stary PID, który może należeć do czegoś innego


def test_changed_host_key_is_refused(connected, pve):
    pve.stop()
    pve.key = asyncssh.generate_private_key("ssh-ed25519")
    pve.start()
    logins = pve.logins
    time.sleep(0.2)
    assert connected.refresh() is False and connected.error and pve.logins == logins


def test_offline_proxmox_does_not_block_local_docker(connected, pve):
    pve.stop()
    time.sleep(0.2)
    connected.refresh()
    started = time.monotonic()
    registry = EndpointRegistry(False, lambda sock: f"klient:{sock}", remote=connected)
    assert registry.client("local") == "klient:None"
    assert [e.id for e in registry.list()] == ["local", "ct-101"]  # ostatni znany spis
    assert connected.refresh() is False  # świeżo po błędzie odpowiada od razu
    assert time.monotonic() - started < 2
    pve.start()


def test_not_a_proxmox_and_node_on_proxmox(api, ctx, remote, pve):
    pve.authorized, pve.scan = remote.public_key(), "@nopve\n"
    body = {"host": "127.0.0.1", "port": pve.port, "fingerprint": pve.fingerprint}
    assert api.request("POST", "/api/proxmox/ssh/connect", body).status_code == 409 and not ctx.state.get("pve_ssh")
    for host in ("-oProxyCommand=x", "a b", ""):
        assert api.request("POST", "/api/proxmox/ssh/hostkey", {"host": host, "port": 22}).status_code == 400
    ctx.config.proxmox = True
    assert api.request("GET", "/api/proxmox/ssh").status_code == 409


def test_scan_ignores_unexpected_socket_paths():
    text = "@lxc 1\nhostname: x\n\n@pid 5\n@sock /proc/5/root/../../var/run/docker.sock\n@lxc zły\nhostname: y\n"
    assert [(e["vmid"], e["name"], e["socket"]) for e in pve_ssh.parse_scan(text)] == [(1, "x", None)]


def test_terminal_bridges_the_shell(api, connected, pve):
    from starlette.websockets import WebSocketDisconnect

    from deployra_common.hmac_auth import sign

    with pytest.raises(WebSocketDisconnect) as refused:
        with api.client.websocket_connect("/api/proxmox/ssh/terminal"):
            pass
    assert refused.value.code == 4401
    path = "/api/proxmox/ssh/terminal?cols=100&rows=30"
    with api.client.websocket_connect(path, headers=sign(api.secret, "GET", path, b"")) as ws:
        seen = ws.receive_bytes()
        ws.send_json({"type": "ping"})
        ws.send_json({"type": "resize", "cols": 90, "rows": 20})
        ws.send_bytes(b"pwd\n")
        ws.send_bytes(b"exit\n")
        while True:
            message = ws.receive()
            if message.get("text"):
                break
            seen += message.get("bytes") or b""
        assert b"root@pve" in seen and b"echo:pwd" in seen and b"echo:exit" in seen and "exit" in message["text"]
    assert pve.sizes == [(90, 20)]
