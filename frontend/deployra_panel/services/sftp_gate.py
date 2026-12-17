"""Wspólne wejście SFTP: jeden adres i port dla wszystkich węzłów.

Klient łączy się z panelem (przez stream bramki), a login wskazuje węzeł. Hasło sprawdza sam węzeł — panel otwiera do
niego połączenie tymi samymi danymi i dalej tylko przekazuje bajty podsystemu SFTP. Klucze SSH tędy nie działają:
podpisu klienta nie da się użyć w drugim połączeniu.
"""

from __future__ import annotations

import asyncio
import os
import time
from typing import Any
from urllib.parse import urlsplit

import asyncssh
from loguru import logger

FAIL_DELAY = 1.5  # sekundy; wejście jest publiczne
DIRECTORY_TTL, MISS_TTL = 30, 5  # co ile sekund pytać węzły o konta; nieznany login odświeża listę szybciej
LOGINS = 8  # tyle logowań naraz czeka na węzły
TIMEOUT = 10


class _NodeClient(asyncssh.SSHClient):
    """Przyjmuje wyłącznie klucz, który węzeł podał panelowi podpisanym API."""

    def __init__(self, fingerprint: str) -> None:
        self.fingerprint = fingerprint

    def validate_host_public_key(self, host: str, addr: str, port: int, key: asyncssh.SSHKey) -> bool:
        return key.get_fingerprint() == self.fingerprint


class _Pipe:
    """Jedna strona mostu: dane, koniec i wstrzymanie czytania idą do `peer`."""

    chan: Any = None
    peer: "_Pipe | None" = None

    def connection_made(self, chan: Any) -> None:
        self.chan = chan

    def data_received(self, data: bytes, datatype: Any) -> None:
        if self.peer and self.peer.chan and datatype is None:
            self.peer.chan.write(data)

    def eof_received(self) -> bool:
        if self.peer and self.peer.chan:
            self.peer.chan.write_eof()
        return True

    def pause_writing(self) -> None:  # wolny odbiorca zatrzymuje nadawcę, więc duży plik nie ląduje w pamięci panelu
        if self.peer and self.peer.chan:
            self.peer.chan.pause_reading()

    def resume_writing(self) -> None:
        if self.peer and self.peer.chan:
            self.peer.chan.resume_reading()

    def connection_lost(self, exc: Exception | None) -> None:
        peer, self.peer = self.peer, None
        if peer and peer.chan:
            peer.chan.close()


class _NodeSide(_Pipe, asyncssh.SSHClientSession):
    pass


class _UserSide(_Pipe, asyncssh.SSHServerSession):
    def __init__(self, upstream: asyncssh.SSHClientConnection) -> None:
        self.upstream = upstream
        self.task: asyncio.Task | None = None
        self.early: list[bytes] = []  # to, co klient wysłał, zanim druga strona mostu była gotowa
        self.early_eof = False

    def data_received(self, data: bytes, datatype: Any) -> None:
        if self.peer:
            super().data_received(data, datatype)
        elif datatype is None:
            self.early.append(data)

    def eof_received(self) -> bool:
        self.early_eof = not self.peer
        return super().eof_received()

    def subsystem_requested(self, subsystem: str) -> bool:
        return subsystem == "sftp"

    def session_started(self) -> None:
        # pause_reading() tu nie pomoże: asyncssh wznawia czytanie zaraz po tej metodzie (ilość danych ogranicza okno kanału)
        self.task = asyncio.create_task(self._join())

    async def _join(self) -> None:
        side = _NodeSide()
        side.peer = self
        try:
            await self.upstream.create_session(lambda: side, subsystem="sftp", encoding=None)
        except (asyncssh.Error, OSError) as exc:
            logger.warning(f"sftp: {exc}")
            self.chan.close()
            return
        if self.chan.is_closing():
            side.chan.close()
            return
        self.peer = side
        for data in self.early:
            side.chan.write(data)
        self.early.clear()
        if self.early_eof:
            side.chan.write_eof()


class _Server(asyncssh.SSHServer):
    def __init__(self, gate: "SftpGate") -> None:
        self.gate = gate
        self.upstream: asyncssh.SSHClientConnection | None = None
        self.closed = False

    def begin_auth(self, username: str) -> bool:
        return True

    def password_auth_supported(self) -> bool:
        return True

    async def validate_password(self, username: str, password: str) -> bool:
        upstream = await self.gate.login(username, password)
        if upstream is None:
            await asyncio.sleep(FAIL_DELAY)
            return False
        if self.closed:  # klient rozłączył się w trakcie sprawdzania
            upstream.close()
            return False
        self.upstream = upstream
        return True

    def session_requested(self) -> Any:
        return _UserSide(self.upstream) if self.upstream else False

    def connection_lost(self, exc: Exception | None) -> None:
        self.closed = True
        if self.upstream:
            self.upstream.close()


class SftpGate:
    def __init__(self, panel: Any) -> None:
        self.panel = panel
        self.host, self.port = "", 0
        self._acceptor: Any = None
        self._directory: dict[int, dict] = {}
        self._read_at: float | None = None
        self._refresh, self._logins = asyncio.Lock(), asyncio.Semaphore(LOGINS)

    def _host_key(self) -> asyncssh.SSHKey:
        path = self.panel.config.data_dir / "sftp_host_ed25519_key"
        if not path.exists():
            key = asyncssh.generate_private_key("ssh-ed25519")
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as out:
                out.write(key.export_private_key())
        return asyncssh.read_private_key(str(path))

    async def start(self, host: str, port: int) -> None:
        self._acceptor = await asyncssh.create_server(
            lambda: _Server(self), host, port, server_host_keys=[self._host_key()], encoding=None, line_editor=False, allow_scp=False,
            agent_forwarding=False, x11_forwarding=False, public_key_auth=False, kbdint_auth=False, gss_host=None,
            login_timeout=40, keepalive_interval=60, server_version="Deployra",
        )  # fmt: skip
        self.host, self.port = host, self._acceptor.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self._acceptor:
            self._acceptor.close()
            await self._acceptor.wait_closed()
            self._acceptor = None

    def forget(self) -> None:
        """Konto założone albo usunięte w panelu — lista z węzłów jest nieaktualna."""
        self._read_at = None

    async def _read(self, max_age: float) -> None:
        async with self._refresh:
            if self._read_at is not None and time.monotonic() - self._read_at < max_age:
                return
            nodes = self.panel.db.fetchall("SELECT * FROM nodes WHERE status = 'paired'")

            async def ask(node: dict) -> tuple[int, dict] | None:
                try:
                    info = await self.panel.node_client(node).get("/api/sftp", timeout=6)
                    return node["id"], {**info, "host": urlsplit(self.panel.node_url(node)).hostname}
                except Exception:  # noqa: BLE001 — węzeł offline nie blokuje logowania do pozostałych
                    return None

            self._directory = dict(r for r in await asyncio.gather(*map(ask, nodes)) if r)
            self._read_at = time.monotonic()

    def _find(self, username: str) -> list[dict]:
        return [i for i in self._directory.values()
                if i.get("enabled") and i.get("fingerprint") and any(u["username"] == username for u in i.get("users") or [])]  # fmt: skip

    async def login(self, username: str, password: str) -> asyncssh.SSHClientConnection | None:
        """Połączenie z węzłem, na którym login i hasło pasują; None = zły login albo hasło."""
        async with self._logins:
            await self._read(DIRECTORY_TTL)
            if not self._find(username):
                await self._read(MISS_TTL)
            for info in self._find(username):  # ten sam login na kilku węzłach: decyduje hasło
                try:
                    return await asyncssh.connect(
                        info["host"], info["port"], username=username, password=password, client_keys=None, agent_path=None,
                        config=None, known_hosts=([], [], []), client_factory=lambda fp=info["fingerprint"]: _NodeClient(fp),
                        preferred_auth="password", connect_timeout=TIMEOUT, login_timeout=TIMEOUT, keepalive_interval=60,
                    )  # fmt: skip
                except asyncssh.PermissionDenied:
                    continue
                except (asyncssh.Error, OSError, TimeoutError) as exc:
                    logger.warning(f"sftp: {info['host']}:{info['port']}: {exc}")
            return None
