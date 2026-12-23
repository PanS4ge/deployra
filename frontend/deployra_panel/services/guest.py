"""Konto na węzeł: ktoś zaufany sam stawia swoje aplikacje, ale tylko w granicach, które ustawił administrator.

Przydział (`users.quota`): ile aplikacji (None = bez limitu), ile RAM-u (None = bez limitu) i CPU na każdą, z jakich domen
i węzłów może korzystać i czy sam wybiera węzeł. Źródła są te same, co w kreatorze administratora:
- obraz, docker run, compose i szablony → stack compose z własną siecią i wolumenami, zbudowany wyłącznie z dozwolonych opcji
  (lista `SERVICE_KEYS`; wszystko spoza niej odrzucamy, zamiast szukać niebezpiecznych),
- pliki, strona statyczna i Git → zwykła aplikacja, ale w sieci konta (`AppSpec.network`), nie we wspólnej sieci węzła.
"""

from __future__ import annotations

import asyncio
import ipaddress
import random
import re
import shlex
from typing import Any
from urllib.parse import urlsplit

import httpx
import yaml

from deployra_common import envfile
from deployra_common.client import RemoteError
from deployra_common.jobs import Job
from deployra_common.runtimes import RUNTIMES
from deployra_common.schemas import AppSource, AppSpec, VolumeMount

from ..db import now
from ..i18n import t
from ..plugins import read_fields
from . import access, deploy, disk_care, dns, docker_run, node_ingress, node_join, resources, suffixes

STACK_KINDS = ("template", "image", "docker", "compose")
KINDS = (*STACK_KINDS, "static", "runtime", "git")
LOCK = asyncio.Lock()  # policzenie serwerów i zapis nowego muszą iść razem
MIN_MB, MAX_SERVERS, MAX_SERVICES = 128, 1000, 4
SERVICE_KEYS = {"image", "restart", "command", "entrypoint", "environment", "ports", "volumes", "user", "hostname", "working_dir", "tty", "stdin_open",
                "shm_size", "tmpfs", "ulimits", "stop_signal", "stop_grace_period", "init", "read_only", "depends_on", "healthcheck", "platform",
                "mem_limit", "cpus", "pids_limit"}  # fmt: skip
LABEL = re.compile(r"^[a-z0-9]([a-z0-9-]{0,40}[a-z0-9])?$")
DOMAIN = re.compile(r"^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}$")
VOLUME = re.compile(r"^([A-Za-z0-9][A-Za-z0-9_.-]{0,100}):(/[^:$]*)(:(ro|rw))?$")
PORT = re.compile(r"^(?:(\d{1,5}):)?(\d{1,5})(?:/(tcp|udp))?$")
RESERVED_PORTS = {2750, 2751, 2752, 5432, 3306, 6379, 27017, *range(51800, 51850)}  # Deployra, WireGuard, bazy innych aplikacji
SPARE_PORTS = (30000, 39999)
DATA_PATH = re.compile(r"^(/[A-Za-z0-9._-]+)+$")


# --- przydział -------------------------------------------------------------------------------------


def known_domains(panel: Any) -> list[str]:
    """Domeny administratora: domena aplikacji, certyfikaty wildcard i domeny nadrzędne host proxy.

    Bez domen przyniesionych przez użytkowników, stron w archiwum i końcówek, których nikt nie ma na własność (glogow.pl, com.pl).
    """
    from .own_domain import foreign_sites

    foreign = foreign_sites(panel)
    found = {str(panel.db.setting("base_domain") or "").lower()}
    for row in panel.db.fetchall("SELECT domains FROM certificates"):
        found |= {d[2:] for d in row["domains"] or [] if d.startswith("*.")}
    for row in panel.db.fetchall("SELECT id, domains FROM sites WHERE archived = 0"):
        if row["id"] not in foreign:
            found |= {suffixes.parent(d.lower().removeprefix("*.")) for d in row["domains"] or []}
    return sorted(d for d in found if DOMAIN.match(d) and not suffixes.is_suffix(d))


def hide_domain(panel: Any, domain: str, hide: bool) -> None:
    """Domena, która nie należy do administratora, znika z listy do rozdania. Kont, które już ją mają, to nie zmienia."""
    hidden = set(panel.db.setting("hidden_domains") or [])
    if hide and domain not in known_domains(panel):
        raise ValueError(t("guest.bad_domain", domain=domain or "—"))
    panel.db.set_setting("hidden_domains", sorted(hidden | {domain} if hide else hidden - {domain}))


def quota_from_form(panel: Any, form: Any) -> dict[str, Any]:
    def number(key: str, default: float, low: float, high: float) -> float:
        try:
            return max(low, min(float(str(form.get(key) or default).replace(",", ".")), high))
        except ValueError:
            return default

    domains = {d.strip().lower().removeprefix("*.") for d in [*form.getlist("quota_domain"), *re.split(r"[\s,]+", str(form.get("quota_domains") or ""))]}
    domains.discard("")
    if bad := next((d for d in domains if not DOMAIN.match(d)), None):
        raise ValueError(t("guest.bad_domain", domain=bad))
    nodes = [int(n) for n in form.getlist("quota_node") if str(n).isdigit() and panel.node(int(n))]
    return {"servers": None if form.get("quota_servers_free") else int(number("quota_servers", 1, 1, MAX_SERVERS)),
            "memory_mb": None if form.get("quota_memory_free") else int(number("quota_memory", 2048, MIN_MB, 1048576)),
            "disk_mb": int(number("quota_disk", 0, 0, 1048576) * 1024) or None, "disk_stop": bool(form.get("quota_disk_stop")),
            "cpus": number("quota_cpus", 0, 0, 256) or None, "domains": sorted(domains), "own_domain": bool(form.get("quota_own_domain")), "nodes": nodes,
            "pick_node": bool(form.get("quota_pick_node"))}  # fmt: skip


def owned(panel: Any, user_id: int) -> list[dict[str, Any]]:
    return panel.db.fetchall("SELECT * FROM apps WHERE owner_id = ? ORDER BY id", [user_id])


def left(panel: Any, user: dict[str, Any]) -> int | None:
    """Ile aplikacji konto może jeszcze postawić; None = bez limitu."""
    quota = user.get("quota") if user.get("scoped") else None
    if quota and quota.get("servers") is None:
        return None
    return max(0, int(quota["servers"]) - len(owned(panel, user["id"]))) if quota else 0


def allowance(panel: Any, user: dict[str, Any]) -> str:
    count = left(panel, user)
    return t("guest.allowance_free") if count is None else t("guest.allowance", count=count)


def can_create(panel: Any, user: dict[str, Any]) -> bool:
    return left(panel, user) != 0


def allowed_nodes(panel: Any, quota: dict[str, Any]) -> list[dict[str, Any]]:
    rows = panel.db.fetchall("SELECT * FROM nodes WHERE status = 'paired' ORDER BY name")
    return [n for n in rows if not quota.get("nodes") or n["id"] in quota["nodes"]]


def offers(panel: Any) -> list[dict[str, Any]]:
    """Gotowe serwery do wyboru: Minecraft i szablony z katalogu."""
    out = []
    minecraft = panel.plugins.app_template("apps-catalog:minecraft")
    if minecraft:
        out.append({"key": minecraft["key"], "name": minecraft["name"], "description": minecraft["description"], "icon": minecraft["icon"], "game": True, "db": False,
                    "fields": minecraft["fields"]})  # fmt: skip
    for tpl in panel.plugins.app_templates():
        out.append({"key": tpl["key"], "name": tpl["name"], "description": tpl["description"], "icon": tpl["icon"], "game": tpl["category"] == "games",
                    "db": tpl["category"] == "database", "fields": (panel.plugins.app_template(tpl["key"]) or {}).get("fields") or []})  # fmt: skip
    return out


# --- budowa bezpiecznego stacka --------------------------------------------------------------------


def from_template(prefill: dict[str, Any]) -> dict[str, Any]:
    """Szablon z obrazem → ten sam stack compose, co z polecenia docker run."""
    if prefill["kind"] == "compose":
        return prefill
    env, _ = envfile.parse(prefill.get("env") or "")
    volumes = []
    for line in (prefill.get("volumes") or "").split():
        source, target, *mode = line.split(":")
        volumes.append((source, target, mode == ["ro"]))
    box = {"name": prefill["slug"], "image": prefill["source"]["image"], "command": prefill["source"].get("command") or [], "ports": [], "env": env,
           "volumes": volumes, "memory_mb": None, "cpus": None, "extra": {}, "host_network": False}  # fmt: skip
    out = docker_run.as_compose([box], [])
    return {**prefill, "kind": "compose", "source": out["source"], "env": out["env"]}


def check_env(env: dict[str, str], known: dict[str, str] | None = None) -> None:
    """Nazwy, które sterują samym compose albo węzłem zamiast aplikacją; te, które stack już miał (Minecraft), zostają."""
    if bad := [k for k in env if k.upper().startswith(("DEPLOYRA_", "COMPOSE_", "DOCKER_")) and k not in (known or {})]:
        raise ValueError(t("guest.not_allowed", what=", ".join(bad)))


def _ports(entries: Any, service: str) -> list[tuple[int, int, str]]:
    """Lista `ports` → (port hosta, port kontenera, protokół). Adresy IP i zakresy odrzucamy."""
    out = []
    for entry in entries or []:
        match = PORT.match(str(entry)) if isinstance(entry, (str, int)) else None
        if not match or not 0 < int(match[2]) < 65536 or not 0 < int(match[1] or 1) < 65536:
            raise ValueError(t("guest.bad_port", port=entry))
        out.append((int(match[1] or match[2]), int(match[2]), match[3] or "tcp"))
    return out


def build(text: str, quota: dict[str, Any], main_port: int, expose: str | None, busy: set[int], trusted: bool,
          open_ports: list[int] | None = None, direct: bool = True, internal: bool = False) -> tuple[str, str, int, int]:  # fmt: skip
    """(compose, główna usługa, port hosta, który publikuje Deployra, port do wpisania w grze).
    ValueError, gdy plik chce czegoś spoza listy dozwolonych."""
    if not trusted and "DEPLOYRA_" in text:  # zmienne samego węzła — także przez ${…}
        raise ValueError(t("guest.not_allowed", what="DEPLOYRA_*"))
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        raise ValueError(t("drun.err_no_command")) from None
    if not trusted and "DEPLOYRA_" in str(data):  # "\\x44EPLOYRA_…" w cudzysłowie to po wczytaniu ta sama nazwa
        raise ValueError(t("guest.not_allowed", what="DEPLOYRA_*"))
    services = data.get("services") if isinstance(data, dict) else None
    if not isinstance(services, dict) or not services or not all(isinstance(s, dict) for s in services.values()):
        raise ValueError(t("drun.err_no_command"))
    if len(services) > MAX_SERVICES:
        raise ValueError(t("guest.too_many", count=MAX_SERVICES))
    if extra := set(data) - {"services", "volumes", "version", "name"}:
        raise ValueError(t("guest.not_allowed", what=", ".join(sorted(map(str, extra)))))
    if any(v for v in (data.get("volumes") or {}).values()):  # sterowniki, external i cudze nazwy wolumenów
        raise ValueError(t("guest.not_allowed", what="volumes"))
    main = expose or next(iter(services))
    if main not in services:
        raise ValueError(t("drun.err_no_command"))
    share, host_port, play_port = len(services), 0, 0
    taken: set[tuple[int, str]] = {(p, proto) for p in busy for proto in ("tcp", "udp")}
    chosen: dict[int, int] = {}
    names: set[str] = set()
    clean: dict[str, Any] = {}

    def free_port(wanted: int, proto: str, main: bool = False) -> int:
        """Port z polecenia, a zajęty albo zastrzeżony — losowy wolny. Para TCP i UDP tej samej gry dostaje ten sam numer.
        Na maszynie z kilkoma otwartymi portami ruch z zewnątrz dostaje tylko taki port; strona pod domeną go nie potrzebuje."""
        port = chosen.get(wanted, wanted)
        if open_ports is not None and direct:
            spot = next((p for p in (port, *open_ports) if p in open_ports and (p, proto) not in taken), None)
            if spot is None and main:
                raise ValueError(t("guest.no_open_port"))
            port = spot or 0
        while (port < 1024 or port in RESERVED_PORTS) and port not in (open_ports or ()) or (port, proto) in taken or (
                open_ports and not direct and port in open_ports):  # fmt: skip
            port = random.randint(*SPARE_PORTS)
        taken.add((port, proto))
        chosen.setdefault(wanted, port)
        return port

    for name, service in services.items():
        if extra := set(service) - SERVICE_KEYS:
            raise ValueError(t("guest.not_allowed", what=", ".join(sorted(map(str, extra)))))
        if not isinstance(service.get("image"), str) or not service["image"].strip():
            raise ValueError(t("guest.needs_image"))
        out = {k: v for k, v in service.items() if k != "ports"}
        for volume in service.get("volumes") or []:
            match = VOLUME.match(volume) if isinstance(volume, str) else None
            if not match:
                raise ValueError(t("guest.bad_volume", volume=volume if isinstance(volume, str) else "volumes"))
            names.add(match[1])
        ports = []
        for host, target, proto in [] if internal else _ports(service.get("ports"), name):
            port = free_port(host, proto, name == main and target == main_port)
            if name == main and target == main_port:
                play_port = play_port or port
            if name == main and target == main_port and proto == "tcp" and not host_port:
                host_port = port  # ten port publikuje Deployra
            else:
                ports.append(f"{port}:{target}/{proto}")
        if ports and not internal:
            out["ports"] = ports
        out.update(restart="unless-stopped", pids_limit=1024, security_opt=["no-new-privileges:true"])
        out.pop("mem_limit", None)
        if quota.get("memory_mb"):
            out["mem_limit"] = f"{max(64, quota['memory_mb'] // share)}m"
        out.pop("cpus", None)
        if quota.get("cpus"):
            out["cpus"] = round(quota["cpus"] / share, 2)
        clean[str(name)] = out
    result: dict[str, Any] = {"services": clean}
    if names:
        result["volumes"] = {n: {} for n in sorted(names)}
    host_port = 0 if internal else host_port or free_port(main_port, "tcp", True)
    return yaml.safe_dump(result, sort_keys=False, allow_unicode=True, width=1000), main, host_port, play_port or host_port


# --- węzeł i adres ---------------------------------------------------------------------------------


def public_host(node: dict[str, Any]) -> str | None:
    """Adres węzła, pod który da się połączyć z internetu (do gry); None dla węzła za NAT-em albo w VPN."""
    if node.get("transport") != "direct":
        return None
    host = urlsplit(node.get("api_url") or "").hostname or ""
    try:
        return host if ipaddress.ip_address(host).is_global else None
    except ValueError:
        return host if "." in host and not host.endswith((".local", ".internal", ".lan")) else None


async def choose_node(panel: Any, quota: dict[str, Any], need_mb: int, wanted: int | None, game: bool, since: tuple[int, int, int] | None = None) -> dict[str, Any]:
    """Wskazany węzeł (gdy konto może wybierać) albo najluźniejszy (wolny RAM i liczba kontenerów); do gry najpierw widoczne z internetu."""
    nodes = allowed_nodes(panel, quota)
    if wanted and quota.get("pick_node"):
        nodes = [n for n in nodes if n["id"] == wanted]
    if since and not (nodes := [n for n in nodes if deploy.node_since(n, since)]):
        raise ValueError(t("guest.old_node", version=".".join(map(str, since))))
    usages = await asyncio.gather(*(resources.current(panel, n) for n in nodes))
    fits = []
    for node, usage in zip(nodes, usages):
        host = (usage or {}).get("host") or {}
        free = resources.free_mb(host)
        if free is not None and free - need_mb >= resources.MIN_FREE_MB and (host.get("disk") or 0) < resources.DISK_FULL:
            running = sum(c.get("state") == "running" for c in (usage or {}).get("containers") or [])
            fits.append((bool(game and public_host(node)), resources.score(free, running, need_mb), node))
    if not fits:
        raise ValueError(t("guest.no_room", ram=need_mb))
    return max(fits, key=lambda item: item[:2])[2]


async def busy_ports(panel: Any, node: dict[str, Any]) -> set[int]:
    try:
        items = await panel.node_client(node).get("/api/containers") or []
    except (RemoteError, httpx.HTTPError, OSError):
        raise ValueError(t("msg.node_not_responding")) from None
    found = {int(p["host"]) for c in items if isinstance(c, dict) for p in c.get("ports") or [] if p.get("host")}
    for app in panel.db.fetchall("SELECT * FROM apps WHERE node_id = ?", [node["id"]]):
        found |= {app["host_port"], _planned_port(panel, app)}  # także port aplikacji, która dopiero się wdraża
    return found - {None}


def _planned_port(panel: Any, app: dict[str, Any]) -> int | None:
    try:
        return deploy.load(panel, app)[0].host_port
    except (ValueError, KeyError, TypeError):  # uszkodzona specyfikacja nie może blokować cudzych wdrożeń
        return None


def pick_domain(panel: Any, quota: dict[str, Any], label: str, zone: str, app_id: int | None = None) -> str | None:
    """`nazwa` + domena z przydziału; zajętej przez inną aplikację, host proxy albo panel nie oddajemy."""
    from .own_domain import _taken

    label, zone = label.strip().lower(), zone.strip().lower()
    if not label or not zone:
        return None
    if zone not in quota["domains"]:
        raise ValueError(t("guest.bad_domain", domain=zone))
    if not LABEL.match(label):
        raise ValueError(t("guest.bad_label"))
    domain = f"{label}.{zone}"
    if domain in _taken(panel, app_id):
        raise ValueError(t("guest.domain_taken", domain=domain))
    return domain


def may_own_domain(quota: dict[str, Any]) -> bool:
    return bool(quota.get("own_domain", True))  # konta sprzed tej opcji też mogą


def pick_address(panel: Any, quota: dict[str, Any], form: Any, app_id: int | None = None) -> tuple[str | None, bool]:
    """Wybór z kroku „Adres” → (domena albo None, czy to własna domena użytkownika)."""
    from . import own_domain

    kind = _text(form, "addr") or ("own" if _text(form, "own_domain") else "sub")
    if kind == "own":
        if not may_own_domain(quota):
            raise ValueError(t("own.not_allowed"))
        return own_domain.check_name(panel, _text(form, "own_domain"), app_id), True
    return (pick_domain(panel, quota, _text(form, "label"), _text(form, "zone"), app_id) if kind == "sub" else None), False


# --- utworzenie ------------------------------------------------------------------------------------


def _slug(panel: Any, name: str, user_id: int) -> str:
    """Z numerem konta: nazwa nie trafi na pliki ani wolumeny, które zostały po cudzej aplikacji."""
    base = f"{docker_run._slug(name)[:26].strip('-') or 'serwer'}-u{user_id}"
    slug, n = base, 1
    while panel.db.get("apps", slug, key="slug"):
        n += 1
        slug = f"{base}-{n}"
    return slug


def _text(form: Any, key: str, default: str = "") -> str:
    return str(form.get(key) or default).strip()


def _number(form: Any, *keys: str) -> int:
    value = next((v for key in keys if (v := _text(form, key))), "0")
    return int(value) if value.isdigit() else 0


def _stack_source(panel: Any, form: Any, kind: str, key: str, limit_mb: int | None = None) -> dict[str, Any]:
    """Obraz, docker run, compose albo szablon → dane stacka: {source, env, container_port, game, trusted}."""
    if kind == "template":
        offer = next((o for o in offers(panel) if o["key"] == key), None)
        prefill = panel.plugins.app_template(key) if offer else None
        if not prefill:
            raise ValueError(t("msg.no_template"))
        env, scopes = envfile.parse(prefill.get("env") or "")
        need = prefill.get("memory_mb") or 0
        if offer["game"] and limit_mb and limit_mb < need and "MEMORY" not in env:  # gra bez pamięci tylko by się restartowała
            raise ValueError(t("guest.game_ram", name=prefill["name"], need=need, ram=limit_mb))
        prefill["env"] = envfile.dump({**env, **read_fields(prefill, form)}, scopes)
        return {**from_template(prefill), "game": offer["game"], "trusted": True}
    if kind == "image":
        if not (image := _text(form, "image")):
            raise ValueError(t("guest.needs_image"))
        try:
            command = shlex.split(_text(form, "command"))
        except ValueError:
            raise ValueError(t("drun.err_no_command")) from None
        source = from_template({"kind": "image", "slug": "app", "source": {"image": image, "command": command}, "container_port": 0})
    elif kind == "compose":
        source = {"source": {"compose": _text(form, "compose"), "expose_service": _text(form, "expose_service")}, "container_port": 0}
    else:
        source = docker_run.parse(_text(form, "command"), compose=True)
    return {**source, "game": bool(form.get("game")), "trusted": False}


def _app_source(form: Any, kind: str) -> AppSource:
    """Aplikacja z plików, strona albo repozytorium Git — tak jak w kreatorze administratora."""
    if kind == "static":
        return AppSource(kind="static")
    if kind == "runtime":
        return AppSource(kind="runtime", runtime=_text(form, "runtime"), start_command=_text(form, "start_command") or None,
                         install_command=_text(form, "install_command") or None, entry=_text(form, "entry") or None)  # fmt: skip
    url = _text(form, "git_url")
    if not url.startswith("https://") and not _text(form, "git_ssh_key"):
        raise ValueError(t("guest.git_https"))
    if _text(form, "git_mode") == "runtime":
        return AppSource(**{**_app_source(form, "runtime").model_dump(), "git_url": url, "git_branch": _text(form, "git_branch", "main"),
                            "build_context": _text(form, "build_context", "."), "git_token": _text(form, "git_token") or None,
                            "git_ssh_key": _text(form, "git_ssh_key") or None})  # fmt: skip
    return AppSource(kind="git", git_url=url, git_branch=_text(form, "git_branch", "main"), dockerfile=_text(form, "dockerfile", "Dockerfile"),
                     build_context=_text(form, "build_context", "."), git_static_dir=_text(form, "git_static_dir") or None,
                     git_token=_text(form, "git_token") or None, git_ssh_key=_text(form, "git_ssh_key") or None)  # fmt: skip


def network(user_id: int) -> str:
    """Wspólna sieć aplikacji jednego konta: strona widzi swoją bazę jako `app-<slug>`, a cudzych rzeczy nie widzi."""
    return f"deployra-u{user_id}"


def _open_port(open_ports: list[int] | None, busy: set[int]) -> int:
    port = next((p for p in open_ports or [] if p not in busy), None)
    if port is None:
        raise ValueError(t("guest.no_open_port"))
    return port


def _data_volume(form: Any, user_id: int, slug: str) -> list[VolumeMount]:
    path = _text(form, "data_path").rstrip("/")
    if not path:
        return []
    if not DATA_PATH.match(path) or ".." in path.split("/"):
        raise ValueError(t("guest.bad_data_path"))
    return [VolumeMount(source=f"{network(user_id)}-{slug}-data", target=path)]


async def create(panel: Any, user: dict[str, Any], form: Any, panel_url: str, upload: str | None = None) -> tuple[int, Job]:
    """Nowa aplikacja konta z przydziałem: (id przypisania, zadanie wdrożenia). ValueError z powodem, gdy coś wykracza poza przydział.
    `upload` — ZIP z plikami strony albo aplikacji."""
    quota = user.get("quota")
    if not user.get("scoped") or not quota:
        raise ValueError(t("guest.no_quota"))
    name = _text(form, "name")[:60]
    if not name:
        raise ValueError(t("guest.no_name"))
    key = _text(form, "template")
    kind = _text(form, "kind") or ("docker" if key == "docker" else "template")
    if kind not in KINDS:
        raise ValueError(t("guest.not_allowed", what=kind))
    domain, own = pick_address(panel, quota, form)
    internal = _text(form, "addr") == "internal"
    worker = False
    stack = _stack_source(panel, form, kind, key, quota.get("memory_mb")) if kind in STACK_KINDS else None
    own_env, own_scopes = envfile.parse(_text(form, "env"))
    check_env(own_env)
    if stack:
        game, trusted = stack["game"], stack["trusted"]
        port = int(stack["container_port"] or 0) or _number(form, "container_port", "port")
        if not 0 < port < 65536:
            raise ValueError(t("drun.note_no_port"))
        env, scopes = envfile.parse(stack.get("env") or "")
        if not trusted:
            check_env(env)
        env, scopes = {**env, **own_env}, {**scopes, **own_scopes}
        if kind == "image" and env:  # zmienne z formularza muszą jeszcze trafić do usługi w pliku
            stack["source"]["compose"] = _with_env(stack["source"]["compose"], list(env))
        if "MEMORY" in env and key.endswith(":minecraft") and quota.get("memory_mb"):  # pamięć Javy musi się zmieścić w limicie kontenera
            env["MEMORY"] = f"{max(512, int(quota['memory_mb'] * 0.75))}M"
    else:
        game, source, env, scopes = False, _app_source(form, kind), own_env, own_scopes
        kind = source.kind  # Git bez Dockerfile to aplikacja ze środowiskiem
        port = _number(form, "container_port", "port")
        worker = kind == "runtime" and not port and not RUNTIMES[source.runtime or ""].port
        if worker:  # bot albo skrypt nie ma czego wystawiać
            domain, own, internal = None, False, False
        if (kind == "static" or source.git_static_dir) and not domain:
            raise ValueError(t("guest.static_needs_domain"))
    if not domain and not internal and not game and not worker:  # strony idą przez reverse proxy, żeby nie zjadać portów
        raise ValueError(t("guest.needs_domain"))

    disk_care.check_room(panel, user)
    async with LOCK:
        if not can_create(panel, user):
            raise ValueError(t("guest.limit", count=quota["servers"]))
        repo = not stack and kind == "runtime" and bool(source.git_url)
        node = await choose_node(panel, quota, quota.get("memory_mb") or resources.DEFAULT_NEED, _number(form, "node_id"), game,
                                 deploy.GIT_RUNTIME_SINCE if repo else deploy.INTERNAL_SINCE if internal else deploy.ISOLATED_SINCE if kind in ("runtime", "git") else None)  # fmt: skip
        if own and game and not public_host(node):
            raise ValueError(t("own.game_no_ip"))
        slug = _slug(panel, name, user["id"])
        play_port = None
        open_ports, web = node_join.free_for_apps(node), bool(domain and not game) and node_ingress.reachable(node)
        busy = await busy_ports(panel, node) if stack or open_ports is not None else set()
        if stack:
            text, service, host_port, play_port = build(stack["source"]["compose"], quota, port, stack["source"].get("expose_service") or None,
                                                        busy, trusted, open_ports, not web, internal)  # fmt: skip
            spec = AppSpec(slug=slug, source=AppSource(kind="compose", compose=text, expose_service=service), container_port=port, host_port=host_port or None,
                           env=env, env_scopes=scopes, domains=[domain] if domain and not game else [],
                           internal=internal, network=network(user["id"]) if deploy.isolates(node) else None)  # fmt: skip
        else:
            spec = AppSpec(slug=slug, source=source, internal=internal, container_port=port or None, env=env, env_scopes=scopes, domains=[domain] if domain else [],
                           memory_mb=quota.get("memory_mb"), cpus=quota.get("cpus"), network=network(user["id"]),
                           volumes=_data_volume(form, user["id"], slug) if kind == "git" and not source.git_static_dir else [])  # fmt: skip
            if open_ports is not None and spec.container_port and not web and not internal and not source.git_static_dir:
                spec.host_port = _open_port(open_ports, busy)
        if upload and kind in ("static", "runtime") and not repo:  # pliki trafiają na węzeł przed pierwszym wdrożeniem
            await panel.node_client(node).upload_file(f"/api/apps/{slug}/upload", upload)
        options = {"https": True, "force_ssl": True, "dns": bool(panel.db.setting("cloudflare_token")) and not own}
        app_id = deploy.create_app_row(panel, name, node["id"], spec, options)
        panel.db.update("apps", app_id, owner_id=user["id"], ram_cap_mb=quota.get("memory_mb"), own_domain=domain if own else None)
        files_only = kind == "static" or (kind == "git" and spec.source.git_static_dir)  # strona nie ma własnego kontenera
        perms = "".join(access.ALL) if not files_only else access.DEPLOY + (access.FILES if kind == "static" else "")
        grant_id = access.add(panel, user["id"], "app", perms, app_id=app_id)
    if spec.env.get("DEPLOYRA_PAIR_CODE") == "auto":
        from . import minecraft

        _, code = minecraft.create(panel, name, app_id)
        spec.env.update(DEPLOYRA_PAIR_CODE=code, DEPLOYRA_PANEL_URL=panel_url)
        panel.db.update("apps", app_id, spec=deploy.store(panel, spec, options))
    job = panel.jobs.start("deploy", f"Deploy {slug}", lambda job: _deploy(panel, job, app_id, play_port if game else None, domain, port == 25565))
    panel.db.update("apps", app_id, last_job=job.id)
    panel.notify(t("guest.notify", user=user["email"], name=name, node=node["name"]))
    return grant_id, job


def _with_env(text: str, keys: list[str]) -> str:
    data = yaml.safe_load(text)
    service = next(iter(data["services"].values()))
    service["environment"] = {**(service.get("environment") or {}), **{k: f"${{{k}}}" for k in keys}}
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=1000)


def editable(app: dict[str, Any] | None, user: dict[str, Any]) -> bool:
    """Własną aplikację z Gita albo z plików właściciel może poprawić (gałąź, port, polecenia) bez stawiania od nowa."""
    return bool(app and app.get("owner_id") == user["id"] and app["kind"] in ("git", "runtime"))


def change_source(panel: Any, app: dict[str, Any], form: Any) -> None:
    spec, options = deploy.load(panel, app)
    data = spec.model_dump()
    port = _number(form, "container_port")
    if spec.source.git_url:
        given = {**form, "git_mode": spec.source.kind if spec.source.kind == "runtime" else "", "runtime": spec.source.runtime or ""}
        fresh = _app_source(given if _text(form, "git_ssh_key") or not spec.source.git_ssh_key else {**given, "git_ssh_key": spec.source.git_ssh_key}, "git")
        fresh.git_token = fresh.git_token or spec.source.git_token
        if bool(fresh.git_static_dir) != bool(spec.source.git_static_dir):  # strona i kontener to inne uprawnienia i adres
            fresh.git_static_dir = spec.source.git_static_dir
        port = port if spec.container_port else 0
    else:
        fresh = _app_source({**form, "runtime": spec.source.runtime}, "runtime")
        port = port if spec.container_port else 0
    data.update(source=fresh.model_dump(), container_port=port or spec.container_port)
    panel.db.update("apps", app["id"], spec=deploy.store(panel, AppSpec.model_validate(data), options))


def address(node: dict[str, Any] | None, app: dict[str, Any]) -> str | None:
    """Adres z portem dla aplikacji bez domeny (baza, API, strona na próbę)."""
    if not node or app.get("domains") or app.get("own_domain") or not app.get("host_port") or app["kind"] == "static":
        return None
    return f"{public_host(node) or node['name']}:{app['host_port']}"


async def _deploy(panel: Any, job: Job, app_id: int, play_port: int | None, domain: str | None, minecraft: bool) -> dict:
    if play_port:  # przed wdrożeniem: gdy pierwsze się nie uda, po „Wdróż ponownie” adres już jest
        await set_play_address(panel, job, app_id, play_port, domain, minecraft)
    return await deploy.run(panel, job, app_id)


async def after_move(panel: Any, job: Job, app_id: int) -> None:
    """Przeniesiony serwer gry: ta sama domena i port, nowy węzeł."""
    app = panel.db.get("apps", app_id)
    if not app or not app.get("play_address"):
        return
    records = panel.db.fetchall("SELECT domain FROM dns_records WHERE site_id = ? ORDER BY id", [-app_id])
    domain = next((r["domain"] for r in records if not r["domain"].startswith("_")), None) or app.get("own_domain")
    panel.db.update("apps", app_id, dns_check=None)  # nowy węzeł = inny adres do wpisania w DNS
    port = app["play_address"].rpartition(":")[2] if app["kind"] == "compose" else str(app["host_port"] or "")
    await dns.remove_records(panel, -app_id)
    await set_play_address(panel, job, app_id, int(port) if port.isdigit() else app["host_port"], domain, any(r["domain"].startswith("_minecraft") for r in records))


async def set_play_address(panel: Any, job: Job, app_id: int, port: int, domain: str | None, minecraft: bool) -> None:
    """Adres do wpisania w grze. Domena prowadzi wprost do węzła (gry nie przechodzą przez host proxy), a w Minecrafcie SRV ukrywa port."""
    node = panel.node(panel.db.get("apps", app_id)["node_id"])
    host = public_host(node)
    address = f"{host or node['name']}:{port}"
    if not host:
        job.log(t("guest.not_public", node=node["name"]))
    own = bool(domain) and panel.db.get("apps", app_id).get("own_domain") == domain
    cf = dns.client(panel) if domain and host and not own else None
    if own:  # DNS ustawia właściciel domeny — co wpisać, pokazuje strona aplikacji
        address = f"{domain}:{port}"
        job.log(t("own.set_dns", domain=domain))
    elif cf:
        try:
            infos = await asyncio.get_running_loop().getaddrinfo(host, None)
            ip = min((i[4][0] for i in infos), key=lambda a: ipaddress.ip_address(a).version)
            zone_id, record_id = await cf.upsert(domain, ip, False)
            panel.db.insert("dns_records", site_id=-app_id, domain=domain, zone_id=zone_id, record_id=record_id, created_at=now())
            address = f"{domain}:{port}"
            if minecraft:
                srv = f"_minecraft._tcp.{domain}"
                record = await cf.create_record(zone_id, {"type": "SRV", "name": srv, "ttl": 1, "comment": "Deployra",
                                                          "data": {"priority": 0, "weight": 5, "port": port, "target": domain}})  # fmt: skip
                panel.db.insert("dns_records", site_id=-app_id, domain=srv, zone_id=zone_id, record_id=record["id"], created_at=now())
                address = domain
            job.log(f"  DNS: {domain} → {ip}")
        except (dns.DnsError, httpx.HTTPError, OSError) as exc:
            job.log(t("deploy.dns_failed", error=exc))
        finally:
            await cf.aclose()
    elif domain and host:
        job.log(t("guest.no_dns", domain=domain, host=host))
    panel.db.update("apps", app_id, play_address=address)
    job.log(t("guest.play", address=address))
