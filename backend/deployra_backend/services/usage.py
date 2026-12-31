"""Zużycie CPU i RAM kontenerów aplikacji — panel pyta co minutę (historia, alerty, ochrona przed przepełnieniem).

Statystyki pobieramy w trybie `one_shot` (bez dwusekundowego czekania Dockera na drugą próbkę),
a procent CPU liczymy z różnicy względem poprzedniego zapytania.
"""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as WaitTimeout
import threading
import time
from typing import Any

from deployra_common.i18n import tr

from .. import __version__
from . import docker_svc, limits, netns, stack_files

ONEOFF = ("install", "transfer", "probe")
DOCKER_WAIT = 11.0  # s — panel czeka na całą odpowiedź 15 s; Docker, który milczy dłużej, jest zacięty


def _memory(stats: dict) -> int:
    """Pamięć jak w `docker stats`: użycie bez pamięci podręcznej plików."""
    mem = stats.get("memory_stats") or {}
    usage = int(mem.get("usage") or 0)
    extra = mem.get("stats") or {}
    cache = extra.get("inactive_file", extra.get("total_inactive_file", 0)) or 0
    return max(usage - int(cache), 0)


def _memory_of(client: Any, cid: str, stats: dict) -> int | None:
    """Pamięć kontenera; na serwerze bez kontroli pamięci (statystyki są puste) suma RSS jego procesów z `docker top`."""
    if (stats.get("memory_stats") or {}).get("usage"):
        return _memory(stats)
    try:
        table = client.api.top(cid, "-eo pid,rss")
        column = [title.upper() for title in table["Titles"]].index("RSS")
        return sum(int(row[column]) for row in table["Processes"] or []) * 1024
    except Exception:  # noqa: BLE001 — obraz albo host bez `ps`: nie wiemy, więc nie udajemy zera
        return None


def containers_memory(client: Any) -> int:
    """Pamięć wszystkich działających kontenerów — przybliżenie zajętego RAM-u hosta, gdy węzeł nie widzi meminfo LXC."""
    running = client.api.containers()

    def one(summary: dict) -> int:
        try:
            return _memory_of(client, summary["Id"], client.api.stats(summary["Id"], stream=False, one_shot=True)) or 0
        except TypeError:
            return _memory_of(client, summary["Id"], client.api.stats(summary["Id"], stream=False)) or 0
        except Exception:  # noqa: BLE001
            return 0

    with ThreadPoolExecutor(max_workers=4) as pool:
        return sum(pool.map(one, running))


class UsageSampler:
    def __init__(self) -> None:
        self._prev: dict[str, tuple[int, int]] = {}
        self._lock = threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="deployra-usage")
        self._reader = ThreadPoolExecutor(max_workers=1, thread_name_prefix="deployra-docker")
        self._reading: Future | None = None  # trwający odczyt z Dockera; zacięty nie może się mnożyć z każdym pytaniem
        self._reading_at = 0.0
        self._stuck_since: float | None = None
        self._in_stack: set[str] = set()  # kontenery Deployry porównane już z plikiem stacka
        self.docker_wait = DOCKER_WAIT

    def _stats(self, client: Any, cid: str) -> dict:
        try:
            return client.api.stats(cid, stream=False, one_shot=True)
        except TypeError:  # starsze docker-py bez one_shot
            return client.api.stats(cid, stream=False)

    def _cpu(self, cid: str, stats: dict) -> float | None:
        cpu, pre = stats.get("cpu_stats") or {}, stats.get("precpu_stats") or {}
        total = int((cpu.get("cpu_usage") or {}).get("total_usage") or 0)
        system = int(cpu.get("system_cpu_usage") or 0)
        cores = int(cpu.get("online_cpus") or len((cpu.get("cpu_usage") or {}).get("percpu_usage") or []) or 1)
        with self._lock:
            previous = self._prev.get(cid)
            self._prev[cid] = (total, system)
        if pre.get("system_cpu_usage"):
            previous = (int((pre.get("cpu_usage") or {}).get("total_usage") or 0), int(pre["system_cpu_usage"]))
        if not previous or system <= previous[1]:
            return None
        return round(max(total - previous[0], 0) / (system - previous[1]) * cores * 100, 1)

    def collect(self, ctx: Any) -> dict[str, Any]:
        """Zasoby hosta i kontenerów. Zacięty Docker nie wstrzymuje odpowiedzi: węzeł zgłasza go w polu `docker`."""
        with self._lock:
            if self._reading is None or self._reading.done():
                self._reading, self._reading_at = self._reader.submit(self._read, ctx), time.monotonic()
            reading = self._reading
            wait = max(self.docker_wait - (time.monotonic() - self._reading_at), 0.1)
        docker: dict[str, Any] = {"ok": True}
        data: dict[str, Any] = {"apps": {}, "containers": [], "cut_off": []}
        try:
            data = reading.result(timeout=wait)
            self._stuck_since = None
        except WaitTimeout:
            self._stuck_since = self._stuck_since or time.time()
            docker = {"ok": False, "error": "timeout", "since": self._stuck_since}
        except Exception as exc:  # noqa: BLE001 — demon nie działa albo odrzuca zapytania
            self._stuck_since = self._stuck_since or time.time()
            docker = {"ok": False, "error": str(exc)[:300], "since": self._stuck_since}
        return {"ts": time.time(), "version": __version__, "host": ctx.vitals.latest(), **data, "docker": docker}

    def _read(self, ctx: Any) -> dict[str, Any]:
        client = ctx.docker
        known = ctx.state.get("apps", {})
        compose_apps = {slug for slug, info in known.items() if info.get("kind") == "compose"}
        raw_containers = client.api.containers(all=True)

        def _sample_one(summary: dict) -> dict[str, Any] | None:
            labels = summary.get("Labels") or {}
            if labels.get(docker_svc.SYSTEM_LABEL) in ONEOFF:
                return None
            slug = labels.get(docker_svc.APP_LABEL)
            project = labels.get("com.docker.compose.project")
            if not slug and project in compose_apps:
                slug = project
            entry: dict[str, Any] = {
                "id": summary["Id"][:12],
                "name": (summary.get("Names") or ["/?"])[0].lstrip("/"),
                "app": slug,
                "state": summary.get("State"),
                "cpu": None,
                "mem": None,
            }
            if summary.get("State") == "running":
                try:
                    stats = self._stats(client, summary["Id"])
                    entry.update(cpu=self._cpu(summary["Id"], stats), mem=_memory_of(client, summary["Id"], stats))
                except Exception:  # noqa: BLE001 — kontener mógł właśnie zniknąć
                    pass
            if slug:
                try:
                    info = client.api.inspect_container(summary["Id"])
                except Exception:  # noqa: BLE001
                    info = {}
                state = info.get("State") or {}
                enforced = (info.get("HostConfig") or {}).get("Memory") or None
                wanted = str(labels.get(limits.LABEL) or "")  # limit z ustawień, którego serwer nie umie wymusić
                entry.update(
                    limit=enforced or (int(wanted) * 1024 * 1024 if wanted.isdigit() else None),
                    soft=bool(wanted.isdigit() and not enforced),
                    restarts=int(info.get("RestartCount") or 0),
                    oom_at=state.get("FinishedAt") if state.get("OOMKilled") else None,
                    started_at=state.get("StartedAt"),
                )
            return entry

        if len(raw_containers) > 1:
            results = list(self._pool.map(_sample_one, raw_containers))
        else:
            results = [_sample_one(c) for c in raw_containers]

        containers = [c for c in results if c is not None]

        with self._lock:  # zapominamy kontenery, których już nie ma
            alive = {c["Id"] for c in raw_containers}
            self._prev = {k: v for k, v in self._prev.items() if k in alive}
        ctx.vitals.memory.note_used(sum(c["mem"] or 0 for c in containers))
        self._in_stack &= alive
        stack_files.follow(ctx, raw_containers, self._in_stack)
        return {"apps": aggregate(containers), "containers": containers, "cut_off": netns.cut_off(ctx, raw_containers)}


def set_memory(ctx: Any, name: str, limit_mb: int | None) -> int | None:
    """Zmienia limit RAM działającego kontenera aplikacji bez restartu. Zwraca faktyczny limit w MB (None = bez limitu).

    Nie schodzi poniżej bieżącego zużycia — jądro zabiłoby wtedy proces. „Bez limitu” to limit równy całej pamięci hosta:
    nie każda wersja Dockera pozwala zdjąć limit z działającego kontenera."""
    client = ctx.docker
    info = client.api.inspect_container(name)
    labels = (info.get("Config") or {}).get("Labels") or {}
    compose_apps = {slug for slug, app in ctx.state.get("apps", {}).items() if app.get("kind") == "compose"}
    if labels.get(docker_svc.SYSTEM_LABEL) or not (labels.get(docker_svc.APP_LABEL) or labels.get("com.docker.compose.project") in compose_apps):
        raise ValueError(tr("node.memory.not_app", name=name))
    total = int(ctx.vitals.memory.read()["total"])
    limit = total if limit_mb is None else min(limit_mb * 1024 * 1024, total)
    if (info.get("State") or {}).get("Running"):
        try:
            used = _memory(client.api.stats(info["Id"], stream=False, one_shot=True))
        except TypeError:
            used = _memory(client.api.stats(info["Id"], stream=False))
        if limit < used * 1.1:
            raise ValueError(tr("node.memory.in_use", name=name, used=used // 1048576))
    if "memory" in limits.missing(client):
        raise ValueError(tr("node.memory.unsupported"))
    try:
        client.api.update_container(info["Id"], mem_limit=limit, memswap_limit=limit * 2)
    except Exception as exc:
        if limits.learn(client, str(exc)) & {"memory", "swap"}:
            raise ValueError(tr("node.memory.unsupported")) from exc
        raise
    real = int((client.api.inspect_container(info["Id"]).get("HostConfig") or {}).get("Memory") or 0)
    if real != limit:  # np. LXC bez kontroli pamięci: Docker przyjmuje zmianę i ją pomija
        raise ValueError(tr("node.memory.unsupported"))
    return None if limit >= total else limit // 1048576


def aggregate(containers: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Suma po aplikacji (stack compose to kilka kontenerów)."""
    apps: dict[str, dict[str, Any]] = {}
    for c in containers:
        if not c.get("app"):
            continue
        a = apps.setdefault(c["app"], {"cpu": 0.0, "mem": 0, "limit": 0, "restarts": 0, "oom_at": None, "running": 0, "containers": 0,
                                       "unlimited": False, "soft": False})
        a["containers"] += 1
        a["running"] += int(c.get("state") == "running")
        a["cpu"] = round(a["cpu"] + (c.get("cpu") or 0), 1)
        a["mem"] += c.get("mem") or 0
        a["limit"] += c.get("limit") or 0
        a["unlimited"] |= not c.get("limit")
        a["soft"] |= bool(c.get("soft"))
        a["restarts"] += c.get("restarts") or 0
        if c.get("oom_at") and (not a["oom_at"] or c["oom_at"] > a["oom_at"]):
            a["oom_at"] = c["oom_at"]
    for a in apps.values():
        a["limit"] = None if a.pop("unlimited") else a["limit"]  # limit stacka tylko wtedy, gdy ma go każdy kontener
    return apps
