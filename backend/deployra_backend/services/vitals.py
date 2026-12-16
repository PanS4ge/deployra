"""Próbkowanie zasobów hosta w tle (bez blokującego `cpu_percent(interval=1)`)."""

from __future__ import annotations

import os
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as WaitTimeout
from pathlib import Path
from typing import Any, Callable

import psutil

# /proc/meminfo widziany przez kontener Dockera to pamięć jądra — w LXC/VPS-ie kontenerowym (mikr.us, OpenVZ, Proxmox CT)
# całego fizycznego hosta (np. 128 GB zamiast 2 GB). Prawdziwy widok dają: plik meminfo hosta podmontowany do kontenera
# (lxcfs), limit cgroup albo MemTotal z `docker info` (dockerd czyta meminfo w przestrzeni LXC).
MEMINFO_CANDIDATES = ("/host/proc/meminfo",)
UNLIMITED = 1 << 60
ASK_WAIT = 2.0  # s — tyle odczyt zasobów czeka na Dockera; dalej bierze poprzednią wartość


def parse_meminfo(text: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        parts = rest.split()
        if parts and parts[0].isdigit():
            out[key.strip()] = int(parts[0]) * (1024 if len(parts) > 1 and parts[1].lower() == "kb" else 1)
    return out


def _read_int(path: Path) -> int | None:
    try:
        raw = path.read_text().strip()
    except OSError:
        return None
    if not raw or raw == "max" or not raw.isdigit():
        return None
    value = int(raw)
    return value if 0 < value < UNLIMITED else None


def cgroup_memory(root: Path = Path("/sys/fs/cgroup")) -> tuple[int, int] | None:
    """(limit, użycie) z cgroup v2 / v1 — tylko gdy jest prawdziwy limit."""
    v2_limit = _read_int(root / "memory.max")
    if v2_limit:
        used = _read_int(root / "memory.current") or 0
        try:
            stat = dict(line.split(" ", 1) for line in (root / "memory.stat").read_text().splitlines() if " " in line)
            used -= int(stat.get("inactive_file", "0"))  # jak `docker stats`: bez pamięci podręcznej plików
        except (OSError, ValueError):
            pass
        return v2_limit, max(used, 0)
    v1_limit = _read_int(root / "memory" / "memory.limit_in_bytes")
    if v1_limit:
        return v1_limit, _read_int(root / "memory" / "memory.usage_in_bytes") or 0
    return None


class HostMemory:
    """Pamięć hosta, na którym naprawdę działają aplikacje — a nie fizycznej maszyny pod LXC."""

    def __init__(self, meminfo_paths: tuple[str, ...] | None = None, docker_total: Callable[[], int | None] | None = None,
                 containers_used: Callable[[], int | None] | None = None, in_docker: bool | None = None) -> None:  # fmt: skip
        env = os.environ.get("DEPLOYRA_MEMINFO", "").strip()
        self.meminfo_paths = tuple(p for p in ((env,) if env else ()) + (meminfo_paths if meminfo_paths is not None else MEMINFO_CANDIDATES) if p)
        self.docker_total = docker_total
        self.containers_used = containers_used
        # w kontenerze limit cgroup to limit samego węzła (mem_limit 192m), a nie RAM hosta
        self.in_docker = Path("/.dockerenv").exists() if in_docker is None else in_docker
        self._pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="deployra-memory")
        self._lock = threading.Lock()
        self._running: dict[str, Future] = {}
        self._asked: dict[str, float] = {}
        self._answers: dict[str, int] = {}

    def _from_meminfo(self) -> dict[str, Any] | None:
        for path in self.meminfo_paths:
            try:
                info = parse_meminfo(Path(path).read_text())
            except OSError:
                continue
            total = info.get("MemTotal")
            if not total:
                continue
            available = info.get("MemAvailable", info.get("MemFree", 0) + info.get("Cached", 0) + info.get("Buffers", 0))
            swap_total, swap_free = info.get("SwapTotal", 0), info.get("SwapFree", 0)
            return {"total": total, "used": max(total - available, 0), "source": "meminfo",
                    "swap": round((swap_total - swap_free) / swap_total * 100, 1) if swap_total else 0.0}  # fmt: skip
        return None

    def _ask(self, name: str, source: Callable[[], int | None] | None, max_age: float) -> int | None:
        """Ostatnia odpowiedź Dockera; odświeża się w tle. Zacięty Docker nie może wstrzymać odczytu zasobów —
        to po nim panel ma poznać, że Docker stoi."""
        if not source:
            return None
        with self._lock:
            running = self._running.get(name)
            fresh = (running is None or running.done()) and time.time() - self._asked.get(name, 0.0) > max_age
            if fresh:
                self._asked[name] = time.time()
                running = self._running[name] = self._pool.submit(self._refresh, name, source)
        if fresh:
            try:
                running.result(timeout=ASK_WAIT)
            except WaitTimeout:
                pass
        return self._answers.get(name)

    def _refresh(self, name: str, source: Callable[[], int | None]) -> None:
        try:
            value = source()
        except Exception:  # noqa: BLE001 — Docker chwilowo niedostępny: zostaje poprzednia wartość
            return
        if value is not None:
            self._answers[name] = value

    def _docker(self) -> int | None:
        return self._ask("total", self.docker_total, 300)

    def _containers(self) -> int | None:
        """Suma pamięci kontenerów (jak `docker stats`) — co minutę, bo pytanie Dockera kosztuje."""
        return self._ask("used", self.containers_used, 60)

    def read(self) -> dict[str, Any]:
        found = self._from_meminfo()
        if found:
            return found
        mem = psutil.virtual_memory()
        total, used = mem.total, mem.total - mem.available
        out: dict[str, Any] = {"total": total, "used": used, "source": "psutil", "swap": psutil.swap_memory().percent}
        docker_total = self._docker()
        if docker_total and docker_total < total * 0.9:  # widok LXC mniejszy niż jądro — psutil pokazuje fizyczny host
            used_now = self._containers()
            out.update(total=docker_total, used=min(used_now, docker_total) if used_now is not None else None, source="docker",
                       swap=None)  # fmt: skip
            return out
        group = cgroup_memory()
        if group and group[0] < total * 0.9 and not self.in_docker:  # węzeł natywnie w LXC / systemd z limitem
            out.update(total=group[0], used=max(min(group[1], group[0]), 0), source="cgroup")
        return out


def format_bytes(size: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.0f}{unit}" if unit in ("B", "KB") else f"{size:.1f}{unit}"
        size /= 1024
    return f"{size:.1f}TB"


class VitalsSampler:
    def __init__(self, interval: float = 4.0, disk_path: str = "/", lite_mode: bool = False, memory: HostMemory | None = None) -> None:
        self.interval = interval
        self.memory = memory or HostMemory(meminfo_paths=())
        self.disk_path = disk_path
        self.lite_mode = lite_mode
        self._latest: dict[str, Any] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_requested: float = time.time()
        self._last_sample_time: float = 0.0
        if not lite_mode:
            psutil.cpu_percent(None)
            psutil.cpu_percent(None, percpu=True)

    def start(self) -> None:
        if self.lite_mode:
            return  # W trybie Lite brak pętli w tle — oszczędność pamięci i CPU
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="vitals", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            self.sample()
            # Tryb oszczędzania energii dla małych urządzeń (np. Raspberry Pi Zero, VPS 512MB):
            # gdy nikt nie odpytuje o metryki przez >60s, zmniejszamy częstotliwość próbkowania
            idle = (time.time() - self._last_requested) > 60.0
            delay = (self.interval * 2.5) if idle else self.interval
            self._stop.wait(delay)

    def sample(self) -> dict[str, Any]:
        mem = self.memory.read()
        try:
            disk = psutil.disk_usage(self.disk_path)
            disk_info = {"disk": disk.percent, "disk_total": disk.total, "disk_used": disk.used}
        except OSError:
            disk_info = {"disk": None, "disk_total": None, "disk_used": None}
        try:
            load = list(psutil.getloadavg())
        except (AttributeError, OSError):
            load = None
        try:
            net = psutil.net_io_counters()
            net_rx, net_tx = net.bytes_recv, net.bytes_sent
        except Exception:
            net_rx, net_tx = 0, 0
        data = {
            "cpu": psutil.cpu_percent(None),
            "cores": [] if self.lite_mode else psutil.cpu_percent(None, percpu=True),
            "ram": round(mem["used"] / mem["total"] * 100, 1) if mem.get("used") is not None and mem["total"] else None,
            "ram_total": mem["total"],
            "ram_used": mem.get("used"),
            "ram_source": mem["source"],
            "swap": mem.get("swap"),
            "load": load,
            "uptime": int(time.time() - psutil.boot_time()),
            "net_rx": net_rx,
            "net_tx": net_tx,
            "ts": time.time(),
            **disk_info,
        }
        with self._lock:
            self._latest = data
            self._last_sample_time = time.time()
        return data

    def latest(self) -> dict[str, Any]:
        self._last_requested = time.time()
        now = time.time()
        with self._lock:
            if self._latest and (now - self._last_sample_time < 3.0):
                return dict(self._latest)
        return self.sample()

    def static_info(self) -> dict[str, Any]:
        total = self.memory.read()["total"]
        return {
            "cpu_physical": psutil.cpu_count(logical=False),
            "cpu_logical": psutil.cpu_count(logical=True),
            "ram_total": total,
            "ram_human": format_bytes(total),
        }
