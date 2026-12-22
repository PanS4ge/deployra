"""Odtwarza docker-compose.yml z działających kontenerów, żeby zamienić je na aplikację Deployry.

Stacki postawione poza Deployrą (Portainer, `docker compose` na serwerze) nie mają u nas pliku compose, a zwykły kontener nie ma
go wcale. Wszystko, co trzeba, wie jednak Docker: czytamy `docker inspect`, odejmujemy to, co wnosi sam obraz, i składamy plik.

Dane są najważniejsze: istniejące wolumeny wpisujemy jako `external`, więc compose nigdy ich nie utworzy od nowa ani nie usunie.
"""

from __future__ import annotations

import re
from typing import Any

import yaml

from deployra_common.i18n import tr

from . import docker_svc

PROJECT = "com.docker.compose.project"
SERVICE = "com.docker.compose.service"
DEFAULT_SHM = 64 * 1024 * 1024
# w tych kluczach nie ma nic, czego nie umiałaby zwykła aplikacja z obrazu; reszta zostaje tylko w compose
SIMPLE_KEYS = {"image", "pull_policy", "container_name", "command", "environment", "volumes", "restart", "mem_limit", "cpus", "ports"}


class _Dumper(yaml.SafeDumper):
    pass


def _text(dumper: yaml.SafeDumper, value: str) -> yaml.Node:
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style="|" if "\n" in value else None)


_Dumper.add_representer(str, _text)


def _escape(value: Any) -> Any:
    """W compose `$` zaczyna zmienną, więc dosłowny znak zapisuje się podwójnie."""
    if isinstance(value, str):
        return value.replace("$", "$$")
    if isinstance(value, list):
        return [_escape(v) for v in value]
    if isinstance(value, dict):
        return {k: _escape(v) for k, v in value.items()}
    return value


def _size(count: int) -> str:
    return f"{count // 1048576}m" if count % 1048576 == 0 else f"{count}b"


def _duration(nanoseconds: int) -> str:
    milliseconds = nanoseconds // 1_000_000
    return f"{milliseconds // 1000}s" if milliseconds % 1000 == 0 else f"{milliseconds}ms"


def _key(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "-", name).strip("-._") or "app"


def service_name(name: str) -> str:
    return re.sub(r"[^a-z0-9_-]+", "-", name.lower()).strip("-_") or "app"


def _image(client: Any, info: dict[str, Any]) -> dict[str, Any]:
    for ref in (info.get("Image"), (info.get("Config") or {}).get("Image")):
        if ref:
            try:
                return client.api.inspect_image(ref) or {}
            except Exception:  # noqa: BLE001 — obrazu już nie ma lokalnie; wtedy przepisujemy wszystko z kontenera
                continue
    return {}


def _ports(host: dict[str, Any]) -> list[str]:
    out = []
    for key, bindings in sorted((host.get("PortBindings") or {}).items(), key=lambda kv: (int(kv[0].split("/")[0]), kv[0])):
        port, _, proto = key.partition("/")
        suffix = "" if proto in ("", "tcp") else f"/{proto}"
        for binding in bindings or []:
            address, published = binding.get("HostIp") or "", binding.get("HostPort") or ""
            if address in ("0.0.0.0", "::"):
                address = ""
            if ":" in address:
                address = f"[{address}]"
            entry = ":".join(part for part in (address, published, port) if part) + suffix
            if entry not in out:
                out.append(entry)
    return out


def _mounts(client: Any, info: dict[str, Any], project: str | None, volumes: dict[str, Any]) -> list[str]:
    out = []
    for mount in info.get("Mounts") or []:
        mode, target = "" if mount.get("RW", True) else ":ro", mount.get("Destination")
        if mount.get("Type") == "volume" and mount.get("Name"):
            name = mount["Name"]
            key = next((k for k, v in volumes.items() if v["name"] == name), None)
            if not key:
                try:
                    labels = client.api.inspect_volume(name).get("Labels") or {}
                except Exception:  # noqa: BLE001 — bez etykiet wystarczy nazwa
                    labels = {}
                key = labels.get("com.docker.compose.volume") if labels.get(PROJECT) == project else None
                key = key or (_key(name) if not re.fullmatch(r"[0-9a-f]{64}", name) else f"dane-{name[:8]}")
                while key in volumes:
                    key += "-2"
                volumes[key] = {"name": name, "external": True}
            out.append(f"{key}:{target}{mode}")
        elif mount.get("Type") == "bind" and mount.get("Source"):
            out.append(f"{mount['Source']}:{target}{mode}")
    return out


def _networks(client: Any, info: dict[str, Any], project: str | None, networks: dict[str, Any], service: str) -> Any:
    out: dict[str, Any] = {}
    for name, link in sorted(((info.get("NetworkSettings") or {}).get("Networks") or {}).items()):
        if name in ("bridge", "host", "none"):
            continue
        try:
            net = client.api.inspect_network(name) or {}
        except Exception:  # noqa: BLE001 — sieć właśnie zniknęła
            net = {}
        labels = net.get("Labels") or {}
        own = bool(project) and labels.get(PROJECT) == project
        key = (labels.get("com.docker.compose.network") if own else None) or _key(name)
        address = ((link or {}).get("IPAMConfig") or {}).get("IPv4Address")
        # sieć stacka z własną adresacją zostaje, jaka jest: utworzona od nowa mogłaby mieć inną podsieć
        if own and not address:
            declared: dict[str, Any] = {k: True for k, flag in (("internal", "Internal"), ("attachable", "Attachable")) if net.get(flag)}
            if net.get("Driver") not in (None, "bridge"):
                declared["driver"] = net["Driver"]
            if declared or key != "default":
                networks[key] = declared or None
        else:
            networks[key] = {"name": name, "external": True}
        generated = {service, info["Id"][:12], (info.get("Name") or "").lstrip("/")}
        aliases = [a for a in (link or {}).get("Aliases") or [] if a not in generated]
        out[key] = {k: v for k, v in (("aliases", aliases), ("ipv4_address", address)) if v} or None
    if set(out) <= {"default"} and not out.get("default"):
        return None
    return out if any(out.values()) else list(out)


def _health(config: dict[str, Any], image: dict[str, Any]) -> dict[str, Any] | None:
    check = config.get("Healthcheck") or {}
    if not check.get("Test") or check == (image.get("Healthcheck") or {}):
        return None
    out: dict[str, Any] = {"test": check["Test"]}
    for key, field in (("interval", "Interval"), ("timeout", "Timeout"), ("start_period", "StartPeriod")):
        if check.get(field):
            out[key] = _duration(int(check[field]))
    if check.get("Retries"):
        out["retries"] = check["Retries"]
    return out


def _host_options(host: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if host.get("Memory"):
        out["mem_limit"] = _size(int(host["Memory"]))
    if host.get("NanoCpus"):
        out["cpus"] = round(host["NanoCpus"] / 1e9, 3)
    if (host.get("PidsLimit") or 0) > 0:
        out["pids_limit"] = host["PidsLimit"]
    if host.get("ShmSize") and host["ShmSize"] != DEFAULT_SHM:
        out["shm_size"] = _size(int(host["ShmSize"]))
    for key, field in (("privileged", "Privileged"), ("read_only", "ReadonlyRootfs"), ("init", "Init")):
        if host.get(field):
            out[key] = True
    for key, field in (("cap_add", "CapAdd"), ("cap_drop", "CapDrop"), ("extra_hosts", "ExtraHosts"), ("dns", "Dns"), ("group_add", "GroupAdd"),
                       ("security_opt", "SecurityOpt")):  # fmt: skip
        if host.get(field):
            out[key] = list(host[field])
    if host.get("Sysctls"):
        out["sysctls"] = dict(host["Sysctls"])
    if host.get("Devices"):
        out["devices"] = [":".join(p for p in (d.get("PathOnHost"), d.get("PathInContainer"), d.get("CgroupPermissions")) if p) for d in host["Devices"]]
    if host.get("Ulimits"):
        out["ulimits"] = {u["Name"]: {"soft": u.get("Soft"), "hard": u.get("Hard")} for u in host["Ulimits"]}
    if host.get("Tmpfs"):
        out["tmpfs"] = [f"{path}:{options}" if options else path for path, options in host["Tmpfs"].items()]
    for key, field in (("pid", "PidMode"), ("ipc", "IpcMode")):
        if host.get(field) == "host":
            out[key] = "host"
    if host.get("Runtime") not in (None, "", "runc", "io.containerd.runc.v2"):
        out["runtime"] = host["Runtime"]
    log = host.get("LogConfig") or {}
    if log.get("Config"):  # bez opcji to domyślne ustawienie demona, nie wybór użytkownika
        out["logging"] = {"driver": log.get("Type") or "json-file", "options": dict(log["Config"])}
    gpus = [
        {k: v for k, v in (("driver", d.get("Driver")), ("device_ids", d.get("DeviceIDs")), ("capabilities", (d.get("Capabilities") or [["gpu"]])[0])) if v}
        | ({} if d.get("DeviceIDs") else {"count": "all" if d.get("Count") in (None, -1) else d["Count"]})
        for d in host.get("DeviceRequests") or []
    ]
    if gpus:
        out["deploy"] = {"resources": {"reservations": {"devices": gpus}}}
    return out


def _restart(host: dict[str, Any]) -> str | None:
    policy = host.get("RestartPolicy") or {}
    name = policy.get("Name")
    if name in (None, "", "no"):
        return None
    return f"{name}:{policy['MaximumRetryCount']}" if name == "on-failure" and policy.get("MaximumRetryCount") else name


def _network_mode(client: Any, host: dict[str, Any], services: dict[str, str]) -> str | None:
    mode = host.get("NetworkMode") or ""
    if mode in ("host", "none"):
        return mode
    if mode.startswith("container:"):
        target = mode.partition(":")[2]
        found = next((name for cid, name in services.items() if cid.startswith(target) or target.startswith(cid)), None)
        if found:
            return f"service:{found}"
        try:
            return f"container:{client.api.inspect_container(target)['Name'].lstrip('/')}"
        except Exception:  # noqa: BLE001 — zostaje oryginalny zapis
            return mode
    return None


def _depends(labels: dict[str, str], known: set[str]) -> dict[str, Any] | None:
    out = {}
    for item in (labels.get("com.docker.compose.depends_on") or "").split(","):
        name, _, rest = item.partition(":")
        condition = rest.split(":")[0] or "service_started"
        if name in known and condition in ("service_started", "service_healthy", "service_completed_successfully"):
            out[name] = {"condition": condition}
    return out or None


def _service(client: Any, info: dict[str, Any], project: str | None, name: str, services: dict[str, str], top: dict[str, dict], notes: list[str],
             ) -> dict[str, Any]:  # fmt: skip
    config, host = info.get("Config") or {}, info.get("HostConfig") or {}
    labels, image_info = config.get("Labels") or {}, _image(client, info)
    image = image_info.get("Config") or {}
    out: dict[str, Any] = {"image": config.get("Image")}
    if image_info and not image_info.get("RepoDigests"):  # zbudowany na miejscu: w żadnym rejestrze go nie ma
        out["pull_policy"] = "never"
        notes.append(tr("node.stackify.local_image", name=name, image=config.get("Image")))
    own_name = (info.get("Name") or "").lstrip("/")
    if not project or not re.fullmatch(rf"{re.escape(project)}[-_]{re.escape(name)}[-_]\d+", own_name):
        out["container_name"] = own_name
    if config.get("Entrypoint") and config["Entrypoint"] != image.get("Entrypoint"):
        out["entrypoint"] = config["Entrypoint"]
    if config.get("Cmd") and (config["Cmd"] != image.get("Cmd") or "entrypoint" in out):
        out["command"] = config["Cmd"]
    for key, field in (("user", "User"), ("working_dir", "WorkingDir"), ("stop_signal", "StopSignal")):
        if config.get(field) and config[field] != image.get(field):
            out[key] = config[field]
    if mode := _network_mode(client, host, services):
        out["network_mode"] = mode
    if config.get("Hostname") and not info["Id"].startswith(config["Hostname"]) and not mode:
        out["hostname"] = config["Hostname"]
    for key, field in (("tty", "Tty"), ("stdin_open", "OpenStdin")):
        if config.get(field):
            out[key] = True
    built_in = set(image.get("Env") or [])
    env = dict(item.partition("=")[::2] for item in config.get("Env") or [] if "=" in item and item not in built_in)
    if env:
        out["environment"] = env
    if not mode and (ports := _ports(host)):
        out["ports"] = ports
    if mounts := _mounts(client, info, project, top["volumes"]):
        out["volumes"] = mounts
    if not mode and (nets := _networks(client, info, project, top["networks"], name)):
        out["networks"] = nets
    if health := _health(config, image):
        out["healthcheck"] = health
    if depends := _depends(labels, set(services.values())):
        out["depends_on"] = depends
    if restart := _restart(host):
        out["restart"] = restart
    out.update(_host_options(host))
    built_labels = image.get("Labels") or {}
    kept = {k: v for k, v in labels.items() if not k.startswith(("com.docker.compose.", "deployra.", "desktop.docker.")) and built_labels.get(k) != v}
    if kept:
        out["labels"] = kept
    return _escape(out)


def _dump(services: dict[str, Any], top: dict[str, dict]) -> str:
    data: dict[str, Any] = {"services": services, **{k: v for k, v in top.items() if v}}
    return yaml.dump(data, Dumper=_Dumper, sort_keys=False, allow_unicode=True, width=1000)


def from_containers(client: Any, items: list[tuple[str, dict[str, Any]]], project: str | None) -> dict[str, Any]:
    """`items` to pary (usługa, inspect). Zwraca treść pliku, usługi i uwagi dla użytkownika."""
    known = {info["Id"]: name for name, info in items}
    counts: dict[str, int] = {}
    for name, _ in items:
        counts[name] = counts.get(name, 0) + 1
    top: dict[str, dict] = {"volumes": {}, "networks": {}}
    services: dict[str, Any] = {}
    notes: list[str] = []
    for name, info in items:
        if name in services:
            continue
        services[name] = _service(client, info, project, name, known, top, notes)
        if counts[name] > 1:
            services[name].pop("container_name", None)
            services[name]["scale"] = counts[name]
    return {"compose": _dump(services, top), "services": services, "notes": notes}


def stack_containers(client: Any, project: str) -> list[tuple[str, dict[str, Any]]]:
    found = []
    for c in client.api.containers(all=True, filters={"label": f"{PROJECT}={project}"}):
        labels = c.get("Labels") or {}
        if labels.get(PROJECT) == project and labels.get(SERVICE) and (labels.get("com.docker.compose.oneoff") or "").lower() != "true":
            found.append((labels[SERVICE], int(labels.get("com.docker.compose.container-number") or 1), c["Id"]))
    return [(service, client.api.inspect_container(cid)) for service, _, cid in sorted(found)]


def published(info: dict[str, Any]) -> list[dict[str, Any]]:
    """Porty TCP kontenera: {container, host, public}. `public=False` to port widoczny tylko z samego serwera (127.0.0.1)."""
    out: list[dict[str, Any]] = []
    for key, bindings in sorted(((info.get("HostConfig") or {}).get("PortBindings") or {}).items(), key=lambda kv: int(kv[0].split("/")[0])):
        port, _, proto = key.partition("/")
        if proto not in ("", "tcp"):
            continue
        for binding in bindings or []:
            entry = {"container": int(port), "host": int(binding["HostPort"]) if binding.get("HostPort") else None,
                     "public": (binding.get("HostIp") or "") in ("", "0.0.0.0", "::")}  # fmt: skip
            if entry not in out:
                out.append(entry)
    known = {p["container"] for p in out}
    exposed = sorted(int(k.split("/")[0]) for k in ((info.get("Config") or {}).get("ExposedPorts") or {}) if k.endswith("/tcp"))
    return out + [{"container": p, "host": None, "public": False} for p in exposed if p not in known]


def stack(client: Any, project: str) -> dict[str, Any]:
    """Stack → plik compose z działających kontenerów, porty usług i uwagi."""
    items = stack_containers(client, project)
    if not items:
        return {"compose": None, "ports": [], "notes": [], "system": False}
    built = from_containers(client, items, project)
    seen, ports = set(), []
    for service, info in items:
        for port in published(info):
            if (service, port["container"]) not in seen:
                seen.add((service, port["container"]))
                ports.append({"service": service, **port})
    ports.sort(key=lambda p: (p["host"] is None, not p["public"]))
    system = any(((info.get("Config") or {}).get("Labels") or {}).get(docker_svc.SYSTEM_LABEL) for _, info in items)
    return {"compose": built["compose"], "ports": ports, "notes": built["notes"], "system": system}


def single(client: Any, info: dict[str, Any]) -> dict[str, Any]:
    """Zwykły kontener → stack z jedną usługą. `extras` to rzeczy, których aplikacja z obrazu by nie zachowała."""
    name = service_name((info.get("Name") or "").lstrip("/"))
    built = from_containers(client, [(name, info)], None)
    data = built["services"][name]
    extras = sorted(set(data) - SIMPLE_KEYS)
    ports = data.get("ports") or []
    if len(ports) > 1 or any("/" in p or p.count(":") > 1 for p in ports):  # kilka portów, UDP albo port tylko dla 127.0.0.1
        extras.insert(0, "ports")
    return {"compose": built["compose"], "service": name, "extras": extras, "notes": built["notes"]}
