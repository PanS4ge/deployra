"""Konto z przydziałem: ktoś zaufany (kolega od gierki) sam stawia swój serwer, ale tylko w granicach, które ustawił administrator.

Przydział (`users.quota`): ile serwerów, ile RAM-u i CPU na każdy, z jakich domen i węzłów może korzystać i czy sam wybiera węzeł.
Serwer gościa zawsze jest stackiem compose — ma własną sieć i własne wolumeny, więc nie sięgnie do baz innych aplikacji —
zbudowanym wyłącznie z dozwolonych opcji (lista `SERVICE_KEYS`; wszystko spoza niej odrzucamy, zamiast szukać niebezpiecznych).
"""

from __future__ import annotations

import asyncio
import ipaddress
import random
import re
from typing import Any
from urllib.parse import urlsplit

import httpx
import yaml

from deployra_common import envfile
from deployra_common.client import RemoteError
from deployra_common.jobs import Job
from deployra_common.schemas import AppSource, AppSpec

from ..db import now
from ..i18n import t
from . import access, deploy, dns, docker_run, resources

LOCK = asyncio.Lock()  # policzenie serwerów i zapis nowego muszą iść razem
MIN_MB, MAX_SERVERS, MAX_SERVICES = 128, 50, 4
SERVICE_KEYS = {"image", "restart", "command", "entrypoint", "environment", "ports", "volumes", "user", "hostname", "working_dir", "tty", "stdin_open",
                "shm_size", "tmpfs", "ulimits", "stop_signal", "stop_grace_period", "init", "read_only", "depends_on", "healthcheck", "platform",
                "mem_limit", "cpus", "pids_limit"}  # fmt: skip
LABEL = re.compile(r"^[a-z0-9]([a-z0-9-]{0,40}[a-z0-9])?$")
DOMAIN = re.compile(r"^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}$")
VOLUME = re.compile(r"^([A-Za-z0-9][A-Za-z0-9_.-]{0,100}):(/[^:$]*)(:(ro|rw))?$")
PORT = re.compile(r"^(?:(\d{1,5}):)?(\d{1,5})(?:/(tcp|udp))?$")
RESERVED_PORTS = {2750, 2751, 2752, 5432, 3306, 6379, 27017, *range(51800, 51850)}  # Deployra, WireGuard, bazy innych aplikacji
SPARE_PORTS = (30000, 39999)


# --- przydział -------------------------------------------------------------------------------------


def known_domains(panel: Any) -> list[str]:
    """Domeny, które panel już obsługuje: domena aplikacji, certyfikaty wildcard i domeny nadrzędne host proxy."""
    found = {str(panel.db.setting("base_domain") or "").lower()}
    for row in panel.db.fetchall("SELECT domains FROM certificates"):
        found |= {d[2:] for d in row["domains"] or [] if d.startswith("*.")}
    for row in panel.db.fetchall("SELECT domains FROM sites"):
        for domain in row["domains"] or []:
            parts = domain.removeprefix("*.").split(".")
            found.add(".".join(parts[1:]) if len(parts) > 2 else ".".join(parts))
    return sorted(d for d in found if DOMAIN.match(d))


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
    return {"servers": int(number("quota_servers", 1, 1, MAX_SERVERS)), "memory_mb": int(number("quota_memory", 2048, MIN_MB, 1048576)),
            "cpus": number("quota_cpus", 0, 0, 256) or None, "domains": sorted(domains), "nodes": nodes,
            "pick_node": bool(form.get("quota_pick_node"))}  # fmt: skip


def owned(panel: Any, user_id: int) -> list[dict[str, Any]]:
    return panel.db.fetchall("SELECT * FROM apps WHERE owner_id = ? ORDER BY id", [user_id])


def left(panel: Any, user: dict[str, Any]) -> int:
    quota = user.get("quota") if user.get("scoped") else None
    return max(0, int(quota["servers"]) - len(owned(panel, user["id"]))) if quota else 0


def allowed_nodes(panel: Any, quota: dict[str, Any]) -> list[dict[str, Any]]:
    rows = panel.db.fetchall("SELECT * FROM nodes WHERE status = 'paired' ORDER BY name")
    return [n for n in rows if not quota.get("nodes") or n["id"] in quota["nodes"]]


def offers(panel: Any) -> list[dict[str, Any]]:
    """Gotowe serwery do wyboru: Minecraft i szablony z katalogu."""
    out = []
    minecraft = panel.plugins.app_template("apps-catalog:minecraft")
    if minecraft:
        out.append({"key": minecraft["key"], "name": minecraft["name"], "description": minecraft["description"], "icon": minecraft["icon"], "game": True})
    for tpl in panel.plugins.app_templates():
        out.append({"key": tpl["key"], "name": tpl["name"], "description": tpl["description"], "icon": tpl["icon"], "game": tpl["category"] == "games"})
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


def build(text: str, quota: dict[str, Any], main_port: int, expose: str | None, busy: set[int], trusted: bool) -> tuple[str, str, int, int]:
    """(compose, główna usługa, port hosta, który publikuje Deployra, port do wpisania w grze).
    ValueError, gdy plik chce czegoś spoza listy dozwolonych."""
    if not trusted and "DEPLOYRA_" in text:  # zmienne samego węzła — także przez ${…}
        raise ValueError(t("guest.not_allowed", what="DEPLOYRA_*"))
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        raise ValueError(t("drun.err_no_command")) from None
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

    def free_port(wanted: int, proto: str) -> int:
        """Port z polecenia, a zajęty albo zastrzeżony — losowy wolny. Para TCP i UDP tej samej gry dostaje ten sam numer."""
        port = chosen.get(wanted, wanted)
        while port < 1024 or (port, proto) in taken or port in RESERVED_PORTS:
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
        for host, target, proto in _ports(service.get("ports"), name):
            port = free_port(host, proto)
            if name == main and target == main_port:
                play_port = play_port or port
            if name == main and target == main_port and proto == "tcp" and not host_port:
                host_port = port  # ten port publikuje Deployra
            else:
                ports.append(f"{port}:{target}/{proto}")
        if ports:
            out["ports"] = ports
        out.update(restart="unless-stopped", mem_limit=f"{max(64, quota['memory_mb'] // share)}m", pids_limit=1024, security_opt=["no-new-privileges:true"])
        out.pop("cpus", None)
        if quota.get("cpus"):
            out["cpus"] = round(quota["cpus"] / share, 2)
        clean[str(name)] = out
    result: dict[str, Any] = {"services": clean}
    if names:
        result["volumes"] = {n: {} for n in sorted(names)}
    host_port = host_port or free_port(main_port, "tcp")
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


async def choose_node(panel: Any, quota: dict[str, Any], need_mb: int, wanted: int | None, game: bool) -> dict[str, Any]:
    """Wskazany węzeł (gdy konto może wybierać) albo najluźniejszy (wolny RAM i liczba kontenerów); do gry najpierw widoczne z internetu."""
    nodes = allowed_nodes(panel, quota)
    if wanted and quota.get("pick_node"):
        nodes = [n for n in nodes if n["id"] == wanted]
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
    return found | {a["host_port"] for a in panel.db.fetchall("SELECT host_port FROM apps WHERE node_id = ?", [node["id"]]) if a["host_port"]}


def pick_domain(panel: Any, quota: dict[str, Any], label: str, zone: str) -> str | None:
    """`nazwa` + domena z przydziału; zajętej przez inną aplikację, host proxy albo panel nie oddajemy."""
    label, zone = label.strip().lower(), zone.strip().lower()
    if not label or not zone:
        return None
    if zone not in quota["domains"]:
        raise ValueError(t("guest.bad_domain", domain=zone))
    if not LABEL.match(label):
        raise ValueError(t("guest.bad_label"))
    domain = f"{label}.{zone}"
    used = {str(panel.db.setting("panel_domain") or "").lower()}
    for table in ("sites", "apps"):
        for row in panel.db.fetchall(f"SELECT domains FROM {table}"):
            used |= {str(d).lower() for d in row["domains"] or []}
    used |= {str(r["play_address"]).split(":")[0] for r in panel.db.fetchall("SELECT play_address FROM apps WHERE play_address IS NOT NULL")}
    used |= {r["domain"] for r in panel.db.fetchall("SELECT domain FROM dns_records")}
    if domain in used:
        raise ValueError(t("guest.domain_taken", domain=domain))
    return domain


# --- utworzenie ------------------------------------------------------------------------------------


def _slug(panel: Any, name: str) -> str:
    base = docker_run._slug(name)[:30].strip("-") or "serwer"
    slug, n = base, 1
    while panel.db.get("apps", slug, key="slug"):
        n += 1
        slug = f"{base}-{n}"
    return slug


async def create(panel: Any, user: dict[str, Any], form: Any, panel_url: str) -> tuple[int, Job]:
    """Nowy serwer gościa: (id przypisania, zadanie wdrożenia). ValueError z powodem, gdy coś wykracza poza przydział."""
    quota = user.get("quota")
    if not user.get("scoped") or not quota:
        raise ValueError(t("guest.no_quota"))
    name = str(form.get("name") or "").strip()[:60]
    if not name:
        raise ValueError(t("guest.no_name"))
    key = str(form.get("template") or "")
    game, trusted = bool(form.get("game")), key != "docker"
    if trusted:
        offer = next((o for o in offers(panel) if o["key"] == key), None)
        prefill = panel.plugins.app_template(key) if offer else None
        if not prefill:
            raise ValueError(t("msg.no_template"))
        game, source = offer["game"], from_template(prefill)
    else:
        source = docker_run.parse(str(form.get("command") or ""), compose=True)
    port = int(source["container_port"] or 0) or int(str(form.get("port") or "").strip() or 0 if str(form.get("port") or "0").strip().isdigit() else 0)
    if not 0 < port < 65536:
        raise ValueError(t("drun.note_no_port"))
    domain = pick_domain(panel, quota, str(form.get("label") or ""), str(form.get("zone") or ""))
    env, scopes = envfile.parse(source.get("env") or "")
    if not trusted:
        check_env(env)
    if "MEMORY" in env and key.endswith(":minecraft"):  # pamięć Javy musi się zmieścić w limicie kontenera
        env["MEMORY"] = f"{max(512, int(quota['memory_mb'] * 0.75))}M"

    async with LOCK:
        if left(panel, user) < 1:
            raise ValueError(t("guest.limit", count=quota["servers"]))
        wanted = int(form.get("node_id") or 0) if str(form.get("node_id") or "0").isdigit() else 0
        node = await choose_node(panel, quota, quota["memory_mb"], wanted, game)
        text, service, host_port, play_port = build(source["source"]["compose"], quota, port, source["source"].get("expose_service") or None,
                                            await busy_ports(panel, node), trusted)  # fmt: skip
        slug = _slug(panel, name)
        spec = AppSpec(slug=slug, source=AppSource(kind="compose", compose=text, expose_service=service), container_port=port, host_port=host_port,
                       env=env, env_scopes=scopes, domains=[domain] if domain and not game else [])  # fmt: skip
        options = {"https": True, "force_ssl": True, "dns": bool(panel.db.setting("cloudflare_token"))}
        app_id = deploy.create_app_row(panel, name, node["id"], spec, options)
        panel.db.update("apps", app_id, owner_id=user["id"], ram_cap_mb=quota["memory_mb"])
        grant_id = access.add(panel, user["id"], "app", "".join(access.ALL), app_id=app_id)
    if spec.env.get("DEPLOYRA_PAIR_CODE") == "auto":
        from . import minecraft

        _, code = minecraft.create(panel, name, app_id)
        spec.env.update(DEPLOYRA_PAIR_CODE=code, DEPLOYRA_PANEL_URL=panel_url)
        panel.db.update("apps", app_id, spec=deploy.store(panel, spec, options))
    job = panel.jobs.start("deploy", f"Deploy {slug}", lambda job: _deploy(panel, job, app_id, play_port if game else None, domain, port == 25565))
    panel.db.update("apps", app_id, last_job=job.id)
    panel.notify(t("guest.notify", user=user["email"], name=name, node=node["name"]))
    return grant_id, job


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
    domain = next((r["domain"] for r in records if not r["domain"].startswith("_")), None)
    port = app["play_address"].rpartition(":")[2]
    await dns.remove_records(panel, -app_id)
    await set_play_address(panel, job, app_id, int(port) if port.isdigit() else app["host_port"], domain, any(r["domain"].startswith("_minecraft") for r in records))


async def set_play_address(panel: Any, job: Job, app_id: int, port: int, domain: str | None, minecraft: bool) -> None:
    """Adres do wpisania w grze. Domena prowadzi wprost do węzła (gry nie przechodzą przez host proxy), a w Minecrafcie SRV ukrywa port."""
    node = panel.node(panel.db.get("apps", app_id)["node_id"])
    host = public_host(node)
    address = f"{host or node['name']}:{port}"
    if not host:
        job.log(t("guest.not_public", node=node["name"]))
    cf = dns.client(panel) if domain and host else None
    if cf:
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
