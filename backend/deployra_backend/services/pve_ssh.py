"""Proxmox obok węzła, obsługiwany po SSH: na samym Proxmoxie nie trzeba nic instalować.

Węzeł ma własny klucz SSH (prywatny nie opuszcza maszyny), a administrator dopisuje publiczny do `authorized_keys`
roota na Proxmoxie. Jednym połączeniem idzie wszystko: spis CT i maszyn, `pct`/`qm` oraz Docker z kontenerów LXC.
Gniazdo Dockera CT (`/proc/<pid>/root/run/docker.sock` na Proxmoxie) węzeł wystawia u siebie jako `<dane>/pve/ct-<vmid>.sock`,
więc reszta kodu (klient Dockera, compose, terminal) działa tak samo jak na węźle zainstalowanym na Proxmoxie.

Klucz hosta jest zaufany dopiero po akceptacji odcisku; potem każdy inny klucz oznacza odmowę połączenia.
asyncssh ładujemy dopiero, gdy Proxmox jest podłączony (~20 MB RAM).
"""

from __future__ import annotations

import asyncio
import ipaddress
import os
import re
import shlex
import threading
import time
from collections.abc import Coroutine
from pathlib import Path
from typing import Any

from loguru import logger

from deployra_common.i18n import tr

from . import proxmox
from .endpoints import Endpoint

HOST = re.compile(r"^[A-Za-z0-9.\-:]{1,253}$")
USER = "root"  # pct, qm i gniazda Dockera w CT są tylko dla roota
CONNECT_TIMEOUT = 8
SCAN_TIMEOUT = 25
ACTION_TIMEOUT = 100  # łagodne zamykanie trwa na Proxmoxie do 60 s
RETRY_AFTER = 15.0  # po nieudanym połączeniu: tyle sekund od razu zwracamy błąd, zamiast znowu czekać
UNIX_SOCKETS = hasattr(asyncio, "start_unix_server")  # na Windowsie (podgląd) działa wszystko poza Dockerem w CT
_SOCKET = re.compile(r"^/proc/\d+/root/run/docker\.sock$")

# Jeden skrypt zamiast `pct list` i `qm list` (każde to ~1 s startu Perla). Linie z „@” są nasze, reszta to pliki .conf.
# Gniazdo będące dowiązaniem pomijamy: prowadziłoby z CT do plików samego Proxmoxa.
SCAN = r"""
export LC_ALL=C PATH=/usr/sbin:/usr/bin:/sbin:/bin
[ -d /etc/pve ] || { echo '@nopve'; exit 0; }
echo '@pve'
for f in /etc/pve/lxc/*.conf; do
  [ -f "$f" ] || continue
  id=${f##*/}; id=${id%.conf}
  echo "@lxc $id"; sed '/^\[/,$d' "$f"; echo
  pid=$(lxc-info -n "$id" -p -H 2>/dev/null)
  [ -n "$pid" ] && [ -d "/proc/$pid" ] || continue
  echo "@pid $pid"
  s="/proc/$pid/root/run/docker.sock"
  [ -S "$s" ] && [ ! -L "$s" ] && echo "@sock $s"
  nsenter -t "$pid" -n ip -o -4 addr show scope global 2>/dev/null | sed 's/^/@ip /'
done
for f in /etc/pve/qemu-server/*.conf; do
  [ -f "$f" ] || continue
  id=${f##*/}; id=${id%.conf}
  echo "@qemu $id"; sed '/^\[/,$d' "$f"; echo
  pid=$(cat "/var/run/qemu-server/$id.pid" 2>/dev/null)
  [ -n "$pid" ] && [ -d "/proc/$pid" ] && echo "@pid $pid"
done
exit 0
"""


class PveError(RuntimeError):
    """Proxmox nie odpowiada albo odmówił (trafia do użytkownika jako 409)."""


def check_target(host: str, port: int) -> tuple[str, int]:
    host = (host or "").strip().strip("[]")
    if not HOST.match(host) or host.startswith("-"):
        raise ValueError(tr("node.pve.bad_host"))
    if not 1 <= int(port) <= 65535:
        raise ValueError(tr("node.pve.bad_port"))
    return host, int(port)


def _ct_ip(conf: dict[str, str], addresses: list[tuple[str, str]]) -> str | None:
    """Adres CT w sieci Proxmoxa: stały z net0, potem z interfejsu net0; nigdy adres mostu Dockera w środku CT."""
    net0 = dict(part.split("=", 1) for part in conf.get("net0", "").split(",") if "=" in part)
    try:
        return str(ipaddress.ip_interface(net0.get("ip", "")).ip)
    except ValueError:  # dhcp, manual albo brak
        pass
    for iface, ip in addresses:
        if iface == net0.get("name", "eth0"):
            return ip
    return next((ip for iface, ip in addresses if not iface.startswith(("docker", "br-", "veth"))), None)


def parse_scan(text: str) -> list[dict[str, Any]]:
    """Wynik SCAN → wpisy jak w `proxmox.discover_proxmox_entities`, z kluczem `socket` dla CT z Dockerem."""
    blocks: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for line in text.splitlines():
        tag, _, value = line.partition(" ")
        if tag in ("@lxc", "@qemu"):
            current = None
            if value.strip().isdigit():
                current = {"kind": tag[1:], "vmid": int(value), "conf": [], "pid": None, "socket": None, "ips": []}
                blocks.append(current)
        elif current is None:
            continue
        elif tag == "@pid" and value.strip().isdigit():
            current["pid"] = int(value)
        elif tag == "@sock" and _SOCKET.match(value.strip()):
            current["socket"] = value.strip()
        elif tag == "@ip":
            fields = value.split()  # „2: eth0    inet 192.168.1.50/24 brd …”
            if len(fields) > 3 and fields[2] == "inet":
                current["ips"].append((fields[1].split("@")[0], fields[3].split("/")[0]))
        elif not line.startswith("@"):
            current["conf"].append(line)
    entities = []
    for block in blocks:
        conf = proxmox.parse_kv("\n".join(block["conf"]))
        meta = proxmox.lxc_meta(conf, block["vmid"]) if block["kind"] == "lxc" else proxmox.qemu_meta(conf, block["vmid"])
        if block["kind"] == "lxc":
            meta["ip"] = _ct_ip(conf, block["ips"])
        entities.append({**meta, "kind": block["kind"], "status": "running" if block["pid"] else "stopped",
                         "has_docker": bool(block["socket"]), "pid": block["pid"], "socket": block["socket"]})  # fmt: skip
    entities.sort(key=lambda e: (e["kind"], e["vmid"]))
    return entities


class PveSsh:
    """Jedno połączenie SSH w osobnym wątku z pętlą zdarzeń; metody bez `async` można wołać z dowolnego wątku."""

    def __init__(self, state: Any, data_dir: Path, ttl: float = 20.0) -> None:
        self.state = state
        self.key_path = data_dir / "pve_ssh_ed25519"
        self.sock_dir = data_dir / "pve"
        self.ttl = ttl
        self.error: str | None = None
        self._guard = threading.Lock()
        self._scan_guard = threading.Lock()  # jeden spis naraz
        self._loop: asyncio.AbstractEventLoop | None = None
        self._connect_lock: asyncio.Lock | None = None
        self._update_lock: asyncio.Lock | None = None
        self._conn: Any = None
        self._retry_at = 0.0
        self._entities: list[dict[str, Any]] = []
        self._scanned_at = 0.0
        self._background = False
        self._sockets: dict[int, str] = {}  # vmid -> gniazdo na Proxmoxie; ważne tylko dla bieżącego połączenia
        self._servers: dict[int, Any] = {}

    # --- ustawienia ---

    @property
    def settings(self) -> dict[str, Any] | None:
        return self.state.get("pve_ssh") or None

    def public_key(self) -> str:
        """Klucz publiczny węzła; przy pierwszym użyciu powstaje para."""
        import asyncssh

        with self._guard:
            if not self.key_path.exists():
                key = asyncssh.generate_private_key("ssh-ed25519", comment="deployra-node")
                fd = os.open(self.key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as fh:
                    fh.write(key.export_private_key())
            return asyncssh.read_private_key(str(self.key_path)).export_public_key().decode().strip()

    def public(self) -> dict[str, Any] | None:
        conf = self.settings
        return {"host": conf["host"], "port": conf["port"], "fingerprint": conf["fingerprint"], "error": self.error} if conf else None

    async def fetch_host_key(self, host: str, port: int) -> tuple[str, str]:
        """(odcisk SHA256, klucz w formacie OpenSSH) bez logowania."""
        import asyncssh

        host, port = check_target(host, port)
        try:
            key = await asyncio.wait_for(asyncssh.get_server_host_key(host, port, config=None), CONNECT_TIMEOUT)
        except (OSError, asyncssh.Error, TimeoutError) as exc:
            raise PveError(tr("node.pve.unreachable", host=f"{host}:{port}", error=str(exc) or type(exc).__name__)) from None
        if key is None:
            raise PveError(tr("node.pve.unreachable", host=f"{host}:{port}", error="host key"))
        return key.get_fingerprint("sha256"), key.export_public_key("openssh").decode().strip()

    async def connect(self, conf: dict[str, Any] | None = None) -> Any:
        """Nowe połączenie w bieżącej pętli (terminal ma własne, żeby nie zależał od reszty)."""
        import asyncssh

        conf = conf or self.settings
        if not conf:
            raise PveError(tr("node.pve.not_configured"))
        host, port = conf["host"], int(conf["port"])
        entry = f"[{host}]:{port}" if port != 22 else host
        known = asyncssh.import_known_hosts(f"{entry} {conf['host_key']}\n")
        self.public_key()
        try:
            return await asyncio.wait_for(asyncssh.connect(
                host, port, username=USER, client_keys=[str(self.key_path)], known_hosts=known, config=None, agent_path=None, password=None,
                preferred_auth="publickey", keepalive_interval=20, keepalive_count_max=3), CONNECT_TIMEOUT)  # fmt: skip
        except asyncssh.HostKeyNotVerifiable:
            raise PveError(tr("node.pve.key_changed", host=host)) from None
        except asyncssh.PermissionDenied:
            raise PveError(tr("node.pve.denied", host=host)) from None
        except (OSError, asyncssh.Error, TimeoutError) as exc:
            raise PveError(tr("node.pve.unreachable", host=f"{host}:{port}", error=str(exc) or type(exc).__name__)) from None

    def configure(self, host: str, port: int, fingerprint: str) -> list[dict[str, Any]]:
        """Podłącza Proxmoxa: odcisk musi być tym, który administrator zobaczył. Zapis dopiero po udanym logowaniu i spisie."""
        host, port = check_target(host, port)

        async def probe() -> tuple[dict[str, Any], list[dict[str, Any]]]:
            current, key = await self.fetch_host_key(host, port)
            if current != fingerprint.strip():
                raise PveError(tr("node.pve.key_mismatch"))
            conf = {"host": host, "port": port, "host_key": key, "fingerprint": current}
            conn = await self.connect(conf)
            async with conn:
                return conf, parse_scan(await self._scan_output(conn))

        conf, entities = self._call(probe(), CONNECT_TIMEOUT * 2 + SCAN_TIMEOUT + 5)
        self.reset()
        self.state.update(pve_ssh=conf)
        self.refresh()
        return entities

    def forget(self) -> None:
        """Odłącza Proxmoxa i kasuje klucz (wpis w authorized_keys na Proxmoxie przestaje cokolwiek otwierać)."""
        self.state.update(pve_ssh=None)
        self.reset()
        self.key_path.unlink(missing_ok=True)

    def reset(self) -> None:
        if self._loop:
            self._call(self._drop(), 10)
        self._entities, self._scanned_at, self._retry_at, self.error = [], 0.0, 0.0, None

    def close(self) -> None:
        loop = self._loop
        if loop:
            try:
                self._call(self._drop(), 5)
            except PveError:
                pass
            loop.call_soon_threadsafe(loop.stop)
            self._loop = None

    # --- spis i akcje ---

    def entities(self, refresh: bool = False) -> list[dict[str, Any]]:
        """CT i maszyny. Stary spis odświeża się w tle, żeby niedostępny Proxmox nie wstrzymywał reszty węzła."""
        if not self.settings:
            return []
        if refresh or not self._scanned_at:
            self.refresh()
        elif time.monotonic() - self._scanned_at > self.ttl and not self._background:
            self._background = True
            threading.Thread(target=self._refresh_background, name="pve-scan", daemon=True).start()
        return list(self._entities)

    def endpoints(self, refresh: bool = False) -> list[Endpoint]:
        return [Endpoint(f"ct-{e['vmid']}", e["name"], "lxc", str(self._sock_path(e["vmid"])), e["vmid"], e["pid"], e["ip"])
                for e in self.entities(refresh) if e["vmid"] in self._servers]  # fmt: skip

    def refresh(self) -> bool:
        with self._scan_guard:
            try:
                self._call(self._scan(), CONNECT_TIMEOUT + SCAN_TIMEOUT + 5)
                return True
            except PveError as exc:
                if self.error != str(exc):
                    logger.warning(f"Proxmox SSH: {exc}")
                self.error = str(exc)
                return False
            finally:
                self._scanned_at = time.monotonic()

    def _refresh_background(self) -> None:
        try:
            self.refresh()
        finally:
            self._background = False

    def action(self, kind: str, vmid: int, action: str) -> None:
        command = proxmox.action_command(kind, vmid, action)

        async def run() -> Any:
            return await (await self._connection()).run(shlex.join(command), timeout=ACTION_TIMEOUT)

        result = self._call(run(), CONNECT_TIMEOUT + ACTION_TIMEOUT + 5)
        if result.exit_status != 0:
            detail = str(result.stderr or result.stdout or "").strip()[-500:]
            raise PveError(tr("node.pve.action_failed", command=" ".join(command), error=detail or result.exit_status))
        self.refresh()

    # --- wnętrze: wszystko niżej działa w pętli wątku SSH ---

    def _call(self, coro: Coroutine[Any, Any, Any], timeout: float) -> Any:
        import asyncssh

        with self._guard:
            if self._loop is None:
                self._loop = asyncio.new_event_loop()
                self._connect_lock, self._update_lock = asyncio.Lock(), asyncio.Lock()
                threading.Thread(target=self._loop.run_forever, name="pve-ssh", daemon=True).start()
            loop = self._loop
        future = asyncio.run_coroutine_threadsafe(coro, loop)
        try:
            return future.result(timeout)
        except PveError:
            raise
        except TimeoutError:
            future.cancel()
            raise PveError(tr("node.pve.timeout")) from None
        except (OSError, asyncssh.Error) as exc:
            raise PveError(str(exc) or type(exc).__name__) from None

    async def _connection(self) -> Any:
        async with self._connect_lock:
            if self._conn is not None and not self._conn.is_closed():
                return self._conn
            if time.monotonic() < self._retry_at:
                raise PveError(self.error or tr("node.pve.timeout"))
            self._sockets = {}  # po restarcie Proxmoxa stare PID-y mogą należeć do zupełnie innych procesów
            try:
                self._conn = await self.connect()
            except PveError as exc:
                self._retry_at = time.monotonic() + RETRY_AFTER
                self.error = str(exc)
                raise
            return self._conn

    async def _drop(self) -> None:
        for server in self._servers.values():
            server.close()
        self._servers, self._sockets = {}, {}
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    async def _scan_output(self, conn: Any) -> str:
        result = await conn.run("sh -s", input=SCAN, timeout=SCAN_TIMEOUT)
        text = str(result.stdout or "")
        lines = text.splitlines()  # przed naszymi liniami może być powitanie z .bashrc
        if "@nopve" in lines:
            raise PveError(tr("node.pve.not_proxmox"))
        if "@pve" not in lines:
            raise PveError(tr("node.pve.scan_failed", error=str(result.stderr or "").strip()[-300:] or result.exit_status))
        return "\n".join(lines[lines.index("@pve") + 1:])

    async def _scan(self) -> None:
        async with self._update_lock:
            conn = await self._connection()
            entities = parse_scan(await self._scan_output(conn))
            sockets = {e["vmid"]: e["socket"] for e in entities if e["kind"] == "lxc" and e["socket"]}
            for vmid in sockets:
                if vmid not in self._servers and (server := await self._listen(vmid)):
                    self._servers[vmid] = server
            for vmid in [v for v in self._servers if v not in sockets]:
                self._servers.pop(vmid).close()
            self._sockets, self._entities, self.error = sockets, entities, None

    def _sock_path(self, vmid: int) -> Path:
        return self.sock_dir / f"ct-{vmid}.sock"

    async def _listen(self, vmid: int) -> Any:
        if not UNIX_SOCKETS:
            return None
        self.sock_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = self._sock_path(vmid)
        path.unlink(missing_ok=True)
        server = await asyncio.start_unix_server(lambda r, w: self._bridge(vmid, r, w), str(path))
        os.chmod(path, 0o600)
        return server

    async def _bridge(self, vmid: int, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Jedno połączenie klienta Dockera ↔ gniazdo w CT na Proxmoxie."""
        import asyncssh

        try:
            conn = await self._connection()
            if vmid not in self._sockets:  # nowe połączenie SSH: ścieżki trzeba sprawdzić od nowa
                await self._scan()
            remote_reader, remote_writer = await conn.open_unix_connection(self._sockets[vmid])
        except (PveError, KeyError, OSError, asyncssh.Error) as exc:
            logger.debug(f"Proxmox SSH: ct-{vmid}: {exc}")
            writer.close()
            return
        upload = asyncio.create_task(_pipe(reader, remote_writer))
        try:
            await _pipe(remote_reader, writer)  # Docker skończył odpowiadać = koniec połączenia
        finally:
            upload.cancel()
            remote_writer.close()
            writer.close()


async def _pipe(reader: Any, writer: Any) -> None:
    import asyncssh

    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
        if writer.can_write_eof():
            writer.write_eof()
    except (OSError, asyncssh.Error):
        pass
