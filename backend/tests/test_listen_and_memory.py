"""Sprawdzanie portu nasłuchu po starcie kontenera i odczyt RAM-u w LXC / kontenerze."""

from __future__ import annotations

from types import SimpleNamespace

from deployra_backend.services import apps, vitals
from deployra_common.runtimes import RUNTIMES, env_for

TCP = """  sl  local_address rem_address   st tx_queue rx_queue
   0: 00000000:0050 00000000:0000 0A 00000000:00000000
   1: 0100007F:1F90 00000000:0000 0A 00000000:00000000
"""


class Job:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def log(self, line: str) -> None:
        self.lines.append(line)


class Api:
    def __init__(self, output: str | None) -> None:
        self.output = output

    def exec_create(self, cid, cmd):
        if self.output is None:
            raise RuntimeError("no cat in image")
        return {"Id": "e1"}

    def exec_start(self, eid):
        return self.output.encode()


def client(output):
    return SimpleNamespace(api=Api(output))


def test_listen_check_moves_to_real_port():
    ctx, job = SimpleNamespace(listen_wait=0), Job()
    assert apps.check_listen_port(ctx, job, client(TCP), "c", 40026) == 80  # Apache na 80, ruch szedł na 40026
    assert any("40026" in line and "80" in line for line in job.lines)


def test_listen_check_ok_loopback_and_unknown():
    ctx = SimpleNamespace(listen_wait=0)
    assert apps.check_listen_port(ctx, Job(), client(TCP), "c", 80) is None
    job = Job()
    assert apps.check_listen_port(ctx, job, client(TCP), "c", 8080) is None  # tylko 127.0.0.1 — ostrzeżenie, bez przepinania
    assert job.lines
    assert apps.check_listen_port(ctx, Job(), client(None), "c", 80) is None  # obraz bez `cat` — bez zgadywania
    assert apps.check_listen_port(ctx, Job(), client("garbage"), "c", 80) is None


def test_php_and_java_get_the_configured_port():
    assert "Listen $P" in RUNTIMES["php"].start and "${PORT:-80}" in RUNTIMES["php"].start
    assert env_for(RUNTIMES["java"], 9000)["SERVER_PORT"] == "9000"
    assert env_for(RUNTIMES["dotnet"], 5000)["ASPNETCORE_HTTP_PORTS"] == "5000"
    assert env_for(RUNTIMES["node-web"], 3000) ["PORT"] == "3000"


def test_meminfo_file_wins(tmp_path):
    f = tmp_path / "meminfo"
    f.write_text("MemTotal:        2048000 kB\nMemFree:          100000 kB\nMemAvailable:    1024000 kB\nSwapTotal: 0 kB\nSwapFree: 0 kB\n")
    mem = vitals.HostMemory(meminfo_paths=(str(f),)).read()
    assert mem["total"] == 2048000 * 1024 and mem["used"] == 1024000 * 1024 and mem["source"] == "meminfo"


def test_docker_view_replaces_physical_host(monkeypatch):
    big = SimpleNamespace(total=128 << 30, available=40 << 30, percent=70.0)
    monkeypatch.setattr(vitals.psutil, "virtual_memory", lambda: big)
    monkeypatch.setattr(vitals.psutil, "swap_memory", lambda: SimpleNamespace(percent=1.0))
    mem = vitals.HostMemory(meminfo_paths=(), docker_total=lambda: 2 << 30, containers_used=lambda: 512 << 20, in_docker=True).read()
    assert (mem["total"], mem["used"], mem["source"]) == (2 << 30, 512 << 20, "docker")
    same = vitals.HostMemory(meminfo_paths=(), docker_total=lambda: 128 << 30, in_docker=True).read()
    assert same["total"] == 128 << 30 and same["source"] == "psutil"  # zwykły VPS — bez zmian


def test_sampler_percent_from_host_memory():
    mem = vitals.HostMemory(meminfo_paths=())
    mem.read = lambda: {"total": 1000, "used": 250, "source": "docker", "swap": None}
    data = vitals.VitalsSampler(lite_mode=True, memory=mem).sample()
    assert data["ram"] == 25.0 and data["ram_total"] == 1000 and data["ram_source"] == "docker"


def test_live_memory_limit(api, ctx, monkeypatch):
    """Podział RAM-u: limit zmienia się bez restartu, tylko dla aplikacji i nigdy poniżej zużycia."""
    from test_transfer import run

    spec = {"slug": "web", "source": {"kind": "image", "image": "nginx"}, "container_port": 80, "memory_mb": 512}
    assert run(api, "POST", "/api/apps/deploy", spec)["job"]["status"] == "ok"
    box = next(c for c in ctx.docker.api.containers_.values() if c["name"] == "app-web")
    monkeypatch.setattr(ctx.vitals.memory, "read", lambda: {"total": 4096 * 1024 * 1024, "used": 0})
    monkeypatch.setattr(ctx.docker.api, "stats", lambda *a, **k: {"memory_stats": {"usage": 100 * 1024 * 1024}})

    def change(*items):
        return api.request("POST", "/api/containers/memory", json={"items": [{"name": n, "limit_mb": mb} for n, mb in items]}).json()

    out = change(("app-web", 200), ("nie-ma", 200))
    assert out["done"] == {"app-web": 200} and "nie-ma" in out["failed"] and box["host_config"]["mem_limit"] == 200 * 1024 * 1024
    assert "100" in change(("app-web", 105))["failed"]["app-web"]
    assert change(("app-web", None))["done"] == {"app-web": None}
    box["labels"] = {"deployra.system": "node"}
    assert "app-web" in change(("app-web", 300))["failed"]


def test_compose_does_not_see_node_secrets(tmp_path, monkeypatch):
    import sys

    from deployra_backend.services import compose

    monkeypatch.setenv("DEPLOYRA_NODE_SECRET", "tajne")
    lines = []
    compose.run_streaming(type("J", (), {"log": lambda self, line: lines.append(line)})(), [sys.executable, "-c", "import os; print(sorted(k for k in os.environ if k.startswith('DEPLOYRA')))"])
    assert lines[-1] == "[]"
