"""Limity RAM, CPU i liczby procesów na serwerach, które ich nie mają.

U części dostawców (kontenery LXC, OpenVZ, Docker bez roota, Raspberry Pi) jądro nie daje Dockerowi kontroli nad pamięcią
albo procesorem. Docker czasem pomija wtedy limit z ostrzeżeniem, a czasem kontener w ogóle nie wstaje
(`openat2 /sys/fs/cgroup/…/memory.max: no such file or directory`). Nie prowadzimy listy dostawców — sprawdzamy, co działa:

- `docker info` mówi, których limitów silnik nie zna,
- błąd startu uczy nas reszty: kontener powstaje od nowa bez tego jednego limitu,
- wiedza wygasa po dobie, więc gdy dostawca włączy obsługę, limity wracają same.

Limit z ustawień aplikacji zostaje w panelu i w etykiecie kontenera (`LABEL`), więc zużycie i alerty dalej go znają.
Są też problemy, których stąd nie obejdziemy; `explain` zamienia ich komunikaty na zdanie, co trzeba zrobić na serwerze.
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from deployra_common.errors import CodedError
from deployra_common.i18n import tr

LABEL = "deployra.limit.memory"  # MB, których węzeł nie potrafi wymusić
TTL = 24 * 3600.0
INFO_TTL = 300.0
CONTROLLERS = Path("/sys/fs/cgroup/cgroup.controllers")  # w kontenerze węzła: co dostają kontenery Dockera


@dataclass(frozen=True)
class Kind:
    flags: tuple[str, ...]  # pola `docker info`; False = silnik tego nie umie
    error: re.Pattern[str]  # plik cgroup albo komunikat, który pada, gdy go brakuje
    service: tuple[str, ...]  # klucze usługi compose
    deploy: tuple[str, ...] = ()  # klucze `deploy.resources.limits|reservations`


def _re(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.IGNORECASE)


KINDS: dict[str, Kind] = {
    "memory": Kind(("MemoryLimit",), _re(r"memory\.(max|high|low|min|limit_in_bytes|soft_limit_in_bytes|kmem|swappiness|oom)|memory limit capabilities"),
                   ("mem_limit", "memswap_limit", "mem_reservation", "mem_swappiness", "oom_kill_disable"), ("memory",)),
    "swap": Kind(("SwapLimit",), _re(r"memory\.(swap\.|memsw\.)|swap limit capabilities"), ("memswap_limit", "mem_swappiness")),
    "cpu": Kind(("CpuCfsQuota", "CpuCfsPeriod"), _re(r"cpu\.(max|weight|shares|cfs_|rt_|idle|uclamp)|NanoCPUs can not be set|CPU CFS"),
                ("cpus", "cpu_count", "cpu_percent", "cpu_shares", "cpu_quota", "cpu_period", "cpu_rt_runtime", "cpu_rt_period"), ("cpus",)),
    "pids": Kind(("PidsLimit",), _re(r"pids\.max|pids limit capabilities"), ("pids_limit",), ("pids",)),
    "cpuset": Kind(("CPUSet",), _re(r"cpuset\.(cpus|mems)|cpuset capabilities"), ("cpuset",)),
    "io": Kind((), _re(r"\b(io|blkio)\.(max|weight|bfq|throttle|latency|cost)"), ("blkio_config",)),
}  # fmt: skip
_REFUSED = _re(r"no such file|permission denied|read-only file|not permitted|not support|can ?not be set|not available|no such device|not mounted")
_learned: dict[str, dict[str, float]] = {}
_lock = threading.Lock()

# problemy, których węzeł nie obejdzie sam: (wzorzec, tekst w `node.host.…`)
_HOST_PROBLEMS = (
    (_re(r"ip_unprivileged_port_start.*(permission denied|not permitted)|apparmor.*(denied|permission)"), "apparmor"),
    (_re(r"iptables.*(table does not exist|can't initialize|no chain/target/match)|nat.*table does not exist"), "iptables"),
    (_re(r"no matching manifest for|exec format error|does not match the detected host platform"), "arch"),
    (_re(r"cannot enter cgroupv2|domain controllers -- it is in|threaded mode"), "cgroup"),
    (_re(r"session key(ring)?.*(quota|not permitted)"), "keyring"),
    (_re(r"error mounting \"?(proc|sysfs|cgroup).*(not permitted|permission denied)|pivot_root.*(not permitted|invalid)"), "nesting"),
    (_re(r"pair interfaces.*(not supported|not permitted)|veth.*not supported"), "veth"),
    (_re(r"(overlay|fuse-overlayfs).*(invalid argument|not permitted|not supported)"), "storage"),
)


def _text(exc: BaseException) -> str:
    return f"{getattr(exc, 'explanation', None) or ''} {exc}"


def info(client: Any, fresh: bool = False) -> dict[str, Any]:
    """`docker info` z krótką pamięcią; pusty słownik, gdy silnik nie odpowiada (wtedy niczego nie zakładamy)."""
    at, data = getattr(client, "_deployra_info", (0.0, None))
    if fresh or data is None or time.monotonic() - at > INFO_TTL:
        try:
            data = client.info() or {}
        except Exception:  # noqa: BLE001 — brak odpowiedzi nie może zatrzymać wdrożenia
            data = {}
        try:
            client._deployra_info = (time.monotonic(), data)
        except AttributeError:
            pass
    return data


def _daemon(client: Any) -> str:
    return str(info(client).get("ID") or id(client))


def missing(client: Any) -> frozenset[str]:
    """Limity, których ten silnik Dockera nie potrafi wymusić."""
    data = info(client)
    if data.get("CgroupDriver") == "none":  # Docker bez roota bez systemd
        return frozenset(KINDS)
    out = {key for key, kind in KINDS.items() if any(data.get(flag) is False for flag in kind.flags)}
    with _lock:
        known = _learned.get(_daemon(client), {})
        out |= {key for key, at in known.items() if time.monotonic() - at < TTL}
    return frozenset(out | {"swap"}) if "memory" in out else frozenset(out)


def learn(client: Any, error: str) -> set[str]:
    """Limity, o które potknął się start kontenera; zapamiętuje je na dobę. Pusty zbiór = to inny błąd."""
    lines = [line for line in error.splitlines() if _REFUSED.search(line)]
    found = {key for key, kind in KINDS.items() if any(kind.error.search(line) for line in lines)}
    if found:
        daemon = _daemon(client)
        with _lock:
            _learned.setdefault(daemon, {}).update(dict.fromkeys(found, time.monotonic()))
    return found


def forget() -> None:
    with _lock:
        _learned.clear()


def explain(error: str, client: Any = None) -> str | None:
    """Zdanie, co zrobić, gdy kontenera nie da się uruchomić przez ustawienia serwera albo dostawcy."""
    for pattern, key in _HOST_PROBLEMS:
        if pattern.search(error):
            return tr(f"node.host.{key}", arch=(info(client).get("Architecture") if client else None) or "?")
    return None


def host_error(exc: BaseException, client: Any) -> BaseException:
    """Błąd do pokazania: z podpowiedzią, gdy winny jest serwer; inaczej ten sam."""
    hint = explain(_text(exc), client)
    if not hint or isinstance(exc, CodedError):
        return exc
    detail = str(getattr(exc, "explanation", None) or exc).strip()
    return CodedError(f"{hint}\n{detail[:600]}", code="DPL-HOST")


def names(kinds: Any) -> str:
    return ", ".join(tr(f"node.limits.{key}") for key in KINDS if key in kinds)


def launch(client: Any, make: Callable[[dict[str, Any]], str], *, memory_mb: int | None = None, cpus: float | None = None,
           pids: int | None = None, start: bool = True, log: Callable[[str], None] | None = None) -> str:  # fmt: skip
    """Tworzy i uruchamia kontener z limitami, które działają na tym serwerze. `make(limity)` tworzy kontener i zwraca jego id;
    `limity` to argumenty `create_host_config`. Gdy start padnie na limicie, powtarzamy bez niego."""
    log = log or (lambda _: None)
    cores = info(client).get("NCPU")
    if cpus and cores and cpus > cores:  # np. aplikacja przeniesiona z większej maszyny; Docker odrzuciłby taki limit
        log(tr("node.limits.fewer_cores", wanted=f"{cpus:g}", cores=cores))
        cpus = float(cores)
    while True:
        absent = missing(client)
        limits: dict[str, Any] = {}
        if memory_mb and "memory" not in absent:
            limits["mem_limit"] = f"{memory_mb}m"
            if "swap" in absent:
                limits["memswap_limit"] = -1
        if cpus and "cpu" not in absent:
            limits["nano_cpus"] = int(cpus * 1e9)
        if pids and "pids" not in absent:
            limits["pids_limit"] = pids
        cid = None
        try:
            cid = make(limits)
            if start:
                client.api.start(cid)
        except Exception as exc:
            fresh = learn(client, _text(exc)) - absent
            if not fresh:
                clear = host_error(exc, client)
                if clear is exc:
                    raise
                raise clear from exc
            log(tr("node.limits.retry", what=names(fresh)))
            if cid:
                client.api.remove_container(cid, force=True)
            continue
        lost = [key for key, value in (("memory", memory_mb), ("cpu", cpus)) if value and key in absent]
        if lost:
            log(tr("node.limits.skipped", what=names(lost)))
        return cid


# --- compose ------------------------------------------------------------------------------------------------------


def _pairs(node: Any) -> dict[str, Any]:
    return {key.value: value for key, value in node.value if isinstance(key, yaml.ScalarNode)} if isinstance(node, yaml.MappingNode) else {}


def _drop(node: Any, keys: Any) -> set[str]:
    if not isinstance(node, yaml.MappingNode):
        return set()
    gone = {key.value for key, _ in node.value if isinstance(key, yaml.ScalarNode) and key.value in keys}
    if gone:
        node.value = [(key, value) for key, value in node.value if not (isinstance(key, yaml.ScalarNode) and key.value in gone)]
    return gone


def _bases(node: Any) -> list[Any]:
    """Usługa i wszystko, co dokłada jej `<<: *wspólne`."""
    out, queue = [], [node]
    while queue:
        item = queue.pop()
        if isinstance(item, yaml.SequenceNode):
            queue += item.value
        elif isinstance(item, yaml.MappingNode) and not any(item is seen for seen in out):
            out.append(item)
            queue += [value for key, value in item.value if isinstance(key, yaml.ScalarNode) and key.value == "<<"]
    return out


def fit_compose(text: str, absent: Any, cores: int | None = None) -> tuple[str, set[str]]:
    """Plik compose bez limitów, których serwer nie zna: (tekst, pominięte rodzaje). Działamy na drzewie YAML, a nie na
    wczytanych wartościach, żeby `22:22` czy `yes` nie zamieniły się po drodze w liczbę albo `true`."""
    try:
        root = yaml.compose(text, Loader=yaml.SafeLoader)
    except yaml.YAMLError:
        return text, set()
    lost: set[str] = set()
    changed = False
    for service in _pairs(_pairs(root).get("services")).values():
        limited = False
        for node in _bases(service):
            values = _pairs(node)
            resources = _pairs(_pairs(values.get("deploy")).get("resources"))
            sections = [resources.get("limits"), resources.get("reservations")]
            limited = limited or "mem_limit" in values or any("memory" in _pairs(s) for s in sections)
            for key in absent:
                kind = KINDS[key]
                gone = _drop(node, kind.service) | {k for section in sections for k in _drop(section, kind.deploy)}
                if gone:
                    lost.add(key)
            for holder in (node, *sections):
                value = _pairs(holder).get("cpus")
                if cores and isinstance(value, yaml.ScalarNode) and re.fullmatch(r"\d+(\.\d+)?", value.value) and float(value.value) > cores:
                    value.value, changed = str(cores), True
        if limited and "swap" in absent and "memory" not in absent and isinstance(service, yaml.MappingNode):
            service.value.append((yaml.ScalarNode("tag:yaml.org,2002:str", "memswap_limit"), yaml.ScalarNode("tag:yaml.org,2002:int", "-1")))
            changed = True
    if not lost and not changed:
        return text, set()
    return yaml.serialize(root, Dumper=yaml.SafeDumper, allow_unicode=True), lost


# --- opis węzła dla panelu ------------------------------------------------------------------------------------------


def _suspected() -> list[str]:
    """Czego brakuje w grupie zasobów samego węzła (na cgroup v2). To tylko podejrzenie — potwierdza je `probe`."""
    try:
        present = CONTROLLERS.read_text(encoding="utf-8").split()
    except OSError:
        return []
    return [key for key in ("memory", "cpu", "pids") if key not in present] if present else []


def probe(client: Any) -> None:
    """Próbny kontener z limitami, które wyglądają na niedostępne, z obrazu, który już jest na serwerze."""
    from .docker_svc import SYSTEM_LABEL

    doubts = [key for key in _suspected() if key not in missing(client)]
    image = next((c.get("ImageID") for c in client.api.containers(all=True) if c.get("ImageID")), None) if doubts else None
    if not image:
        return

    def make(limits: dict[str, Any]) -> str:
        host = client.api.create_host_config(network_mode="none", **limits)
        return client.api.create_container(image, command=[], entrypoint=["true"], labels={SYSTEM_LABEL: "probe"}, host_config=host)["Id"]

    created: list[str] = []
    try:
        launch(client, lambda limits: created.append(make(limits)) or created[-1], memory_mb=64 if "memory" in doubts else None,
               cpus=0.1 if "cpu" in doubts else None, pids=64 if "pids" in doubts else None)  # fmt: skip
    except Exception:  # noqa: BLE001 — np. obraz bez `true`; nauczymy się przy pierwszym wdrożeniu
        pass
    for cid in created:
        try:
            client.api.remove_container(cid, force=True)
        except Exception:  # noqa: BLE001 — usunięty już przy powtórce
            pass


def summary(client: Any) -> dict[str, Any]:
    """Czego brakuje na tym serwerze i na co uważać — panel pokazuje to przy węźle i przy wyborze miejsca dla aplikacji."""
    data = info(client, fresh=True)
    if not data:
        return {"missing": [], "notes": []}
    try:
        probe(client)
    except Exception:  # noqa: BLE001 — opis węzła ma się pokazać mimo wszystko
        pass
    notes = []
    if any("rootless" in str(option) for option in data.get("SecurityOptions") or []):
        notes.append("rootless")
    if data.get("Driver") == "vfs":  # każda warstwa obrazu to pełna kopia plików
        notes.append("vfs")
    if str(data.get("Architecture") or "").startswith(("aarch64", "arm")):
        notes.append("arm")
    if "stab" in str(data.get("KernelVersion") or "") or ".vz" in str(data.get("KernelVersion") or ""):
        notes.append("openvz")
    return {"missing": [key for key in KINDS if key in missing(client) and key not in ("cpuset", "io")], "notes": notes,
            "arch": data.get("Architecture"), "cores": data.get("NCPU")}  # fmt: skip
