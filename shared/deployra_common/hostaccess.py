"""Dostęp kontenera do hosta: ścieżki systemowe, docker.sock, sieć hosta, tryb uprzywilejowany.

Taki kontener to w praktyce root na węźle (np. `/:/host` albo `docker.sock` pozwalają przejąć serwer), więc panel
pozwala na niego tylko kontom z osobnym, ryzykownym uprawnieniem. Funkcje zwracają listę problemów (pusta = OK).
"""

from __future__ import annotations

import posixpath
import re
from typing import Any

from .i18n import tr

# katalogi systemowe, gniazda silnika kontenerów i dane Deployry na węźle (sekrety, klucze)
CRITICAL = (
    "/etc", "/root", "/proc", "/sys", "/dev", "/boot", "/usr", "/bin", "/sbin", "/lib", "/lib32", "/lib64",
    "/var/lib/docker", "/var/lib/containerd", "/var/lib/deployra", "/var/lib/deployra-panel",
    "/var/run/docker.sock", "/run/docker.sock", "/run/containerd", "/var/run/containerd", "/run/podman", "/var/run/podman",
)
ALLOWED_READ_ONLY = {"/etc/localtime", "/etc/timezone"}  # strefa czasowa — częsty i nieszkodliwy wpis tylko do odczytu
HOST_NETWORKS = ("host",)


def _norm(path: str) -> str:
    return posixpath.normpath("/" + path.strip().lstrip("/")) if path.strip() else ""


def host_path_problem(source: str, read_only: bool = False) -> str | None:
    """Ścieżka hosta, która daje dostęp do systemu (sama w sobie albo przez to, co zawiera); None = bezpieczna."""
    if ".." in (source or "").split("/") and not source.strip().startswith("/"):
        return tr("srv.host.path", path=source.strip())  # względna, ale wychodzi z katalogu stacka
    if (source or "").strip().startswith(("~", "$")):  # katalog domowy na węźle albo zmienna bez znanej wartości
        return tr("srv.host.path", path=source.strip())
    if not source or not source.strip().startswith("/"):
        return None  # nazwany wolumen albo ścieżka względna stacka
    path = _norm(source)
    if read_only and path in ALLOWED_READ_ONLY:
        return None
    for critical in CRITICAL:
        if path == "/" or path == critical or path.startswith(critical + "/") or critical.startswith(path + "/"):
            return tr("srv.host.path", path=path)
    return None


def network_problem(network: str | None) -> str | None:
    value = (network or "").strip().lower()
    if value in HOST_NETWORKS:
        return tr("srv.host.network", network=value)
    if value.startswith(("container:", "service:")):
        return tr("srv.host.shared_network", network=value)
    return None


def spec_problems(volumes: list[Any], network: str | None = None) -> list[str]:
    """ContainerSpec / AppSpec: wolumeny (obiekty z `source`, `read_only`) i sieć."""
    out = [p for v in volumes or [] if (p := host_path_problem(getattr(v, "source", ""), bool(getattr(v, "read_only", False))))]
    if problem := network_problem(network):
        out.append(problem)
    return out


def _short_volume(entry: str) -> tuple[str, bool]:
    """`źródło:cel[:tryb]` → (źródło, tylko do odczytu)."""
    parts = entry.split(":")
    if len(parts) < 2:
        return "", False
    return parts[0], len(parts) > 2 and "ro" in parts[2].split(",")


VARIABLE = re.compile(
    r"\$(?:(?P<escaped>\$)|(?P<name>[A-Za-z_]\w*)|\{(?P<braced>[A-Za-z_]\w*)(?:(?P<op>:?[-?+])(?P<other>(?:[^{}]|\{[^{}]*\})*))?\})"
)


def _expand(text: str, env: dict[str, str], depth: int = 0) -> str:
    """Podstawia zmienne tak jak `docker compose`. Zmienna bez wartości zostaje jako `${NAZWA}` — kontrola jej nie zaufa."""

    def value(match: re.Match[str]) -> str:
        if match["escaped"]:
            return "$"
        name, op, other = match["name"] or match["braced"], match["op"] or "", match["other"] or ""
        known = env.get(name)
        present = known is not None and (known != "" or not op.startswith(":"))
        if op.endswith("+"):
            return _expand(other, env, depth + 1) if present and depth < 5 else ""
        if present:
            return str(known)
        if op.endswith("-"):
            return _expand(other, env, depth + 1) if depth < 5 else match[0]
        return "${" + name + "}"

    return VARIABLE.sub(value, text)


def expanded(data: Any, env: dict[str, str]) -> Any:
    """Wczytany plik compose z podstawionymi zmiennymi."""
    if isinstance(data, str):
        return _expand(data, env)
    if isinstance(data, list):
        return [expanded(item, env) for item in data]
    if isinstance(data, dict):
        return {key: expanded(value, env) for key, value in data.items()}
    return data


def _on(value: Any) -> bool:
    """`privileged: ${P}` po podstawieniu jest tekstem; nieznana wartość liczy się jak włączona."""
    return value.strip().lower() not in ("", "false", "no", "off", "0", "n", "f") if isinstance(value, str) else bool(value)


def _items(value: Any) -> list[Any]:
    return value if isinstance(value, list) else [] if value in (None, "", {}) else [value]


def _file_problem(source: Any) -> str | None:
    """Plik czytany przez compose na węźle: `env_file`, `secrets`, `configs`, `build` — poza katalogiem stacka to cudze dane."""
    path = str(source or "").strip()
    if not path or re.match(r"^(https?|git|ssh)://|^git@", path):
        return None
    if path.startswith(("/", "~", "$")) or ".." in path.split("/"):
        return tr("srv.host.path", path=path)
    return None


def compose_problems(text: str, env: dict[str, str] | None = None) -> list[str]:
    """Plik compose: tryb uprzywilejowany, sieć/PID/IPC hosta, dodatkowe uprawnienia jądra, urządzenia, wyłączone
    zabezpieczenia i montowania ścieżek systemowych (krótka i długa składnia oraz wolumeny `driver_opts: device`).
    `env` to zmienne stacka: `${KATALOG}:/dane` sprawdzamy z wartością, którą podstawi compose."""
    import yaml

    try:
        data = yaml.safe_load(text or "") or {}
    except yaml.YAMLError:
        return []  # składnię sprawdza osobno walidacja compose
    if not isinstance(data, dict):
        return []
    data = expanded(data, env or {})
    out: list[str] = []
    if data.get("include"):  # dołączonego pliku (wgranego albo z sieci) ta kontrola nie widzi
        out.append(tr("srv.host.include"))
    services = data.get("services") if isinstance(data.get("services"), dict) else {}
    for name, svc in services.items():
        if isinstance(svc, dict):
            out += _service_problems(str(name), svc)
    for section in ("volumes", "networks", "secrets", "configs"):
        entries = data.get(section) if isinstance(data.get(section), dict) else {}
        for name, entry in entries.items():
            if not isinstance(entry, dict):
                continue
            options = entry.get("driver_opts") if isinstance(entry.get("driver_opts"), dict) else {}
            problem = {
                "volumes": lambda: host_path_problem(str(options.get("device") or "")),
                "networks": lambda: network_problem(str(entry.get("name") or name)) if entry.get("external") else None,
            }.get(section, lambda: _file_problem(entry.get("file")))()
            if problem:
                out.append(f"{name}: {problem}")
    return list(dict.fromkeys(out))


def _service_problems(name: str, svc: dict[str, Any]) -> list[str]:
    out: list[str] = []
    if isinstance(svc.get("extends"), dict) and svc["extends"].get("file"):
        out.append(f"{name}: {tr('srv.host.include')}")
    hooks = [hook for key in ("post_start", "pre_stop") for hook in _items(svc.get(key)) if isinstance(hook, dict)]
    if _on(svc.get("privileged")) or any(_on(hook.get("privileged")) for hook in hooks):
        out.append(tr("srv.host.privileged", service=name))
    for key in ("network_mode", "pid", "ipc", "userns_mode", "uts", "cgroup"):
        value = str(svc.get(key) or "").strip().lower()
        if value == "host" or value.startswith("$") or (key == "network_mode" and value.startswith(("container:", "service:"))):
            out.append(tr("srv.host.mode", service=name, key=key, value=value))
        elif key in ("pid", "ipc") and value.startswith("container:"):  # procesy albo pamięć cudzego kontenera
            out.append(tr("srv.host.mode", service=name, key=key, value=value))
    for key in ("cgroup_parent", "use_api_socket", "provider"):  # cudza grupa zasobów, gniazdo Dockera, program na węźle
        if _on(svc.get(key)):
            out.append(tr("srv.host.mode", service=name, key=key, value="…" if isinstance(svc[key], dict) else svc[key]))
    if caps := _items(svc.get("cap_add")):
        out.append(tr("srv.host.caps", service=name, caps=", ".join(map(str, caps))))
    if svc.get("devices") or svc.get("device_cgroup_rules"):
        out.append(tr("srv.host.devices", service=name))
    if any("unconfined" in str(opt) or "no-new-privileges:false" in str(opt) or "$" in str(opt) for opt in _items(svc.get("security_opt"))):
        out.append(tr("srv.host.security_opt", service=name))
    if any(str(source).startswith("container:") for source in _items(svc.get("volumes_from"))):
        out.append(tr("srv.host.mode", service=name, key="volumes_from", value="container:…"))
    sources: list[str | None] = []
    for vol in _items(svc.get("volumes")):
        if isinstance(vol, str):
            sources.append(host_path_problem(*_short_volume(vol)))
        elif isinstance(vol, dict):
            sources.append(host_path_problem(str(vol.get("source") or vol.get("src") or ""), bool(vol.get("read_only"))))
    sources += [_file_problem(entry.get("path") if isinstance(entry, dict) else entry) for entry in _items(svc.get("env_file"))]
    build = svc.get("build")
    if isinstance(build, dict):
        extra = build.get("additional_contexts")
        extra = list(extra.values()) if isinstance(extra, dict) else [str(e).partition("=")[2] for e in _items(extra)]
        sources += [_file_problem(path) for path in (build.get("context"), build.get("dockerfile"), *extra)]
        if _on(build.get("privileged")) or _items(build.get("entitlements")) or str(build.get("network") or "").strip().lower() == "host":
            out.append(tr("srv.host.mode", service=name, key="build", value="host"))
    else:
        sources.append(_file_problem(build))
    return out + [f"{name}: {problem}" for problem in sources if problem]
