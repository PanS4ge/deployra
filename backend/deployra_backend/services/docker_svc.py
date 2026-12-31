"""Operacje na Dockerze przez niskopoziomowe API (szybkie listy, bez inspect per kontener)."""

from __future__ import annotations

import asyncio
import gzip
import io
import shutil
import sys
import tarfile
import tempfile
import threading
import time
import uuid
import zlib
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any, BinaryIO

from deployra_common import container_profiles
from deployra_common.i18n import tr
from deployra_common.jobs import Job, JobFailed
from deployra_common.schemas import ContainerSpec, NetworkSpec, VolumeSpec

from . import limits

SYSTEM_LABEL = "deployra.system"
APP_LABEL = "deployra.app"
PROTECTED_NETWORKS = {"bridge", "host", "none"}
CHUNK = 256 * 1024  # pliki i zrzuty idą po kawałku: baza bywa większa niż cały RAM węzła
DUMP_LEVEL = 5  # poziom 9 zajmuje procesor dużo dłużej, a plik jest prawie taki sam
CONTAINER_ACTIONS = {"start", "stop", "restart", "kill", "pause", "unpause"}


def _name(summary: dict) -> str:
    names = summary.get("Names") or []
    return names[0].lstrip("/") if names else summary["Id"][:12]


def _ports(raw: list[dict] | None) -> list[dict]:
    seen, out = set(), []
    for p in raw or []:
        key = (p.get("PublicPort"), p.get("PrivatePort"), p.get("Type"))
        if key in seen:
            continue
        seen.add(key)
        entry = {"container": p.get("PrivatePort"), "proto": p.get("Type", "tcp")}
        if p.get("PublicPort"):
            entry.update(host=p["PublicPort"], host_ip=p.get("IP"))
        out.append(entry)
    return sorted(out, key=lambda e: (e.get("host") or 0, e["container"] or 0))


def list_containers(client: Any) -> list[dict]:
    out = []
    for c in client.api.containers(all=True):
        labels = c.get("Labels") or {}
        out.append(
            {
                "id": c["Id"],
                "short_id": c["Id"][:12],
                "name": _name(c),
                "image": c.get("Image"),
                "image_id": c.get("ImageID"),
                "state": c.get("State"),
                "status": c.get("Status"),
                "created": c.get("Created"),
                "ports": _ports(c.get("Ports")),
                "app": labels.get(APP_LABEL),
                "stack": labels.get("com.docker.compose.project"),
                "service": labels.get("com.docker.compose.service"),
                "system": labels.get(SYSTEM_LABEL),
                "mounts": [
                    {"type": m.get("Type"), "name": m.get("Name"), "source": m.get("Source"), "destination": m.get("Destination")}
                    for m in c.get("Mounts") or []
                ],
                "networks": sorted(((c.get("NetworkSettings") or {}).get("Networks") or {}).keys()),
                "network_mode": (c.get("HostConfig") or {}).get("NetworkMode"),  # `container:<id>` — dzieli sieć z innym kontenerem
            }
        )
    return sorted(out, key=lambda c: c["name"])


def inspect_container(client: Any, cid: str) -> dict:
    return client.api.inspect_container(cid)


def container_action(client: Any, cid: str, action: str) -> None:
    if action not in CONTAINER_ACTIONS:
        raise ValueError(tr("node.unknown_action", action=action))
    try:
        getattr(client.api, action)(cid)
    except Exception as exc:
        if lost := limits.learn(client, str(exc)):  # kontener powstał z limitem, którego ten serwer nie zna
            raise ValueError(tr("node.limits.redeploy", what=limits.names(lost))) from exc
        if hint := limits.explain(str(exc), client):
            raise ValueError(hint) from exc
        raise


def remove_container(client: Any, cid: str, *, force: bool, volumes: bool) -> None:
    info = client.api.inspect_container(cid)
    if (info.get("Config", {}).get("Labels") or {}).get(SYSTEM_LABEL):
        raise PermissionError(tr("node.system_container"))
    client.api.remove_container(cid, force=force, v=volumes)


def container_top(client: Any, cid: str) -> dict:
    return client.api.top(cid)


# --- statystyki ---------------------------------------------------------------


def compute_stats(cur: dict, prev: dict | None) -> dict:
    cpu = 0.0
    if prev:
        cur_cpu, prev_cpu = cur.get("cpu_stats") or {}, prev.get("cpu_stats") or {}
        cpu_delta = (cur_cpu.get("cpu_usage") or {}).get("total_usage", 0) - (prev_cpu.get("cpu_usage") or {}).get(
            "total_usage", 0
        )
        sys_delta = cur_cpu.get("system_cpu_usage", 0) - prev_cpu.get("system_cpu_usage", 0)
        online = cur_cpu.get("online_cpus") or len((cur_cpu.get("cpu_usage") or {}).get("percpu_usage") or [1])
        if sys_delta > 0 and cpu_delta >= 0:
            cpu = cpu_delta / sys_delta * online * 100
    mem = cur.get("memory_stats") or {}
    details = mem.get("stats") or {}
    usage = max(mem.get("usage", 0) - details.get("inactive_file", details.get("cache", 0)), 0)
    limit = mem.get("limit") or 0
    rx = tx = 0
    for net in (cur.get("networks") or {}).values():
        rx += net.get("rx_bytes", 0)
        tx += net.get("tx_bytes", 0)
    read = write = 0
    for entry in (cur.get("blkio_stats") or {}).get("io_service_bytes_recursive") or []:
        if entry.get("op", "").lower() == "read":
            read += entry.get("value", 0)
        elif entry.get("op", "").lower() == "write":
            write += entry.get("value", 0)
    return {
        "cpu": round(cpu, 2),
        "mem_usage": usage,
        "mem_limit": limit,
        "mem": round(usage / limit * 100, 2) if limit else 0.0,
        "net_rx": rx,
        "net_tx": tx,
        "blk_read": read,
        "blk_write": write,
        "pids": (cur.get("pids_stats") or {}).get("current"),
    }


def stats_once(client: Any, cid: str) -> dict:
    """Jedna próbka z prawdziwym CPU% (daemon zbiera dwie próbki, ~1-2 s)."""
    raw = client.api.stats(cid, stream=False)
    return compute_stats(raw, raw.get("precpu_stats") and {"cpu_stats": raw["precpu_stats"]})


async def stats_stream(client: Any, cid: str, interval: float = 2.0) -> AsyncIterator[dict]:
    prev = None
    while True:
        raw = await asyncio.to_thread(client.api.stats, cid, stream=False, one_shot=True)
        yield compute_stats(raw, prev)
        prev = raw
        await asyncio.sleep(interval)


# --- logi ---------------------------------------------------------------------


async def follow_logs(client: Any, cid: str, *, tail: int = 200, follow: bool = True, timestamps: bool = False) -> AsyncIterator[str]:
    """Linie logów; przy rozłączeniu klienta zamyka strumień Dockera (bez wiszących wątków)."""
    try:
        stream = await asyncio.to_thread(
            client.api.logs, cid, stream=True, follow=follow, tail=tail, timestamps=timestamps
        )
    except Exception as exc:
        yield f"⚠️ Błąd odczytu logów Dockera: {exc}"
        return
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=1000)

    def pump() -> None:
        try:
            for chunk in stream:
                asyncio.run_coroutine_threadsafe(queue.put(chunk), loop).result()
        except Exception:  # noqa: BLE001 — zamknięty strumień kończy pompę
            pass
        finally:
            try:
                asyncio.run_coroutine_threadsafe(queue.put(None), loop).result(timeout=5)
            except Exception:  # noqa: BLE001
                pass

    threading.Thread(target=pump, name=f"logs-{cid[:12]}", daemon=True).start()
    buffer = b""
    try:
        while True:
            chunk = await queue.get()
            if chunk is None:
                break
            buffer += chunk
            *lines, buffer = buffer.split(b"\n")
            for line in lines:
                yield line.rstrip(b"\r").decode(errors="replace")
        if buffer:
            yield buffer.decode(errors="replace")
    finally:
        close = getattr(stream, "close", None)
        if close:
            await asyncio.to_thread(close)


# --- obrazy -------------------------------------------------------------------


def list_images(client: Any) -> list[dict]:
    used: dict[str, list[str]] = {}
    for c in client.api.containers(all=True):
        used.setdefault(c.get("ImageID", ""), []).append(_name(c))
    out = []
    for img in client.api.images():
        tags = [t for t in img.get("RepoTags") or [] if t != "<none>:<none>"]
        out.append(
            {
                "id": img["Id"],
                "short_id": img["Id"].split(":")[-1][:12],
                "tags": tags,
                "size": img.get("Size", 0),
                "created": img.get("Created"),
                "used_by": used.get(img["Id"], []),
                "dangling": not tags,
            }
        )
    return sorted(out, key=lambda i: (i["tags"][0] if i["tags"] else "~", i["id"]))


def pull_image(client: Any, job: Job, image: str, auth_config: dict | None = None) -> str:
    """Pobiera obraz, logując zmiany statusu warstw (bez zalewania logu paskiem postępu)."""
    from docker.utils import parse_repository_tag

    repo, tag = parse_repository_tag(image)
    tag = tag or "latest"
    full = f"{repo}@{tag}" if tag.startswith("sha256:") else f"{repo}:{tag}"  # powrót do wersji wskazuje obraz po sumie kontrolnej
    if "@" in full:  # suma kontrolna zawsze wskazuje to samo, więc obrazu, który już tu jest, nie trzeba pobierać
        try:
            client.api.inspect_image(full)
            return full
        except Exception:  # noqa: BLE001 — nie ma go na serwerze
            pass
    job.log(tr("node.pulling", image=full))
    last: dict[str, str] = {}
    try:
        events = client.api.pull(repo, tag=tag, stream=True, decode=True, auth_config=auth_config)
    except Exception as exc:
        clear = limits.host_error(exc, client)  # np. brak obrazu dla procesora ARM
        if clear is exc:
            raise
        raise clear from exc
    for event in events:
        if "error" in event:
            raise limits.host_error(JobFailed(event.get("error") or tr("node.pull_error")), client)
        status, layer = event.get("status", ""), event.get("id", "")
        if not layer:
            job.log(status)
        elif last.get(layer) != status and status not in ("Downloading", "Extracting", "Waiting"):
            job.log(f"{layer}: {status}")
        last[layer] = status
    return full


def remove_image(client: Any, image_id: str, force: bool = False) -> None:
    client.api.remove_image(image_id, force=force)


def prune_images(client: Any, all_unused: bool = False) -> dict:
    filters = {"dangling": False} if all_unused else {"dangling": True}
    return client.api.prune_images(filters=filters)


# --- wolumeny i sieci -----------------------------------------------------------


def list_volumes(client: Any) -> list[dict]:
    used: dict[str, list[str]] = {}
    for c in client.api.containers(all=True):
        for m in c.get("Mounts") or []:
            if m.get("Type") == "volume" and m.get("Name"):
                used.setdefault(m["Name"], []).append(_name(c))
    volumes = (client.api.volumes() or {}).get("Volumes") or []
    out = [
        {
            "name": v["Name"],
            "driver": v.get("Driver"),
            "mountpoint": v.get("Mountpoint"),
            "created": v.get("CreatedAt"),
            "labels": v.get("Labels") or {},
            "used_by": used.get(v["Name"], []),
        }
        for v in volumes
    ]
    return sorted(out, key=lambda v: v["name"])


def create_volume(client: Any, spec: VolumeSpec) -> dict:
    return client.api.create_volume(spec.name, driver=spec.driver, driver_opts=spec.driver_opts or None, labels=spec.labels or None)


def list_networks(client: Any) -> list[dict]:
    members: dict[str, list[str]] = {}
    for c in client.api.containers(all=True):
        for net in ((c.get("NetworkSettings") or {}).get("Networks") or {}).values():
            if net.get("NetworkID"):
                members.setdefault(net["NetworkID"], []).append(_name(c))
    out = []
    for n in client.api.networks():
        ipam = [cfg.get("Subnet") for cfg in ((n.get("IPAM") or {}).get("Config") or []) if cfg.get("Subnet")]
        out.append(
            {
                "id": n["Id"],
                "short_id": n["Id"][:12],
                "name": n["Name"],
                "driver": n.get("Driver"),
                "scope": n.get("Scope"),
                "internal": n.get("Internal", False),
                "attachable": n.get("Attachable", False),
                "subnets": ipam,
                "containers": members.get(n["Id"], []),
                "protected": n["Name"] in PROTECTED_NETWORKS,
            }
        )
    return sorted(out, key=lambda n: n["name"])


def create_network(client: Any, spec: NetworkSpec) -> dict:
    from docker.types import IPAMConfig, IPAMPool

    ipam = None
    if spec.subnet:
        ipam = IPAMConfig(pool_configs=[IPAMPool(subnet=spec.subnet, gateway=spec.gateway)])
    return client.api.create_network(
        spec.name,
        driver=spec.driver,
        internal=spec.internal,
        attachable=spec.attachable,
        enable_ipv6=spec.enable_ipv6,
        labels=spec.labels or None,
        options=spec.options or None,
        ipam=ipam,
    )


def remove_network(client: Any, network_id: str) -> None:
    info = client.api.inspect_network(network_id)
    if info.get("Name") in PROTECTED_NETWORKS:
        raise PermissionError(tr("node.network_protected"))
    client.api.remove_network(network_id)


CONFINED: dict[str, Any] = {"security_opt": ["no-new-privileges:true"]}
CONFINED_PIDS = 1024


def ensure_network(client: Any, name: str) -> None:
    if not any(n["Name"] == name for n in client.api.networks(names=[name])):  # filtr Dockera łapie też nazwy podobne (deployra-u1 → deployra-u12)
        client.api.create_network(name, driver="bridge", attachable=True, labels={SYSTEM_LABEL: "network"})


# --- uruchamianie kontenerów -------------------------------------------------


def run_container(client: Any, spec: ContainerSpec, start: bool = True, log: Callable[[str], None] | None = None) -> str:
    """Tworzy i uruchamia (chyba że `start=False`) kontener z bezpiecznej specyfikacji. Zwraca id. Limity, których serwer
    nie obsługuje, pomija `limits.launch`; `log` dostaje wtedy ostrzeżenie."""
    if spec.network and not spec.network.startswith("container:"):
        ensure_network(client, spec.network)
    port_bindings: dict[str, Any] = {}
    exposed = []
    for p in spec.ports:
        key = f"{p.container}/{p.protocol}"
        exposed.append((p.container, p.protocol))
        if p.host:
            port_bindings[key] = (p.host_ip, p.host) if p.host_ip else p.host
    binds = {v.source: {"bind": v.target, "mode": "ro" if v.read_only else "rw"} for v in spec.volumes}
    restart = None if spec.restart == "no" else {"Name": spec.restart, **({"MaximumRetryCount": 5} if spec.restart == "on-failure" else {})}

    def make(given: dict[str, Any]) -> str:
        host_config = client.api.create_host_config(
            port_bindings=port_bindings or None,
            binds=binds or None,
            restart_policy=restart,
            network_mode=spec.network or None,
            log_config={"Type": "json-file", "Config": {"max-size": "10m", "max-file": "3"}},
            **(CONFINED if spec.confined else {}),
            **given,
        )
        labels = dict(spec.labels or {})
        if spec.memory_mb and "mem_limit" not in given:
            labels[limits.LABEL] = str(spec.memory_mb)
        return client.api.create_container(
            spec.image,
            command=spec.command,
            working_dir=spec.working_dir,
            name=spec.name,
            environment=spec.env or None,
            labels=labels or None,
            ports=[p if proto == "tcp" else (p, proto) for p, proto in exposed] or None,
            host_config=host_config,
        )["Id"]

    return limits.launch(client, make, memory_mb=spec.memory_mb, cpus=spec.cpus, pids=CONFINED_PIDS if spec.confined else None,
                         start=start, log=log)  # fmt: skip


def find_container(client: Any, name: str) -> dict | None:
    for c in client.api.containers(all=True, filters={"name": f"^/{name}$"}):
        return c
    return None


def get_container_profile(client: Any, cid: str) -> dict:
    """Zwraca profil kontenera i listę dostępnych szybkich akcji."""
    info = client.api.inspect_container(cid)
    cfg = info.get("Config") or {}
    img = cfg.get("Image") or ""
    env = cfg.get("Env") or []
    ports = []
    for p in (cfg.get("ExposedPorts") or {}).keys():
        try:
            ports.append({"container": int(p.split("/")[0])})
        except (ValueError, IndexError):
            pass
    for p in ((info.get("NetworkSettings") or {}).get("Ports") or {}).keys():
        try:
            ports.append({"container": int(p.split("/")[0])})
        except (ValueError, IndexError):
            pass
    p = container_profiles.detect_profile(img, env, ports)
    return {
        "kind": p.kind,
        "title": p.title,
        "category": p.category,
        "icon": p.icon,
        "color": p.color,
        "can_dump": p.can_dump,
        "actions": [
            {
                "id": a.id,
                "label": a.label,
                "icon": a.icon,
                "style": a.style,
                "confirm": a.confirm,
                "is_dump": a.is_dump,
                "description": a.description,
            }
            for a in p.actions
        ],
    }


def pieces(file: Any) -> Iterator[bytes]:
    """Zawartość pliku po kawałku; na końcu (także przerwanym) plik jest zamykany, a tymczasowy znika."""
    with file:
        while part := file.read(CHUNK):
            yield part


def run_quick_action(client: Any, cid: str, action_id: str, spool: Callable[[], Any] = tempfile.TemporaryFile) -> tuple[int, str | BinaryIO, bool, str]:
    """Szybka akcja w kontenerze: (kod wyjścia, wynik, czy to plik, nazwa pliku). Zrzut bazy trafia od razu spakowany
    do pliku od `spool` i wraca przewinięty na początek."""
    info = client.api.inspect_container(cid)
    cfg = info.get("Config") or {}
    img = cfg.get("Image") or ""
    env = cfg.get("Env") or []
    ports = []
    for p in (cfg.get("ExposedPorts") or {}).keys():
        try:
            ports.append({"container": int(p.split("/")[0])})
        except (ValueError, IndexError):
            pass
    for p in ((info.get("NetworkSettings") or {}).get("Ports") or {}).keys():
        try:
            ports.append({"container": int(p.split("/")[0])})
        except (ValueError, IndexError):
            pass
    profile = container_profiles.detect_profile(img, env, ports)
    cmd, is_dump, filename = container_profiles.build_action_command(profile, action_id, env)
    if not is_dump:
        code, output = _exec(client, cid, cmd, EXEC_OUTPUT_LIMIT * 16)
        return code, output, False, ""

    exec_id = client.api.exec_create(cid, cmd)["Id"]
    file, size, warnings, last = spool(), 0, b"", b""
    try:
        with gzip.GzipFile(filename="", fileobj=file, mode="wb", compresslevel=DUMP_LEVEL) as packed:
            for data, warning in client.api.exec_start(exec_id, stream=True, demux=True):
                if data:
                    size, last = size + packed.write(data), data
                if warning:  # ostrzeżenia narzędzia nie mogą trafić do pliku
                    warnings = (warnings + warning)[-4000:]
        code = (client.api.exec_inspect(exec_id) or {}).get("ExitCode", 0)
        if code or not size:  # komunikat błędu nie może udawać kopii
            detail = (warnings or last).decode("utf-8", errors="replace").strip()[-500:]
            raise ValueError(tr("node.db.dump_failed", code=code, output=detail or "—"))
        file.seek(0)
    except BaseException:
        file.close()
        raise
    return 0, file, True, filename


# --- Zadania cykliczne: jednorazowe polecenie w działającym kontenerze -------------------------

EXEC_OUTPUT_LIMIT = 64 * 1024
# `timeout` (coreutils/busybox) ubija polecenie po limicie; bez niego polecenie działa, a panel przestaje czekać
EXEC_WITH_TIMEOUT = 'T="$1"; shift; if command -v timeout >/dev/null 2>&1; then exec timeout -s KILL "$T" "$@"; fi; exec "$@"'
TIMEOUT_CODES = (124, 137, 143)  # kody `timeout` i SIGKILL/SIGTERM po przekroczeniu limitu


def exec_command(client: Any, cid: str, cmd: list[str], timeout: int) -> dict:
    """Polecenie bez TTY: kod wyjścia, ogon wyniku (do 64 KB) i czas trwania; `timed_out` gdy minął limit."""
    started = time.monotonic()
    code, output = _exec(client, cid, ["sh", "-c", EXEC_WITH_TIMEOUT, "--", str(timeout), *cmd], EXEC_OUTPUT_LIMIT * 4)
    elapsed = time.monotonic() - started
    return {
        "exit_code": code,
        "output": output[-EXEC_OUTPUT_LIMIT:],
        "duration": round(elapsed, 2),
        "timed_out": code in TIMEOUT_CODES and elapsed >= timeout - 1,
    }


class _OneFileTar:
    """Archiwum tar z jednym plikiem, składane w trakcie wysyłania do Dockera, więc nie zajmuje pamięci ani dysku."""

    def __init__(self, info: Any, source: Any) -> None:
        head = info.tobuf()
        tail = bytes(-info.size % 512 + 1024)
        self._parts, self._size = [io.BytesIO(head), source, io.BytesIO(tail)], len(head) + info.size + len(tail)

    def __len__(self) -> int:  # `requests` bierze stąd Content-Length
        return self._size

    def __iter__(self) -> Iterator[bytes]:
        return iter(lambda: self.read(CHUNK), b"")

    def read(self, size: int = -1) -> bytes:
        if size < 0:
            return b"".join(self)
        while self._parts:
            if part := self._parts[0].read(size):
                return part
            self._parts.pop(0)
        return b""


def _unpacked(payload: bytes | Path) -> gzip.GzipFile:
    return gzip.open(payload if isinstance(payload, Path) else io.BytesIO(payload), "rb")


def restore_dump(client: Any, cid: str, payload: bytes | Path, room: Callable[[int], None] | None = None) -> dict:
    """Przywraca zrzut bazy (gzip, tak jak zwraca `dump_sql` / `dump_archive`) do działającego kontenera.

    Zrzut trafia do /tmp w kontenerze przez put_archive; polecenie z profilu czyta go i usuwa plik. `room` sprawdza,
    czy na dysku zmieści się rozpakowany zrzut.
    """
    info = client.api.inspect_container(cid)
    if not (info.get("State") or {}).get("Running"):
        raise ValueError("Przywracanie wymaga działającego kontenera bazy danych")
    cfg = info.get("Config") or {}
    env = cfg.get("Env") or []
    ports = []
    for p in list((cfg.get("ExposedPorts") or {}).keys()) + list(((info.get("NetworkSettings") or {}).get("Ports") or {}).keys()):
        try:
            ports.append({"container": int(p.split("/")[0])})
        except (ValueError, IndexError):
            pass
    profile = container_profiles.detect_profile(cfg.get("Image") or "", env, ports)
    remote = f"/tmp/deployra-restore-{uuid.uuid4().hex}"
    command = container_profiles.build_restore_command(profile, env, remote)
    entry = tarfile.TarInfo(remote.rpartition("/")[2])
    try:
        with _unpacked(payload) as raw:  # tar musi znać rozmiar z góry; przy okazji wychodzi uszkodzony plik
            entry.size = sum(map(len, iter(lambda: raw.read(CHUNK), b"")))
    except (OSError, EOFError, zlib.error) as exc:
        raise ValueError(f"Plik kopii nie jest poprawnym archiwum gzip: {exc}") from exc
    if room:
        room(entry.size)
    entry.mtime, entry.mode, (entry.uid, entry.gid) = int(time.time()), 0o644, _default_owner(info)
    with _unpacked(payload) as raw:
        client.api.put_archive(cid, "/tmp", _OneFileTar(entry, raw))
    code, output = _exec(client, cid, command, EXEC_OUTPUT_LIMIT)
    return {"exit_code": code, "output": output[-2000:]}


# --- test kopii bazy: przywrócenie w tymczasowym kontenerze ------------------------------------------

TEST_READY = 150  # s na pierwszy start serwera bazy
TEST_MEMORY = (256, 1024)  # MB: najmniej i najwięcej dla tymczasowego kontenera
_TEST_LOCK = threading.Lock()


def _free_memory(client: Any) -> int:
    """Wolny RAM (MB) serwera, na którym stoją kontenery. W LXC jądro pokazuje pamięć całej fizycznej maszyny, więc liczy się też
    to, ile RAM-u widzi Docker, bez zużycia kontenerów — świeżo, bo poprzednia próba mogła się skończyć przed chwilą."""
    import psutil

    from .usage import containers_memory

    free = psutil.virtual_memory().available
    if total := int((client.info() or {}).get("MemTotal") or 0):
        free = min(free, max(total - containers_memory(client), 0))
    return free // 1024**2


def restore_test(client: Any, cid: str, payload: bytes | Path, room: Callable[[int], None] | None = None) -> dict:
    """Sprawdza kopię bazy: stawia obok świeży kontener z tego samego obrazu (bez sieci i bez wolumenów), wczytuje do niego
    zrzut i liczy tabele. Prawdziwa baza nie jest ruszana, może być nawet zatrzymana."""
    info = client.api.inspect_container(cid)
    cfg = info.get("Config") or {}
    env = dict(item.split("=", 1) for item in cfg.get("Env") or [] if "=" in item)
    profile = container_profiles.detect_profile(cfg.get("Image") or "", env, [])
    if profile.kind not in container_profiles.RESTORABLE:
        raise ValueError(tr("node.db.test_unsupported", kind=profile.title))
    if any(key.endswith("_FILE") and key.startswith(("MYSQL_", "MARIADB_", "POSTGRES_", "MONGO_")) for key in env):
        raise ValueError(tr("node.db.test_secret_files"))  # hasło leży w pliku, którego nowy kontener nie ma
    own = int((info.get("HostConfig") or {}).get("Memory") or 0) // 1024**2
    memory = min(max(own or 512, TEST_MEMORY[0]), TEST_MEMORY[1])
    if not _TEST_LOCK.acquire(timeout=600):
        raise ValueError(tr("node.db.test_busy"))
    started, box = time.monotonic(), None
    try:
        free = _free_memory(client)
        if free < memory + 128:
            return {"skipped": True, "output": tr("node.db.test_no_memory", need=memory + 128, free=free)}
        for old in client.api.containers(all=True, filters={"label": f"{SYSTEM_LABEL}=dbtest"}):  # po przerwanym teście
            client.api.remove_container(old["Id"], force=True, v=True)
        spec = ContainerSpec(image=cfg["Image"], name=f"deployra-dbtest-{uuid.uuid4().hex[:8]}", command=container_profiles.trial_command(profile.kind, cfg.get("Cmd")), env=env,
                             network="none", restart="no", memory_mb=memory, labels={SYSTEM_LABEL: "dbtest"})  # fmt: skip
        box = run_container(client, spec)
        _wait_ready(client, box, profile.kind)
        result = restore_dump(client, box, payload, room)
        tables = None
        if not result["exit_code"] and (command := container_profiles.count_command(profile.kind, env)):
            code, output = _exec(client, box, command)
            last = output.strip().splitlines()[-1].strip() if output.strip() else ""
            tables = int(last) if code == 0 and last.isdigit() else None
        return {**result, "tables": tables, "seconds": round(time.monotonic() - started)}
    finally:
        try:
            if box:
                client.api.remove_container(box, force=True, v=True)
        finally:
            _TEST_LOCK.release()


def _wait_ready(client: Any, cid: str, kind: str) -> None:
    deadline = time.monotonic() + TEST_READY
    command = container_profiles.readiness_command(kind)
    while True:
        state = (client.api.inspect_container(cid).get("State") or {}).get("Running")
        if state and _exec(client, cid, command)[0] == 0:
            return
        if not state or time.monotonic() > deadline:
            logs = client.api.logs(cid, tail=15)
            text = logs.decode("utf-8", errors="replace") if isinstance(logs, bytes) else str(logs)
            raise ValueError(tr("node.db.test_not_started", logs=text.strip()[-600:]))
        time.sleep(1)


# --- Menedżer plików kontenera ------------------------------------------------
# Działający kontener: system plików kontenera przez `exec` (listowanie, usuwanie, mkdir) i archiwa Dockera
# (odczyt/zapis). Zatrzymany, restartujący się w kółko albo bez powłoki (tryb `offline`):
# - podpięte foldery (bind/wolumen) — bezpośrednio, gdy leżą w /srv/deployra (ta sama ścieżka w backendzie), a poza tym
#   jednorazowym kontenerem `alpine` z --volumes-from (backend nie widzi reszty dysku hosta),
# - reszta plików — z archiwum Dockera, a duże foldery z obrazu kontenera i listy zmian (`docker diff`).
# Docker nie umie usuwać plików w zatrzymanym kontenerze, więc usuwanie i zmiana nazwy działają tylko w podpiętych folderach.

FILES_HELPER = "alpine:3.20"
PROTECTED = ("/", "/bin", "/boot", "/dev", "/etc", "/lib", "/lib64", "/proc", "/root", "/sys", "/usr", "/var")
LIST_SCRIPT = (
    'TARGET="$1"; cd "$TARGET" 2>/dev/null || exit 2; '
    "for f in .* *; do "
    '[ "$f" = "." ] || [ "$f" = ".." ] && continue; '
    '[ ! -e "$f" ] && [ ! -L "$f" ] && continue; '
    'if [ -d "$f" ]; then T="dir"; S=0; '
    'elif [ -L "$f" ]; then T="link"; S=0; '
    'else T="file"; S=$(wc -c < "$f" 2>/dev/null || echo 0); fi; '
    'printf "%s\\t%s\\t%s\\n" "$T" "$S" "$f"; '
    "done"
)
NO_SHELL = (126, 127)  # exec: brak `sh` w obrazie (distroless, scratch)
KILLED = 137  # exec: kontener padł w trakcie polecenia
QUICK_LIST = (64 * 1024 * 1024, 2.0)  # listing z archiwum: ile bajtów i sekund, zanim spróbujemy przez obraz
FULL_LIST = (2 * 1024 * 1024 * 1024, 20.0)  # ostatnia deska ratunku; po przekroczeniu lista jest niepełna
MAX_STATS = 300  # tyle zmienionych plików folderu sprawdzamy pojedynczo


class StoppedContainer(ValueError):
    """Ścieżka poza podpiętymi folderami, a kontener nie działa."""


def _alive(info: dict) -> bool:
    """Czy w kontenerze da się uruchomić polecenie. W pętli restartów Docker podaje Running=true, ale `exec` odrzuca."""
    state = info.get("State") or {}
    return bool(state.get("Running")) and not state.get("Restarting") and not state.get("Paused")


def _clean(path: str) -> str:
    import posixpath

    norm = posixpath.normpath("/" + (path or "/").strip("/"))
    return "/" if norm in ("", ".", "//") else norm


def container_mounts(info: dict) -> list[dict]:
    return [
        {"type": m.get("Type") or "volume", "name": m.get("Name") or "", "source": m.get("Source") or "",
         "destination": m.get("Destination") or "", "rw": bool(m.get("RW", True))}
        for m in info.get("Mounts") or [] if m.get("Destination")
    ]  # fmt: skip


def mount_for(mounts: list[dict], path: str) -> dict | None:
    """Najgłębszy mount, pod którym leży ścieżka."""
    found = [m for m in mounts if path == m["destination"] or path.startswith(m["destination"].rstrip("/") + "/")]
    return max(found, key=lambda m: len(m["destination"]), default=None)


def _local_dir(mount: dict, path: str, srv_dir: Any) -> Any:
    """Ścieżka hosta dla bindu z /srv/deployra (backend ma ją pod tą samą ścieżką) albo None."""
    from pathlib import Path

    if not srv_dir or mount["type"] != "bind" or not mount["source"]:
        return None
    root = Path(srv_dir).resolve()
    source = Path(mount["source"])
    try:
        source.resolve().relative_to(root)
    except (ValueError, OSError):
        return None
    rest = path[len(mount["destination"].rstrip("/")):].lstrip("/")
    target = (source / rest).resolve() if rest else source.resolve()
    try:
        target.relative_to(source.resolve())  # symlink nie wyprowadzi poza folder
    except ValueError:
        return None
    return target


def _exec(client: Any, cid: str, cmd: list[str], keep: int | None = None) -> tuple[int, str]:
    """Polecenie w kontenerze: kod i wynik. `keep` zostawia z wyniku tylko końcówkę (tyle bajtów), resztę pomija od razu."""
    exec_id = client.api.exec_create(cid, cmd)["Id"]
    if keep is None:
        output = client.api.exec_start(exec_id)
    else:
        tail = bytearray()
        for part in client.api.exec_start(exec_id, stream=True):
            tail += part
            if len(tail) > 2 * keep:
                del tail[:-keep]
        output = bytes(tail[-keep:])
    code = (client.api.exec_inspect(exec_id) or {}).get("ExitCode", 0) or 0
    return int(code), output.decode("utf-8", errors="replace") if isinstance(output, bytes) else str(output)


def _helper(client: Any, cid: str, cmd: list[str], timeout: int = 120) -> tuple[int, str]:
    """Jednorazowy alpine z wolumenami i bindami kontenera (działa także dla zatrzymanego)."""
    try:
        client.api.inspect_image(FILES_HELPER)
    except Exception:  # noqa: BLE001 — pierwszy raz na węźle
        client.api.pull(FILES_HELPER)
    host_config = client.api.create_host_config(volumes_from=[cid], network_mode="none")
    hid = client.api.create_container(FILES_HELPER, command=cmd, labels={SYSTEM_LABEL: "files"}, host_config=host_config)["Id"]
    return _run_helper(client, hid, timeout)


def _image_shell(client: Any, cid: str, image: str, args: list[str]) -> tuple[int, str]:
    """`sh` z obrazu kontenera, bez sieci i z podpiętymi folderami tylko do odczytu. Aplikacja się nie uruchamia."""
    created: list[str] = []

    def make(given: dict[str, Any]) -> str:
        host_config = client.api.create_host_config(
            volumes_from=[f"{cid}:ro"], network_mode="none",
            log_config={"Type": "json-file", "Config": {"max-size": "10m", "max-file": "1"}}, **CONFINED, **given,
        )  # fmt: skip
        created[:] = [client.api.create_container(image, command=args, entrypoint=["sh"], user="0", labels={SYSTEM_LABEL: "files"},
                                                  host_config=host_config)["Id"]]  # fmt: skip
        return created[0]

    try:
        hid = limits.launch(client, make, memory_mb=128, pids=CONFINED_PIDS)
    except Exception:
        for left in created:
            client.api.remove_container(left, force=True)
        raise
    return _run_helper(client, hid, 15, started=True)


def _run_helper(client: Any, hid: str, timeout: int, started: bool = False) -> tuple[int, str]:
    try:
        if not started:
            client.api.start(hid)
        code = (client.api.wait(hid, timeout=timeout) or {}).get("StatusCode", 1)
        out = client.api.logs(hid, stdout=True, stderr=True)
    finally:
        try:
            client.api.remove_container(hid, force=True)
        except Exception:  # noqa: BLE001 — AutoRemove albo już go nie ma
            pass
    return int(code), out.decode("utf-8", errors="replace") if isinstance(out, bytes) else str(out)


def _parse_listing(text: str, directory: str) -> list[dict]:
    items = []
    for line in text.splitlines():
        parts = line.rstrip("\r").split("\t", 2)
        if len(parts) != 3 or parts[0] not in ("dir", "file", "link"):
            continue
        kind, size, name = parts
        items.append({"name": name, "path": f"{directory.rstrip('/')}/{name}", "type": kind, "is_dir": kind == "dir",
                      "size": int(size) if size.strip().isdigit() else 0})  # fmt: skip
    return items


def _scan(directory: Any, shown: str) -> list[dict]:
    items = []
    for entry in directory.iterdir():
        kind = "dir" if entry.is_dir() else "link" if entry.is_symlink() else "file"
        size = entry.lstat().st_size if kind == "file" else 0
        items.append({"name": entry.name, "path": f"{shown.rstrip('/')}/{entry.name}", "type": kind, "is_dir": kind == "dir", "size": size})
    return items


class _Enough(Exception):
    """Archiwum przekroczyło limit listowania."""


class _Limited:
    """Strumień kawałków z Dockera jako plik dla `tarfile`; przerywa po limicie bajtów albo czasu."""

    def __init__(self, chunks: Any, max_bytes: int, seconds: float) -> None:
        self._chunks, self._left, self._clock = iter(chunks), max_bytes, time.monotonic
        self._deadline, self._chunk, self._pos = time.monotonic() + seconds, b"", 0

    def read(self, size: int) -> bytes:
        parts = []
        while size:
            if self._pos >= len(self._chunk):
                if self._left <= 0 or self._clock() > self._deadline:
                    raise _Enough
                self._chunk, self._pos = next(self._chunks, b""), 0
                if not self._chunk:
                    break
                self._left -= len(self._chunk)
            part = self._chunk[self._pos : self._pos + size]
            self._pos += len(part)
            size -= len(part)
            parts.append(part)
        return b"".join(parts)


def _close(strm: Any) -> None:
    if hasattr(strm, "close"):
        strm.close()


def _list_archive(client: Any, cid: str, target: str, limit: tuple[int, float], hops: int = 5) -> tuple[list[dict], bool]:
    """Katalog odczytany z archiwum Dockera: (wpisy, czy lista jest pełna). Archiwum zawiera też całą zawartość plików,
    więc duży folder przerywamy po limicie."""
    import posixpath

    strm, _ = _archive(client, cid, target)
    found: dict[str, dict] = {}
    link, complete = None, True

    def add(name: str, kind: str, size: int = 0) -> None:
        found[name] = {"name": name, "path": f"{target.rstrip('/')}/{name}", "type": kind, "is_dir": kind == "dir", "size": size}

    try:
        root = None
        for member in tarfile.open(fileobj=_Limited(strm, *limit), mode="r|", bufsize=256 * 1024):
            name = member.name.strip("/")
            name = "" if name == "." else name.removeprefix("./")
            if root is None:  # pierwszy wpis to sam katalog
                if member.issym():
                    link = posixpath.normpath(posixpath.join(posixpath.dirname(target), member.linkname))
                    break
                if not member.isdir():
                    raise FileNotFoundError(tr("node.files.no_dir", path=target))
                root = f"{name}/" if name else ""
                continue
            child, _, deeper = name.removeprefix(root).partition("/")
            if deeper:
                if child not in found:
                    add(child, "dir")
            elif child:
                kind = "dir" if member.isdir() else "link" if member.issym() else "file"
                add(child, kind, member.size if kind == "file" else 0)
    except _Enough:
        complete = False
    finally:
        _close(strm)
    if link:
        if not hops:
            raise FileNotFoundError(tr("node.files.no_dir", path=target))
        items, complete = _list_archive(client, cid, link, limit, hops - 1)
        return [{**i, "path": f"{target.rstrip('/')}/{i['name']}"} for i in items], complete
    return list(found.values()), complete


def _stat(client: Any, cid: str, path: str) -> dict | None:
    """Rodzaj i rozmiar ścieżki w kontenerze (bez czytania zawartości); None, gdy jej nie ma."""
    try:
        strm, stat = client.api.get_archive(cid, path)
    except Exception:  # noqa: BLE001 — brak pliku
        return None
    _close(strm)
    mode = int((stat or {}).get("mode") or 0)  # bity trybu z Go: katalog 1<<31, dowiązanie 1<<27
    kind = "dir" if mode & (1 << 31) else "link" if mode & (1 << 27) else "file"
    return {"type": kind, "is_dir": kind == "dir", "size": int((stat or {}).get("size") or 0) if kind == "file" else 0}


def _list_image(client: Any, cid: str, image: str, target: str) -> list[dict]:
    """Duży katalog zatrzymanego kontenera: zawartość z obrazu plus to, co kontener zmienił (`docker diff`)."""
    code, out = _image_shell(client, cid, image, ["-c", LIST_SCRIPT, "--", target])
    if code not in (0, 2):
        raise RuntimeError(tr("node.files.exec_failed", error=out.strip()[:300]))
    found = {i["name"]: i for i in _parse_listing(out, target)} if code == 0 else {}
    prefix, changed, nested, exists = target.rstrip("/") + "/", {}, set(), code == 0
    for change in client.api.diff(cid) or []:
        path, kind = change.get("Path") or "", change.get("Kind")
        if path == target:
            exists = kind != 2
        elif path.startswith(prefix):
            name, _, deeper = path[len(prefix):].partition("/")
            if deeper:
                nested.add(name)
            else:
                changed[name] = kind
    if not exists:
        raise FileNotFoundError(tr("node.files.no_dir", path=target))
    checked = 0
    for name, kind in changed.items():
        if kind == 2:  # usunięty
            found.pop(name, None)
            continue
        if name in found and found[name]["is_dir"]:  # zmieniło się coś w środku
            continue
        stat = None
        if name not in nested and checked < MAX_STATS:
            checked += 1
            stat = _stat(client, cid, prefix + name)
        guess = "dir" if name in nested else "file"
        found[name] = {"name": name, "path": prefix + name, "type": guess, "is_dir": guess == "dir", "size": 0, **(stat or {})}
    return list(found.values())


def _list_offline(client: Any, cid: str, info: dict, target: str) -> tuple[list[dict], bool]:
    """Katalog kontenera, w którym nie da się uruchomić polecenia: (wpisy, czy lista jest pełna)."""
    if target != "/":  # cały system plików i tak nie zmieści się w limicie
        items, complete = _list_archive(client, cid, target, QUICK_LIST)
        if complete:
            return items, True
    try:
        return _list_image(client, cid, info.get("Image") or (info.get("Config") or {}).get("Image") or "", target), True
    except FileNotFoundError:
        raise
    except Exception:  # noqa: BLE001 — obraz bez powłoki albo na inny procesor
        return _list_archive(client, cid, target, FULL_LIST)


def list_container_files(client: Any, cid: str, path: str = "/", srv_dir: Any = None) -> dict:
    """Zawartość katalogu kontenera — także zatrzymanego, w pętli restartów i bez powłoki (`mode` = `offline`).

    `can_modify` mówi, czy w tym katalogu da się usuwać i zmieniać nazwy, a `partial`, że lista jest niepełna."""
    target = _clean(path)
    info = client.api.inspect_container(cid)
    mounts = container_mounts(info)
    running = _alive(info)
    result = {"path": target, "mounts": mounts, "running": running, "mode": "container", "can_modify": True, "partial": False}

    if running:
        try:
            code, out = _exec(client, cid, ["sh", "-c", LIST_SCRIPT, "--", target])
        except Exception as exc:  # noqa: BLE001 — np. kontener zatrzymał się w międzyczasie
            code, out = NO_SHELL[0], str(exc)
        if code == 2:
            raise FileNotFoundError(tr("node.files.no_dir", path=target))
        if code == 0:
            items = _parse_listing(out, target)
            items.sort(key=lambda x: (not x["is_dir"], x["name"].lower()))
            return {**result, "items": items}
        if code not in (*NO_SHELL, KILLED):
            raise RuntimeError(tr("node.files.exec_failed", error=out.strip()[:300]))

    mount = mount_for(mounts, target)
    result.update(mode="offline", can_modify=bool(mount and mount["rw"]))
    if not mount:
        try:
            items, complete = _list_offline(client, cid, info, target)
            items.sort(key=lambda x: (not x["is_dir"], x["name"].lower()))
            return {**result, "items": items, "partial": not complete}
        except FileNotFoundError:
            if target != "/":
                raise
        except Exception as exc:  # noqa: BLE001 — z głównego katalogu da się jeszcze wejść do podpiętych folderów
            if target != "/":
                raise RuntimeError(tr("node.files.exec_failed", error=str(exc)[:300])) from exc
        result["mode"] = "mounts"
        items = [{"name": m["destination"], "path": m["destination"], "type": "mount", "is_dir": True, "size": 0, "mount": m}
                 for m in sorted(mounts, key=lambda m: m["destination"])]  # fmt: skip
        return {**result, "path": "/", "items": items}
    local = _local_dir(mount, target, srv_dir)
    if local is not None:
        if not local.is_dir():
            raise FileNotFoundError(tr("node.files.no_dir", path=target))
        items = _scan(local, target)
    else:
        try:
            code, out = _helper(client, cid, ["sh", "-c", LIST_SCRIPT, "--", target])
        except Exception:  # noqa: BLE001 — np. nie da się pobrać obrazu pomocnika
            code, out = NO_SHELL[0], ""
        if code == 2:
            raise FileNotFoundError(tr("node.files.no_dir", path=target))
        if code == 0:
            items = _parse_listing(out, target)
        else:
            items, complete = _list_archive(client, cid, target, FULL_LIST)
            result["partial"] = not complete
    items.sort(key=lambda x: (not x["is_dir"], x["name"].lower()))
    return {**result, "items": items}


def _archive(client: Any, cid: str, path: str) -> tuple[Any, dict]:
    try:
        return client.api.get_archive(cid, path)
    except Exception as exc:  # noqa: BLE001 — brak pliku albo uprawnień
        raise FileNotFoundError(tr("node.files.cant_read", path=path, error=exc)) from exc


def _open_archive(strm: Any) -> tuple[Any, Any]:
    """Archiwum Dockera czytane po kolei, prosto z połączenia, i jego pierwszy wpis."""
    tar = tarfile.open(fileobj=_Limited(strm, sys.maxsize, float("inf")), mode="r|", bufsize=CHUNK)
    member = tar.next()
    if member is None:
        raise FileNotFoundError(tr("node.files.empty_archive"))
    return tar, member


def read_container_file(client: Any, cid: str, path: str, max_bytes: int = 2 * 1024 * 1024) -> dict:
    """Odczyt pliku przez archiwum Dockera — działa także na zatrzymanym kontenerze."""
    import posixpath

    clean_path = _clean(path)
    strm, stat = _archive(client, cid, clean_path)
    if stat.get("size", 0) > 64 * 1024 * 1024:
        raise ValueError(tr("node.files.too_big"))
    tar, member = _open_archive(strm)
    if member.isdir():
        raise IsADirectoryError(tr("node.files.is_dir", path=clean_path))
    raw = tar.extractfile(member).read(max_bytes + 1) if member.isfile() else b""
    truncated = len(raw) > max_bytes
    raw = raw[:max_bytes]
    is_binary = b"\x00" in raw[:4096]
    return {
        "path": clean_path, "name": stat.get("name") or posixpath.basename(clean_path), "size": stat.get("size", len(raw)),
        "is_binary": is_binary, "truncated": truncated, "content": "" if is_binary else raw.decode("utf-8", errors="replace"),
    }  # fmt: skip


def download_container_file(client: Any, cid: str, path: str, spool: Callable[[], Any] = tempfile.TemporaryFile) -> tuple[str, Iterator[bytes], int]:
    """Plik do pobrania: (nazwa, kawałki, rozmiar). Plik idzie prosto z Dockera, a folder jako ZIP przez plik od `spool`."""
    import posixpath
    import zipfile

    clean_path = _clean(path)
    strm, stat = _archive(client, cid, clean_path)
    name = stat.get("name") or posixpath.basename(clean_path) or "root"
    tar, first = _open_archive(strm)
    if first.isfile():
        return name, pieces(tar.extractfile(first)), first.size
    if not first.isdir():
        raise FileNotFoundError(tr("node.files.not_file", path=clean_path))
    out = spool()
    try:
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=DUMP_LEVEL) as zf:
            for member in tar:  # TarFile zwraca też wpis wczytany przez next()
                if member.isdir():
                    zf.writestr(member.name.rstrip("/") + "/", b"")
                elif member.isfile():  # dowiązania i urządzenia pomijamy
                    entry = zipfile.ZipInfo(member.name, max(time.localtime(member.mtime)[:6], (1980, 1, 1, 0, 0, 0)))
                    entry.compress_type, entry.file_size = zipfile.ZIP_DEFLATED, member.size
                    entry.external_attr = (member.mode & 0o777 or 0o644) << 16
                    with zf.open(entry, "w") as target:
                        shutil.copyfileobj(tar.extractfile(member), target, CHUNK)
        size = out.tell()
        out.seek(0)
    except BaseException:
        out.close()
        raise
    return f"{name}.zip", pieces(out), size


def _rel_parts(rel: str) -> list[str]:
    """Ścieżka względna z przeglądarki (wgrywanie folderu) → bezpieczne segmenty, bez `..`."""
    parts = [p for p in rel.replace("\\", "/").split("/") if p not in ("", ".")]
    if not parts or ".." in parts:
        raise ValueError(tr("node.files.bad_path"))
    return parts


def upload_container_tar(client: Any, cid: str, directory: str, archive_path: str) -> list[dict]:
    """Archiwum tar z panelu (pliki i całe foldery) → kontener, bez wczytywania do pamięci.

    Wpisy przepisujemy do nowego archiwum na dysku: tylko zwykłe pliki i katalogi o bezpiecznych ścieżkach, właściciel
    jak użytkownik kontenera. put_archive dostaje plik, więc docker-py wysyła go strumieniem — duży folder pluginów
    nie przekracza limitu pamięci węzła.
    """
    target = _clean(directory)
    uid, gid = _default_owner(client.api.inspect_container(cid))
    now = int(time.time())
    done = []
    with tempfile.TemporaryFile() as out:
        with tarfile.open(archive_path, "r") as src, tarfile.open(fileobj=out, mode="w") as dst:
            for member in src:
                if not (member.isfile() or member.isdir()):
                    raise ValueError(tr("node.files.bad_path"))
                info = tarfile.TarInfo(name="/".join(_rel_parts(member.name)))
                info.mtime, info.uid, info.gid = now, uid, gid
                if member.isdir():
                    info.type, info.mode = tarfile.DIRTYPE, 0o755
                    dst.addfile(info)
                    continue
                info.size, info.mode = member.size, 0o644
                dst.addfile(info, src.extractfile(member))
                done.append({"name": info.name, "size": member.size})
        out.seek(0)
        client.api.put_archive(cid, target, out)
    return done


def upload_container_tree(client: Any, cid: str, directory: str, files: list[tuple[str, bytes]]) -> list[dict]:
    """Wiele plików (także z podfolderami) jednym archiwum — put_archive sam tworzy brakujące foldery."""
    target = _clean(directory)
    uid, gid = _default_owner(client.api.inspect_container(cid))
    now = int(time.time())
    tar_stream, dirs, done = io.BytesIO(), set(), []
    with tarfile.open(fileobj=tar_stream, mode="w") as tar:
        for rel, data in files:
            parts = _rel_parts(rel)
            for depth in range(1, len(parts)):
                folder = "/".join(parts[:depth])
                if folder not in dirs:
                    dirs.add(folder)
                    info = tarfile.TarInfo(name=folder)
                    info.type, info.mode, info.mtime, info.uid, info.gid = tarfile.DIRTYPE, 0o755, now, uid, gid
                    tar.addfile(info)
            info = tarfile.TarInfo(name="/".join(parts))
            info.size, info.mtime, info.mode, info.uid, info.gid = len(data), now, 0o644, uid, gid
            tar.addfile(info, io.BytesIO(data))
            done.append({"name": "/".join(parts), "size": len(data)})
    client.api.put_archive(cid, target, tar_stream.getvalue())
    return done


def _owner(client: Any, cid: str, path: str) -> tuple[int, int, int] | None:
    """(uid, gid, tryb) istniejącego pliku — zapis nie zmienia właściciela ani uprawnień."""
    try:
        strm, _ = client.api.get_archive(cid, path)
    except Exception:  # noqa: BLE001 — nowy plik
        return None
    try:
        _, member = _open_archive(strm)  # sam nagłówek, bez czytania pliku
    except Exception:  # noqa: BLE001
        return None
    return (member.uid, member.gid, member.mode) if member.isfile() else None


def _default_owner(info: dict) -> tuple[int, int]:
    """Nowe pliki dostają użytkownika kontenera (Config.User „1000:1000”), jeśli jest liczbowy."""
    user = ((info.get("Config") or {}).get("User") or "").split(":")
    uid = int(user[0]) if user[0].isdigit() else 0
    gid = int(user[1]) if len(user) > 1 and user[1].isdigit() else uid
    return uid, gid


def write_container_file(client: Any, cid: str, path: str, content: str | bytes) -> dict:
    """Zapis pliku przez put_archive (także w zatrzymanym kontenerze); zachowuje właściciela i tryb."""
    import posixpath
    clean_path = _clean(path)
    if clean_path == "/":
        raise ValueError(tr("node.files.bad_path"))
    data = content.encode("utf-8") if isinstance(content, str) else content
    directory, filename = posixpath.split(clean_path)
    existing = _owner(client, cid, clean_path)
    if existing:
        uid, gid, mode = existing
    else:
        uid, gid = _default_owner(client.api.inspect_container(cid))
        mode = 0o644
    tar_stream = io.BytesIO()
    with tarfile.open(fileobj=tar_stream, mode="w") as tar:
        info = tarfile.TarInfo(name=filename)
        info.size, info.mtime, info.mode, info.uid, info.gid = len(data), int(time.time()), mode, uid, gid
        tar.addfile(info, io.BytesIO(data))
    client.api.put_archive(cid, directory or "/", tar_stream.getvalue())
    return {"ok": True, "path": clean_path, "size": len(data)}


def _run_anywhere(client: Any, cid: str, cmd: list[str], path: str) -> None:
    """Polecenie na ścieżce: w działającym kontenerze `exec`, w zatrzymanym — pomocnik na podpiętym folderze."""
    info = client.api.inspect_container(cid)
    if _alive(info):
        try:
            code, out = _exec(client, cid, cmd)
        except Exception as exc:  # noqa: BLE001 — np. kontener zatrzymał się w międzyczasie
            code, out = NO_SHELL[0], str(exc)
        if code not in (*NO_SHELL, KILLED):
            if code != 0:
                raise RuntimeError(tr("node.files.exec_failed", error=out.strip()[:300]))
            return
    mount = mount_for(container_mounts(info), path)
    if not mount or path == mount["destination"]:
        raise StoppedContainer(tr("node.files.stopped_only_mounts"))
    if not mount["rw"]:
        raise PermissionError(tr("node.files.read_only", path=mount["destination"]))
    code, out = _helper(client, cid, cmd)
    if code != 0:
        raise RuntimeError(tr("node.files.exec_failed", error=out.strip()[:300]))


def delete_container_file(client: Any, cid: str, path: str) -> dict:
    clean_path = _clean(path)
    if clean_path in PROTECTED:
        raise ValueError(tr("node.files.protected", path=clean_path))
    _run_anywhere(client, cid, ["rm", "-rf", "--", clean_path], clean_path)
    return {"ok": True, "path": clean_path}


# $1 → $2 bez nadpisywania istniejącego (kod 17 = już jest); ścieżki jako argumenty, nie w treści skryptu
RENAME_SCRIPT = 'if [ -e "$2" ] || [ -L "$2" ]; then echo DEPLOYRA_EXISTS; exit 17; fi; mv -- "$1" "$2"'


def rename_container_path(client: Any, cid: str, path: str, name: str) -> dict:
    """Nowa nazwa pliku albo folderu w tym samym katalogu (bez przenoszenia gdzie indziej)."""
    import posixpath

    source, name = _clean(path), (name or "").strip()
    if not name or name in (".", "..") or len(name) > 255 or any(ch in name for ch in "/\\\x00\n\r"):
        raise ValueError(tr("node.files.bad_name"))
    target = posixpath.join(posixpath.dirname(source), name)
    if source in PROTECTED or target in PROTECTED:
        raise ValueError(tr("node.files.protected_rename", path=source))
    if target == source:
        return {"ok": True, "path": target}
    try:
        _run_anywhere(client, cid, ["sh", "-c", RENAME_SCRIPT, "sh", source, target], source)
    except RuntimeError as exc:
        if "DEPLOYRA_EXISTS" in str(exc):
            raise ValueError(tr("node.files.exists", name=name)) from None
        raise
    return {"ok": True, "path": target}


def _mkdir_archive(client: Any, cid: str, path: str) -> None:
    """Nowy folder przez put_archive. Istniejących nie dotyka, żeby nie zmienić im właściciela i uprawnień."""
    import posixpath
    base, missing = path, []
    while base != "/" and _stat(client, cid, base) is None:
        base, name = posixpath.split(base)
        missing.insert(0, name)
    if not missing:
        return
    uid, gid = _default_owner(client.api.inspect_container(cid))
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        for depth in range(1, len(missing) + 1):
            info = tarfile.TarInfo("/".join(missing[:depth]))
            info.type, info.mode, info.mtime, info.uid, info.gid = tarfile.DIRTYPE, 0o755, int(time.time()), uid, gid
            tar.addfile(info)
    client.api.put_archive(cid, base, out.getvalue())


def mkdir_container(client: Any, cid: str, path: str) -> dict:
    clean_path = _clean(path)
    try:
        _run_anywhere(client, cid, ["mkdir", "-p", "--", clean_path], clean_path)
    except StoppedContainer:
        _mkdir_archive(client, cid, clean_path)
    return {"ok": True, "path": clean_path}
