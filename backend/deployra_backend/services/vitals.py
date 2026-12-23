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
# całego fizycznego hosta (np. 128 GB zamiast 2 GB). Prawdziwy widok daje plik meminfo hosta podmontowany do kontenera, ale nie
# w LXC: lxcfs podaje każdemu pamięć jego własnej grupy, więc węzeł czyta tam swój limit (192 MB) i swoje zużycie. W LXC ile jest
# RAM-u, mówi MemTotal z `docker info` (dockerd stoi obok kontenerów, bez ich limitów), a zużycie to suma kontenerów.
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


def on_lxcfs(path: str, mountinfo: Path = Path("/proc/self/mountinfo")) -> bool:
    """Czy plik pochodzi z lxcfs, czyli opisuje pamięć tego, kto go czyta, a nie całego serwera."""
    try:
        lines = mountinfo.read_text(errors="replace").splitlines()
    except OSError:
        return False
    mounts = (line.partition(" - ") for line in lines)
    return any(left.split()[4:5] == [path] and right.startswith("fuse.lxcfs") for left, _, right in mounts)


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
            return {"total": total, "used": max(total - available, 0), "source": "meminfo", "own": on_lxcfs(path),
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

    def _from_docker(self, total: int) -> dict[str, Any]:
        used = self._containers()
        return {"total": total, "used": min(used, total) if used is not None else None, "source": "docker", "swap": None}

    def read(self) -> dict[str, Any]:
        found = self._from_meminfo()
        if found:
            own, docker_total = found.pop("own"), self._docker()
            if docker_total and (own or abs(docker_total - found["total"]) > docker_total * 0.1):
                return self._from_docker(docker_total)
            return found
        mem = psutil.virtual_memory()
        total, used = mem.total, mem.total - mem.available
        docker_total = self._docker()
        if docker_total and docker_total < total * 0.9:  # widok LXC mniejszy niż jądro — psutil pokazuje fizyczny host
            return self._from_docker(docker_total)
        out: dict[str, Any] = {"total": total, "used": used, "source": "psutil", "swap": psutil.swap_memory().percent}
        group = cgroup_memory()
        if group and group[0] < total * 0.9 and not self.in_docker:  # węzeł natywnie w LXC / systemd z limitem
            out.update(total=group[0], used=max(min(group[1], group[0]), 0), source="cgroup")
        return out


# interfejsy, przez które nic nie wychodzi z serwera samo z siebie: ich ruch i tak przechodzi przez kartę sieciową
VIRTUAL_NET = ("lo", "veth", "docker", "br-", "wg", "tun", "tap", "tailscale", "zt", "virbr", "vnet", "fwbr", "fwpr", "fwln", "cni", "flannel", "cali", "dummy", "ifb")


def default_interface(proc: Path = Path("/proc/net")) -> str | None:
    """Interfejs trasy domyślnej (najmniejsza metryka), IPv4 przed IPv6."""
    found: list[tuple[int, int, str]] = []
    try:
        for line in (proc / "route").read_text().splitlines()[1:]:
            part = line.split()
            if len(part) >= 8 and part[1] == "00000000" and part[7] == "00000000" and int(part[3], 16) & 1:
                found.append((0, int(part[6]), part[0]))
    except (OSError, ValueError):
        pass
    try:
        for line in (proc / "ipv6_route").read_text().splitlines():
            part = line.split()
            if len(part) >= 10 and part[0] == "0" * 32 and part[1] == "00" and int(part[8], 16) & 1:
                found.append((1, int(part[5], 16), part[9]))
    except (OSError, ValueError):
        pass
    real = [item for item in found if not item[2].startswith(VIRTUAL_NET)]  # trasa przez VPN: liczy się karta pod nim
    return min(real)[2] if real else None


def wan_traffic(counters: dict[str, Any], proc: Path = Path("/proc/net"), sys_net: Path = Path("/sys/class/net")) -> dict[str, Any]:
    """Liczniki łącza, z którego rozlicza dostawca: {wan_if, wan_rx, wan_tx}; puste, gdy nie wiadomo, które to łącze.

    Na moście (Proxmox: vmbr0) liczy się karta, która do niego należy, bo most widzi tylko ruch samego hosta, bez maszyn."""
    name = default_interface(proc)
    names = [name] if name else [n for n in counters if not n.startswith(VIRTUAL_NET)]
    if name:
        try:
            ports = sorted(p.name for p in (sys_net / name / "brif").iterdir() if not p.name.startswith(VIRTUAL_NET))
        except OSError:
            ports = []
        names = ports or names
    names = sorted(n for n in names if n in counters)
    if not names:
        return {}
    return {"wan_if": "+".join(names), "wan_rx": sum(counters[n].bytes_recv for n in names), "wan_tx": sum(counters[n].bytes_sent for n in names)}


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
        try:
            wan = wan_traffic(psutil.net_io_counters(pernic=True) or {})
        except Exception:  # noqa: BLE001 — bez tego panel po prostu nie liczy transferu
            wan = {}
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
            **wan,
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
