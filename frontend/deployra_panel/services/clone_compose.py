"""Plik compose oryginału → plik klona.

Dwa stacki z tego samego pliku biłyby się o nazwy kontenerów, porty, stałe adresy i wolumeny, a we wspólnej sieci klon
mógłby trafić do bazy oryginału. Dlatego klon dostaje własne: nazwy, wolumeny, sieci i wolne porty. Plik, w którym nie
trzeba nic zmieniać, zostaje co do znaku (razem z komentarzami).
"""

from __future__ import annotations

import posixpath
import random
import re
from dataclasses import dataclass, field
from typing import Any

import yaml

from deployra_common.hostaccess import _expand

from ..i18n import t

SPARE_PORTS = (30000, 39999)
# gniazda i pliki systemu: nie ma w nich danych aplikacji, więc klon może ich używać razem z oryginałem
SHARED = ("/etc/localtime", "/etc/timezone", "/var/run/docker.sock", "/run/docker.sock", "/proc", "/sys", "/dev", "/lib/modules")
ENV_FILES = (".env", "./.env")  # ten plik zapisuje sama Deployra ze zmiennych aplikacji
_RANGE = re.compile(r"^(\d{1,5})(?:-(\d{1,5}))?$")


class _Loader(yaml.SafeLoader):
    """YAML 1.2, jak w `docker compose`: `restart: no` to tekst, a `22:22` to porty, nie liczba w systemie sześćdziesiątkowym."""


class _Dumper(yaml.SafeDumper):
    def ignore_aliases(self, data: Any) -> bool:
        return True


_TAG = "tag:yaml.org,2002:"
_Loader.yaml_implicit_resolvers = {
    first: [(tag, rule) for tag, rule in rules if tag not in {_TAG + kind for kind in ("bool", "int", "float", "timestamp")}]
    for first, rules in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
_Loader.add_implicit_resolver(_TAG + "bool", re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"), list("tTfF"))
_Loader.add_implicit_resolver(_TAG + "float", re.compile(r"^[-+]?(?:[0-9][0-9_]*\.[0-9_]*|\.[0-9][0-9_]*)(?:[eE][-+]?[0-9]+)?$"), list("-+.0123456789"))
_Loader.add_implicit_resolver(_TAG + "int", re.compile(r"^[-+]?(?:0[0-7_]*|[1-9][0-9_]*|0x[0-9a-fA-F_]+)$"), list("-+0123456789"))


class Ports:
    """Wolne porty na docelowym węźle. TCP i UDP tej samej gry dostają ten sam numer."""

    def __init__(self, busy: set[int], open_ports: list[int] | None = None, same_node: bool = False):
        self.busy, self.open_ports, self.same_node = set(busy), open_ports, same_node
        self.chosen: dict[int, int] = {}

    def pick(self, wanted: int) -> int:
        if wanted in self.chosen:
            return self.chosen[wanted]
        port = wanted
        # na zewnątrz widać tylko otwarte porty: klon dostaje taki, chyba że port oryginału na tym samym węźle też był zamknięty
        if self.open_ports is not None and not (self.same_node and wanted not in self.open_ports):
            port = next((p for p in (wanted, *self.open_ports) if p in self.open_ports and p not in self.busy), wanted)
        while port in self.busy:
            port = random.randint(*SPARE_PORTS)
        self.busy.add(port)
        self.chosen[wanted] = port
        return port

    @property
    def moved(self) -> list[tuple[int, int]]:
        return sorted((old, new) for old, new in self.chosen.items() if old != new)


@dataclass
class Result:
    text: str
    volumes: dict[str, str] = field(default_factory=dict)  # prawdziwa nazwa wolumenu oryginału → wolumen klona
    notes: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)  # z tym nie da się bezpiecznie sklonować
    files: list[str] = field(default_factory=list)  # pliki i foldery leżące obok compose

    def note(self, text: str) -> None:
        if text not in self.notes:
            self.notes.append(text)

    def problem(self, text: str) -> None:
        if text not in self.problems:
            self.problems.append(text)

    def file(self, path: str) -> None:
        if path not in self.files:
            self.files.append(path)


def parse(text: str) -> dict[str, Any]:
    try:
        data = yaml.load(text or "", Loader=_Loader) or {}  # noqa: S506 — _Loader dziedziczy po SafeLoader
    except yaml.YAMLError:
        data = {}
    if not isinstance(data, dict) or not isinstance(data.get("services"), dict):
        raise ValueError(t("clone.err.compose"))
    return data


def _split(entry: str) -> tuple[str, str, str, str]:
    """`[ip:][host:]kontener[/proto]` → (ip, host, kontener, proto)."""
    left, _, proto = entry.partition("/")
    rest, _, target = left.rpartition(":")
    ip, sep, published = rest.rpartition(":")
    return (ip, published, target, proto) if sep else ("", rest, target, proto)


def _span(value: str) -> list[int] | None:
    match = _RANGE.match(value.strip())
    if not match:
        return None
    low, high = int(match[1]), int(match[2] or match[1])
    return list(range(low, high + 1)) if 0 < low <= high < 65536 and high - low < 1000 else None


def _published(entry: Any, env: dict[str, str]) -> tuple[str, str, str, str]:
    if isinstance(entry, dict):
        return (str(entry.get("host_ip") or ""), _expand(str(entry.get("published") or ""), env), _expand(str(entry.get("target") or ""), env),
                str(entry.get("protocol") or ""))  # fmt: skip
    return _split(_expand(str(entry), env))


def shown_ports(text: str) -> list[str]:
    """Porty węzła do pokazania człowiekowi: `2456/udp`, `7777/tcp + udp`."""
    found: dict[int, set[str]] = {}
    for service in parse(text)["services"].values():
        for entry in (service or {}).get("ports") or []:
            _, published, _, proto = _published(entry, {})
            for port in _span(published) or []:
                found.setdefault(port, set()).add(proto or "tcp")
    return [f"{port}/{' + '.join(sorted(kinds))}" for port, kinds in sorted(found.items())]


def host_ports(text: str, env: dict[str, str]) -> set[int]:
    """Porty węzła, które zajmuje plik."""
    found: set[int] = set()
    for service in parse(text)["services"].values():
        for entry in (service or {}).get("ports") or []:
            found |= set(_span(_published(entry, env)[1]) or [])
    return found


def _ports(service: dict[str, Any], env: dict[str, str], ports: Ports, out: Result) -> bool:
    fresh: list[Any] = []
    changed = False
    for entry in service.get("ports") or []:
        ip, published, target, proto = _published(entry, env)
        wanted, inside = _span(published), _span(target)
        if not published:  # bez portu węzła Docker sam da wolny
            fresh.append(entry)
            continue
        if not wanted or not inside:
            out.problem(t("clone.err.port", port=entry if not isinstance(entry, dict) else published))
            fresh.append(entry)
            continue
        if len(inside) != len(wanted):  # `3000-3010:80`: dowolny z zakresu, wystarczy jeden wolny
            wanted = wanted[:1] * len(inside)
        picked = [ports.pick(p) for p in wanted]
        if picked == wanted:
            fresh.append(entry)
            continue
        changed = True
        if isinstance(entry, dict):
            fresh += [{**entry, "published": str(host), "target": box} for host, box in zip(picked, inside)]
        else:
            fresh += [f"{ip + ':' if ip else ''}{host}:{box}{'/' + proto if proto else ''}" for host, box in zip(picked, inside)]
    if changed:
        service["ports"] = fresh
    return changed


def host_path(source: str, read_only: bool, out: Result) -> None:
    """Folder węzła podpięty do aplikacji: z zapisem byłby wspólny dla oryginału i klona."""
    if source.startswith("/"):
        path = posixpath.normpath(source)
        if any(path == item or path.startswith(item + "/") for item in SHARED):
            return
        (out.note(t("clone.note.host_path", path=path)) if read_only else out.problem(t("clone.err.host_path", path=path)))
    elif source.startswith(("~", "$")) or ".." in source.split("/"):
        out.problem(t("clone.err.host_path", path=source))
    elif source.startswith("."):
        out.file(source)


def _mounts(service: dict[str, Any], env: dict[str, str], out: Result) -> None:
    for entry in service.get("volumes") or []:
        if isinstance(entry, dict):
            if entry.get("type") == "bind":
                source = _expand(str(entry.get("source") or ""), env)
                host_path(source if source.startswith(("/", "~", "$", ".")) else f"./{source}", bool(entry.get("read_only")), out)
        else:
            source, sep, rest = _expand(str(entry), env).partition(":")
            if sep:
                host_path(source, "ro" in rest.partition(":")[2].split(","), out)


def _side_file(path: Any, env: dict[str, str], out: Result) -> None:
    text = _expand(str(path or ""), env)
    if text and text not in ENV_FILES and not re.match(r"^(https?|git|ssh)://|^git@|^docker-image://|^service:", text):
        host_path(text if text.startswith(("/", "~", "$", ".")) else f"./{text}", True, out)


def _side_files(data: dict[str, Any], service: dict[str, Any], env: dict[str, str], out: Result) -> None:
    listed = service.get("env_file")
    for entry in listed if isinstance(listed, list) else [listed]:
        _side_file(entry.get("path") if isinstance(entry, dict) else entry, env, out)
    build = service.get("build")
    if build:
        _side_file((build.get("context") or ".") if isinstance(build, dict) else build, env, out)
    for section in ("configs", "secrets"):
        for entry in (data.get(section) or {}).values() if isinstance(data.get(section), dict) else []:
            if isinstance(entry, dict):
                _side_file(entry.get("file"), env, out)


def _networks(data: dict[str, Any], out: Result) -> bool:
    changed = False
    nets = data.get("networks") if isinstance(data.get("networks"), dict) else {}
    for key, net in nets.items():
        if not isinstance(net, dict):
            continue
        if net.get("driver") in ("macvlan", "ipvlan"):
            out.problem(t("clone.err.network", name=key))
        if net.get("external") or net.get("name"):
            out.note(t("clone.note.network", name=net.get("name") or key))
        drop = [k for k in ("external", "name", "ipam") if k in net]
        options = net.get("driver_opts")
        if isinstance(options, dict) and "com.docker.network.bridge.name" in options:
            drop.append("driver_opts")
        if drop:
            nets[key] = {k: v for k, v in net.items() if k not in drop} or None
            changed = True
    return changed


def _volumes(data: dict[str, Any], env: dict[str, str], slug: str, out: Result) -> bool:
    changed = False
    volumes = data.get("volumes") if isinstance(data.get("volumes"), dict) else {}
    for key, volume in volumes.items():
        if not isinstance(volume, dict):
            continue
        options = volume.get("driver_opts") if isinstance(volume.get("driver_opts"), dict) else {}
        if options and options.get("type") != "tmpfs":
            out.problem(t("clone.err.volume", name=key))  # NFS, dysk sieciowy albo folder węzła: to samo miejsce co w oryginale
        if volume.get("external") or volume.get("name"):
            legacy = volume["external"].get("name") if isinstance(volume.get("external"), dict) else None
            out.volumes[_expand(str(volume.get("name") or legacy or key), env)] = f"{slug}_{key}"
            volumes[key] = {k: v for k, v in volume.items() if k not in ("external", "name")} or None
            changed = True
    return changed


def _own_name(service: dict[str, Any], env: dict[str, str]) -> bool:
    """Bez `container_name` (musi być jedna na serwerze); stara nazwa zostaje jako alias w sieciach klona."""
    if "container_name" not in service:
        return False
    alias = _expand(str(service.pop("container_name")), env)
    if service.get("network_mode"):
        return True
    nets = service.get("networks")
    nets = {str(n): None for n in nets} if isinstance(nets, list) else dict(nets) if isinstance(nets, dict) and nets else {"default": None}
    for key, net in nets.items():
        net = dict(net or {})
        net["aliases"] = list(dict.fromkeys([*(net.get("aliases") or []), alias]))
        nets[key] = net
    service["networks"] = nets
    return True


def _fixed_address(service: dict[str, Any], out: Result) -> bool:
    changed = service.pop("mac_address", None) is not None
    for key, net in (service.get("networks") or {}).items() if isinstance(service.get("networks"), dict) else []:
        fixed = [k for k in ("ipv4_address", "ipv6_address", "mac_address", "link_local_ips") if isinstance(net, dict) and k in net]
        if fixed:
            service["networks"][key] = {k: v for k, v in net.items() if k not in fixed} or None
            out.note(t("clone.note.fixed_ip"))
            changed = True
    return changed


def rewrite(text: str, env: dict[str, str], slug: str, ports: Ports, same_node: bool) -> Result:
    """Plik dla klona `slug`. `env` to zmienne stacka, bo nazwy, ścieżki i porty bywają zapisane jako `${…}`."""
    data, out = parse(text), Result(text)
    changed = data.pop("name", None) is not None
    if data.get("include"):
        out.problem(t("clone.err.include"))
    for name, service in data["services"].items():
        if not isinstance(service, dict):
            continue
        if isinstance(service.get("extends"), dict) and service["extends"].get("file"):
            out.problem(t("clone.err.include"))
        modes = [str(service.get(k) or "") for k in ("network_mode", "pid", "ipc")] + [str(v) for v in service.get("volumes_from") or []]
        if service.get("external_links") or any(m.startswith("container:") for m in modes):
            out.problem(t("clone.err.shared", service=name))
        if service.get("network_mode") == "host" and same_node:
            out.problem(t("clone.err.host_network", service=name))
        _mounts(service, env, out)
        _side_files(data, service, env, out)
        for step in (_own_name(service, env), _fixed_address(service, out), _ports(service, env, ports, out)):
            changed = step or changed
    for step in (_networks(data, out), _volumes(data, env, slug, out)):
        changed = step or changed
    if changed:
        out.text = yaml.dump(data, Dumper=_Dumper, sort_keys=False, allow_unicode=True, width=1000)
    return out
