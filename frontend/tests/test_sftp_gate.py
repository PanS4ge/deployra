"""Wspólne wejście SFTP: login i hasło wybierają węzeł, a pliki przechodzą przez panel bez zmian."""

from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace

import asyncssh
import pytest

from deployra_panel.services import sftp_gate
from deployra_panel.services.sftp_gate import SftpGate

pytestmark = pytest.mark.anyio


class NodeServer(asyncssh.SSHServer):
    def __init__(self, users):
        self.users = users

    def begin_auth(self, username):
        return True

    def password_auth_supported(self):
        return True

    def validate_password(self, username, password):
        return self.users.get(username) == password


class Node:
    """Węzeł: prawdziwy serwer SFTP i odpowiedź `/api/sftp`."""

    def __init__(self, root, users):
        self.root, self.users, self.key, self.fingerprint = root, users, asyncssh.generate_private_key("ssh-ed25519"), None
        self.asked = 0
        root.mkdir()

    async def start(self):
        self.server = await asyncssh.create_server(
            lambda: NodeServer(self.users), "127.0.0.1", 0, server_host_keys=[self.key],
            sftp_factory=lambda chan: asyncssh.SFTPServer(chan, chroot=os.fsencode(self.root)),
        )  # fmt: skip
        self.port = self.server.sockets[0].getsockname()[1]

    async def get(self, path, **kw):
        self.asked += 1
        return {"enabled": True, "port": self.port, "fingerprint": self.fingerprint or self.key.get_fingerprint(),
                "users": [{"username": u} for u in self.users]}  # fmt: skip


@pytest.fixture
async def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(sftp_gate, "FAIL_DELAY", 0.01)
    nodes = {1: Node(tmp_path / "a", {"sklep": "haslo-a", "wspolny": "pierwszy"}), 2: Node(tmp_path / "b", {"blog": "haslo-b", "wspolny": "drugi"})}
    for node in nodes.values():
        await node.start()
    (tmp_path / "data").mkdir()
    panel = SimpleNamespace(
        config=SimpleNamespace(data_dir=tmp_path / "data"), db=SimpleNamespace(fetchall=lambda *a: [{"id": i} for i in nodes]),
        node_client=lambda n: nodes[n["id"]], node_url=lambda n: "http://127.0.0.1:2750",
    )  # fmt: skip
    gate = SftpGate(panel)
    await gate.start("127.0.0.1", 0)
    yield gate, nodes
    await gate.stop()
    for node in nodes.values():
        node.server.close()


def connect(gate, username, password):
    return asyncssh.connect("127.0.0.1", gate.port, username=username, password=password, known_hosts=None, client_keys=None, agent_path=None, config=None)


async def test_login_picks_the_node_and_files_pass_unchanged(setup, tmp_path):
    gate, nodes = setup
    data = os.urandom(3_000_000)
    (tmp_path / "plik.bin").write_bytes(data)
    async with connect(gate, "blog", "haslo-b") as conn, conn.start_sftp_client() as sftp:
        await sftp.put(str(tmp_path / "plik.bin"), "/plik.bin")
        await sftp.get("/plik.bin", str(tmp_path / "z-powrotem.bin"))
        assert "plik.bin" in await sftp.listdir("/")
    assert (nodes[2].root / "plik.bin").read_bytes() == data == (tmp_path / "z-powrotem.bin").read_bytes()
    assert list(nodes[1].root.iterdir()) == []


async def test_same_login_on_two_nodes_is_decided_by_password(setup):
    gate, nodes = setup
    (nodes[2].root / "tu.txt").write_text("x")
    async with connect(gate, "wspolny", "drugi") as conn, conn.start_sftp_client() as sftp:
        assert "tu.txt" in await sftp.listdir("/")


@pytest.mark.parametrize("login", [("sklep", "zle"), ("nikt", "haslo-a"), ("sklep", "haslo-b")])
async def test_bad_login_is_refused(setup, login):
    with pytest.raises(asyncssh.PermissionDenied):
        async with connect(setup[0], *login):
            pass


async def test_password_is_not_sent_to_a_stranger(setup):
    gate, nodes = setup
    nodes[1].fingerprint = "SHA256:inny"  # pod adresem węzła odpowiada ktoś z innym kluczem
    with pytest.raises(asyncssh.PermissionDenied):
        async with connect(gate, "sklep", "haslo-a"):
            pass


async def test_only_sftp_gets_through(setup):
    async with connect(setup[0], "sklep", "haslo-a") as conn:
        with pytest.raises(asyncssh.ChannelOpenError):
            await conn.run("id", check=True)
        with pytest.raises(asyncssh.ChannelOpenError):
            await conn.open_connection("127.0.0.1", 22)


async def test_new_account_works_at_once_and_host_key_is_kept(setup):
    gate, nodes = setup
    async with connect(gate, "sklep", "haslo-a"):
        pass
    nodes[1].users["nowy"] = "haslo-n"
    gate.forget()
    async with connect(gate, "nowy", "haslo-n"):
        pass
    asked = nodes[1].asked
    async with connect(gate, "nowy", "haslo-n"):
        pass
    assert nodes[1].asked == asked  # lista kont nie jest pobierana przy każdym logowaniu
    assert gate._host_key().get_fingerprint() == SftpGate(gate.panel)._host_key().get_fingerprint()
