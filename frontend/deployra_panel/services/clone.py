"""Klon aplikacji: druga, niezależna kopia obok oryginału albo na innym węźle.

Klon ma tę samą specyfikację (obraz, środowisko, Git, plik compose, zmienne i sekrety), ale własną nazwę, port, wolumeny
i folder danych. Nie dostaje domeny oryginału, jego webhooka, zadań cyklicznych, kopii zapasowych, przypisanych osób ani
wpisów w Banku danych. Dane kopiuje ta sama paczka, co przy przenosinach (`migrate`): oryginał stoi tylko na czas pakowania,
a po każdym błędzie działa dalej i po klonie nic nie zostaje.
"""

from __future__ import annotations

import asyncio
import re
import shutil
from dataclasses import dataclass, field
from typing import Any

import httpx

from deployra_common.client import RemoteError
from deployra_common.jobs import Job, JobFailed
from deployra_common.schemas import AppSpec

from ..i18n import t
from . import access, app_vpn, clone_compose, deploy, disk_care, env_groups, git_deploy, guest, migrate, node_join, projects, relay, resources

SINCE = (5, 2, 0)  # węzeł: paczka pod nową nazwą, oryginał rusza zaraz po spakowaniu
VERSION = ".".join(map(str, SINCE))
GB = 1024**3
ERRORS = (JobFailed, RemoteError, httpx.HTTPError, OSError, LookupError, ValueError)


@dataclass
class Order:
    """Co ma zrobić zadanie klonowania."""

    source_id: int
    copy: bool  # czy pliki albo wolumeny jadą paczką
    data: bool
    stop: bool
    start: bool
    volumes: dict[str, str] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    play: tuple[int, str | None, bool] | None = None  # gra: (port, domena, Minecraft)


# --- co da się sklonować -----------------------------------------------------------------------------


def carries(spec: AppSpec) -> str:
    """`files`: bez plików nie ma aplikacji (strona, aplikacja z plików); `data`: są dane, które można pominąć; `none`: nie ma czego kopiować."""
    kind = spec.source.kind
    if kind == "static" or (kind == "runtime" and not spec.source.git_url):
        return "files"
    if kind in ("compose", "runtime") or (spec.volumes and not spec.source.git_static_dir):
        return "data"
    return "none"


def _volume_name(name: str, old: str, new: str) -> str:
    """`blog-dane` → `blog-2-dane`; nazwa bez identyfikatora aplikacji dostaje go na początku."""
    swapped = re.sub(rf"(?<![A-Za-z0-9]){re.escape(old)}(?![A-Za-z0-9])", new, name, count=1)
    return swapped if swapped != name else f"{new}-{name}"


def swap(text: str, pairs: list[tuple[str, str]]) -> str:
    """Zamienia całe nazwy (domeny, `app-…`), nie fragmenty innych nazw. Domena w adresie e-mail zostaje."""
    for old, new in pairs:
        mail = "@" if "." in old else ""  # `…@app-blog:5432` w adresie bazy to już nazwa kontenera
        text = re.sub(rf"(?<![\w.{mail}-]){re.escape(old)}(?![\w-]|\.\w)", lambda _, new=new: new, text)
    return text


def _env(panel: Any, app: dict, spec: AppSpec) -> dict[str, str]:
    return env_groups.effective(panel, app["id"], spec).env


def _friends(panel: Any, app: dict, texts: list[str]) -> list[str]:
    """Inne aplikacje, z których korzysta oryginał (np. baza): klon połączy się z tymi samymi."""
    found = set(re.findall(r"(?<![\w.-])app-([a-z0-9][a-z0-9-]*)", "\n".join(texts)))
    return [a["name"] for a in panel.db.fetchall("SELECT slug, name FROM apps ORDER BY name") if a["slug"] in found and a["slug"] != app["slug"]]


def _mount_notes(spec: AppSpec) -> clone_compose.Result:
    out = clone_compose.Result("")
    for volume in spec.volumes:
        if volume.source.startswith("/"):
            clone_compose.host_path(volume.source, volume.read_only, out)
    return out


def _unlisted(app: dict, spec: AppSpec, containers: list[dict]) -> list[str]:
    known = {v.source for v in spec.volumes}
    own = next((c for c in containers if c.get("name") == f"app-{app['slug']}"), None) if spec.source.kind != "compose" else None
    return [str(m.get("destination")) for m in (own or {}).get("mounts") or [] if m.get("type") == "volume" and m.get("name") and m["name"] not in known]


async def _list(client: Any, path: str) -> list[dict]:
    found = await client.get(path)
    return [item for item in found if isinstance(item, dict)] if isinstance(found, list) else []


async def app_size(client: Any, slug: str, timeout: float = 120.0) -> int | None:
    """Ile zajmują dane aplikacji; None = węzeł nie policzył (starszy, zajęty)."""
    try:
        found = await client.get("/api/disk/apps", timeout=timeout)
        return int(found["apps"][slug]) if slug in found["apps"] else None
    except (RemoteError, httpx.HTTPError, OSError, KeyError, TypeError, ValueError):
        return None


async def overview(panel: Any, app: dict) -> dict[str, Any]:
    """Dane do okna: co się skopiuje, czego się nie da i na co uważać."""
    spec, options = deploy.load(panel, app)
    env, mode = _env(panel, app, spec), carries(spec)
    notes, blocked, here_only, files = [], [], [], []
    if spec.source.kind == "compose":
        try:
            busy = clone_compose.host_ports(spec.source.compose or "", env)
            here = clone_compose.rewrite(spec.source.compose or "", env, "klon", clone_compose.Ports(busy), True)
            other = clone_compose.rewrite(spec.source.compose or "", env, "klon", clone_compose.Ports(set()), False)
            notes, blocked, files = list(here.notes), other.problems, here.files
            here_only = [p for p in here.problems if p not in other.problems]
            if busy:
                notes.append(t("clone.note.ports", ports=", ".join(map(str, sorted(busy)))))
        except ValueError as exc:
            blocked = [str(exc)]
    else:
        mounts = _mount_notes(spec)
        notes, blocked = mounts.notes, mounts.problems
    if friends := _friends(panel, app, [*env.values(), spec.source.compose or ""]):
        notes.append(t("clone.note.friends", apps=", ".join(friends)))
    vpn = app_vpn.settings(options) if app_vpn.enabled(options) else {}
    if vpn.get("mode") == "file":
        notes.append(t("clone.note.vpn_file"))
    source, size = panel.node(app["node_id"]), None
    if source and source["status"] == "paired" and mode != "none":
        client = panel.node_client(source)
        size, containers = await asyncio.gather(app_size(client, app["slug"], 8.0), _quiet_list(client, "/api/containers"))
        notes += [t("clone.note.unlisted", path=path) for path in _unlisted(app, spec, containers)]
    nodes = [n for n in panel.db.fetchall("SELECT * FROM nodes WHERE status = 'paired' ORDER BY name") if n["id"] == app["node_id"] or spec.endpoint == "local"]
    return {"spec": spec, "mode": mode, "notes": notes, "blocked": blocked, "here_only": here_only, "files": files, "size": size, "nodes": nodes,
            "old": [n["id"] for n in nodes if not deploy.node_since(n, SINCE)], "vpn_file": vpn.get("mode") == "file",
            "game": bool(app.get("play_address")), "address": bool(app.get("play_address") or (spec.container_port and not spec.background)),
            "has_env": bool(env)}  # fmt: skip


async def _quiet_list(client: Any, path: str) -> list[dict]:
    try:
        return await _list(client, path)
    except (RemoteError, httpx.HTTPError, OSError):
        return []


# --- plan i nowa aplikacja ------------------------------------------------------------------------------


def _new_domains(panel: Any, text: str) -> list[str]:
    from deployra_common.schemas import check_domain

    from .own_domain import _taken

    domains = list(dict.fromkeys(check_domain(d) for d in re.split(r"[\s,]+", text.strip()) if d))
    if busy := next((d for d in domains if d in _taken(panel, None)), None):
        raise ValueError(t("guest.domain_taken", domain=busy))
    return domains


async def busy_ports(panel: Any, node: dict) -> set[int]:
    """Porty zajęte teraz i te, które zajmą zatrzymane stacki, gdy ktoś je włączy."""
    busy = await guest.busy_ports(panel, node)
    for row in panel.db.fetchall("SELECT * FROM apps WHERE node_id = ? AND kind = 'compose'", [node["id"]]):
        try:
            spec, _ = deploy.load(panel, row)
            busy |= clone_compose.host_ports(spec.source.compose or "", _env(panel, row, spec))
        except (ValueError, KeyError, TypeError):  # uszkodzona specyfikacja cudzej aplikacji nie blokuje klona
            continue
    return busy


def _owner(panel: Any, app: dict, node: dict) -> dict | None:
    """Właściciel konta z przydziałem; klon zostaje na jego koncie i musi zmieścić się w jego limitach."""
    user = panel.db.get("users", app["owner_id"]) if app.get("owner_id") else None
    quota = user.get("quota") if user and user.get("scoped") else None
    if not quota:
        return user
    if not guest.can_create(panel, user):
        raise ValueError(t("guest.limit", count=quota["servers"]))
    disk_care.check_room(panel, user)
    if node["id"] not in {n["id"] for n in guest.allowed_nodes(panel, quota)}:
        raise ValueError(t("clone.err.owner_node", node=node["name"]))
    return user


async def _names(panel: Any, app: dict, spec: AppSpec, name: str, client: Any, owner: dict | None) -> tuple[str, dict[str, str]]:
    """Wolny identyfikator na panelu i na węźle (kontenery, stacki, wolumeny) oraz nazwy wolumenów klona."""
    ep = f"?ep={spec.endpoint}"
    containers, stacks, volumes = await asyncio.gather(*(_list(client, f"/api/{what}{ep}") for what in ("containers", "stacks", "volumes")))
    used = {str(c.get("name") or "").lower().replace("_", "-") for c in containers} | {str(c.get("stack") or "") for c in containers}
    used |= {str(s.get("name") or "") for s in stacks}
    taken = {str(v.get("name") or "") for v in volumes}
    from ..routes.apps import slugify

    tail = f"-u{owner['id']}" if owner and spec.network else ""
    base = f"{slugify(name)[: 34 - len(tail)].strip('-') or 'app'}{tail}"
    for n in range(1, 200):
        slug = base if n == 1 else f"{base}-{n}"
        if slug in used or f"app-{slug}" in used or panel.db.get("apps", slug, key="slug"):
            continue
        names = {v.source: _volume_name(v.source, app["slug"], slug) for v in spec.volumes if not v.source.startswith("/")}
        if taken.intersection(names.values()) or (spec.source.kind == "compose" and any(v.startswith(f"{slug}_") for v in taken)):
            continue
        return slug, names
    raise ValueError(t("msg.app_exists", slug=base))


async def _vpn(panel: Any, options: dict, name: str, start: bool) -> dict:
    """Klon nie może użyć klucza oryginału (dwa tunele z jednym kluczem zrywają sobie połączenie) ani wyjść po cichu zwykłym łączem."""
    current = app_vpn.settings(options)
    if not app_vpn.enabled(options):
        return {}
    client = panel.db.get("wg_clients", current["client_id"]) if current.get("mode") == "server" and current.get("client_id") else None
    if client:
        return {"vpn": {"on": True, "mode": "server", "client_id": await app_vpn._new_client(panel, client["server_id"], name)}}
    if start:
        raise ValueError(t("clone.err.vpn_file"))
    return {"vpn": {"on": True, "mode": "server", "client_id": None}}  # do czasu wgrania nowego pliku wdrożenie się nie uda


async def create(panel: Any, app: dict, node: dict, name: str, domains: str = "", data: bool = True, stop: bool = True, start: bool = True,
                 panel_url: str = "") -> tuple[int, Order]:  # fmt: skip
    """Sprawdza wszystko, co da się sprawdzić przed startem, i zapisuje nową aplikację. ValueError z powodem, gdy się nie da."""
    spec, options = deploy.load(panel, app)
    source, mode = panel.node(app["node_id"]), carries(spec)
    same = node["id"] == app["node_id"]
    if app.get("preview_of"):
        raise ValueError(t("clone.err.preview"))
    if not same and spec.endpoint != "local":
        raise ValueError(t("clone.err.ct_node"))
    data = data and mode != "none"
    copy = mode == "files" or data
    if copy:
        if spec.endpoint != "local":
            raise ValueError(t("clone.err.ct_data"))
        if not source or source["status"] != "paired":
            raise ValueError(t("move.source_down"))
        if old := next((n for n in (source, node) if not deploy.node_since(n, SINCE)), None):
            raise ValueError(t("clone.err.old_node", node=old["name"], version=VERSION))
    game = bool(app.get("play_address"))
    wanted = _new_domains(panel, domains) if spec.container_port and not spec.background else []
    if deploy.static_kind(spec) and spec.domains and not wanted:
        raise ValueError(t("guest.static_needs_domain"))
    client = panel.node_client(node)
    if spec.source.kind == "image" and spec.endpoint == "local" and source and source["status"] == "paired":
        foreign = await deploy.foreign_container(panel.node_client(source), app)
        if foreign:  # działa w kontenerze spoza Deployry, więc jego wolumenów i ustawień nie ma w specyfikacji
            raise ValueError(t("clone.err.foreign", name=foreign["name"]))
    if start and (problem := await resources.capacity_problem(panel, node, spec.memory_mb)):
        raise ValueError(problem)

    async with guest.LOCK:  # policzenie aplikacji konta, wybór nazwy i portów oraz zapis muszą iść razem
        owner = _owner(panel, app, node)
        try:
            slug, volumes = await _names(panel, app, spec, name, client, owner)
        except (RemoteError, httpx.HTTPError, OSError):
            raise ValueError(t("msg.node_not_responding")) from None
        env = _env(panel, app, spec)
        busy = await busy_ports(panel, node) if spec.endpoint == "local" else set()
        if same and spec.source.kind == "compose":
            busy |= clone_compose.host_ports(spec.source.compose or "", env)
        ports = clone_compose.Ports(busy, node_join.free_for_apps(node) if spec.endpoint == "local" else None, same)
        # własny port tylko wtedy, gdy oryginał ma go na stałe; strona pod domeną dostaje wolny z puli węzła
        fixed = spec.host_port if spec.endpoint == "local" and not spec.internal and not spec.background else None
        host_port = ports.pick(fixed) if fixed else None

        pairs = [(f"app-{app['slug']}", f"app-{slug}")] + [(old, wanted[min(i, len(wanted) - 1)]) for i, old in enumerate(app["domains"] or []) if wanted]
        order = Order(app["id"], copy, data, stop and data and not deploy.static_kind(spec), start, volumes)
        values = {**spec.model_dump(), "slug": slug, "host_port": host_port, "domains": [] if game else wanted, "vpn": None,
                  "env": {k: swap(v, pairs) for k, v in spec.env.items()}, "internal": spec.internal and not wanted,
                  "volumes": [{**v.model_dump(), "source": volumes.get(v.source, v.source)} for v in spec.volumes]}  # fmt: skip
        if spec.source.kind == "compose":
            result = clone_compose.rewrite(swap(spec.source.compose or "", pairs), {**env, **values["env"]}, slug, ports, same)
            if result.files and not data:
                raise ValueError(t("clone.err.needs_files", files=", ".join(result.files[:5])))
            values["source"]["compose"], order.volumes = result.text, result.volumes
        else:
            result = _mount_notes(spec)
        if result.problems:
            raise ValueError("\n".join(result.problems))
        order.notes = result.notes + [t("clone.note.port_moved", old=old, new=new) for old, new in ports.moved]
        if (app["domains"] or []) and not wanted:
            left = sorted(k for k, v in values["env"].items() if any(d in v for d in app["domains"]))
            if left:
                order.notes.append(t("clone.note.old_domain", names=", ".join(left)))
        fresh = AppSpec.model_validate(values)
        had = bool(app["domains"])
        exposure = {"https": bool(options.get("https")) if had else True, "force_ssl": bool(options.get("force_ssl")) if had else True,
                    "dns": (bool(options.get("dns")) if had else True) and bool(panel.db.setting("cloudflare_token"))}  # fmt: skip
        settings = {**exposure, "clone_of": app["id"], **await _vpn(panel, options, name, start)}
        try:
            app_id = deploy.create_app_row(panel, name, node["id"], fresh, settings)
        except ValueError:
            await app_vpn.forget_app(panel, settings)
            raise
        panel.db.update("apps", app_id, status="deploying", owner_id=app.get("owner_id"), ram_cap_mb=app.get("ram_cap_mb"), build_on=app.get("build_on"),
                        icon=app["icon"] if str(app.get("icon") or "").startswith("url:") else None)  # fmt: skip
    env_groups.set_attached(panel, app_id, env_groups.attached_ids(panel, app["id"]))
    projects.follow(panel, app["id"], app_id)
    if git_deploy.has_repo(fresh):  # to samo konto Git, ale bez automatycznego wdrażania i bez webhooka w repozytorium
        git_deploy.update(panel, app_id, account=git_deploy.settings(app)["account"], auto=False, previews=False)
    if owner and (row := panel.db.fetchone("SELECT perms FROM grants WHERE user_id = ? AND kind = 'app' AND app_id = ?", [owner["id"], app["id"]])):
        access.add(panel, owner["id"], "app", row["perms"], app_id=app_id)
    if "DEPLOYRA_PAIR_CODE" in fresh.env:  # serwer Minecraft paruje się z panelem jako osobny serwer
        from . import minecraft

        _, code = minecraft.create(panel, name, app_id)
        fresh.env.update(DEPLOYRA_PAIR_CODE=code, **({"DEPLOYRA_PANEL_URL": panel_url} if panel_url else {}))
        panel.db.update("apps", app_id, spec=deploy.store(panel, fresh, settings))
    if game:
        old_port = app["play_address"].rpartition(":")[2]
        port = ports.chosen.get(int(old_port)) if old_port.isdigit() else None
        if port or host_port:
            order.play = (port or host_port, wanted[0] if wanted else None, spec.container_port == 25565)  # type: ignore[assignment]
    return app_id, order


# --- zadanie ---------------------------------------------------------------------------------------------


async def run(panel: Any, job: Job, app_id: int, order: Order) -> dict[str, Any]:
    app, clone = panel.db.get("apps", order.source_id), panel.db.get("apps", app_id)
    if not app or not clone:
        raise JobFailed(t("msg.no_app"))
    target = panel.node(clone["node_id"])
    job.log(t("clone.start", app=app["name"], name=clone["name"], node=(target or {}).get("name") or "?"))
    for note in order.notes:
        job.log(f"⚠ {note}")
    if order.copy:
        try:
            await _copy(panel, job, app, clone, order)
        except ERRORS as exc:
            reason = getattr(exc, "detail", None) or str(exc) or type(exc).__name__
            await _discard(panel, job, app_id)
            panel.db.update("apps", app["id"], last_job=job.id)  # strony klona już nie ma, więc powód zostaje na stronie oryginału
            raise JobFailed(t("clone.failed", error=reason)) from exc
    panel.db.update("apps", app_id, status="new")  # od tej chwili zwykłe pierwsze wdrożenie
    if order.play:
        await guest.set_play_address(panel, job, app_id, *order.play)
    if not order.start:
        job.log(t("clone.ready"))
        return {"app_id": app_id}
    return {"app_id": app_id, **await deploy.run(panel, job, app_id)}


async def _discard(panel: Any, job: Job, app_id: int) -> None:
    """Klon bez danych nie może zostać: ktoś kliknąłby „Wdróż ponownie” i dostał pustą aplikację."""
    panel.db.execute("DELETE FROM minecraft_servers WHERE app_id = ?", [app_id])
    try:
        await deploy.remove(panel, job, app_id, delete_data=True)
    except ERRORS as exc:
        job.log(t("deploy.node_error_removing", error=exc))
        access.forget_app(panel, app_id)
        env_groups.forget_app(panel, app_id)
        projects.forget(panel, projects.APP, app_id)
        panel.db.delete("apps", app_id)


async def _check_disk(panel: Any, node: dict, need: int) -> None:
    host = (await resources.current(panel, node, max_age=30) or {}).get("host") or {}
    if not host.get("disk_total"):
        return  # nie wiemy; węzeł i tak sprawdzi miejsce przed rozpakowaniem
    free = int(host["disk_total"] - (host.get("disk_used") or 0))
    if free < need:
        raise JobFailed(t("clone.err.disk", node=node["name"], free=migrate._human(free), need=migrate._human(need)))


async def _copy(panel: Any, job: Job, app: dict, clone: dict, order: Order) -> None:
    source, target = panel.node(app["node_id"]), panel.node(clone["node_id"])
    src, dst = panel.node_client(source), panel.node_client(target)
    spec, _ = deploy.load(panel, app)
    same = source["id"] == target["id"]
    size = await app_size(src, app["slug"]) or 0
    if size:
        job.log(t("clone.size", size=migrate._human(size)))
    # na czas pracy leżą obok siebie: spakowane dane, ich paczka i (na celu) rozpakowana kopia
    await _check_disk(panel, source, size * (3 if same else 2) + GB)
    if not same:
        await _check_disk(panel, target, size * 3 + GB)

    quiet = order.stop and app["status"] == "running"
    if quiet:  # przerwa jest zamierzona: bez alarmu o niedziałającej stronie i bez wdrażania w trakcie kopiowania
        job.log(t("clone.stopping", app=app["name"]))
        panel.db.update("apps", app["id"], status="deploying", last_job=job.id)
    try:
        body = {"spec": spec.model_dump(mode="json"), "stop": order.stop, "resume": True, "data": order.data}
        exported = (await relay.start_and_follow(src, f"/api/apps/{app['slug']}/export", body, job, "  "))["result"]
    finally:
        if quiet:
            panel.db.execute("UPDATE apps SET status = ?, last_job = ? WHERE id = ? AND status = 'deploying'", [app["status"], app["last_job"], app["id"]])
    if quiet:
        job.log(t("clone.resumed", app=app["name"]))

    transfer = exported["transfer"]
    if not same:
        folder = panel.config.data_dir / "uploads"
        folder.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(folder).free < int(exported.get("size") or 0) + GB // 4:
            await src.delete(f"/api/transfers/{transfer}")
            raise JobFailed(t("clone.err.panel_disk"))
        transfer = await migrate._carry(src, dst, transfer, folder, job)
    body = {"transfer": transfer, "source": app["slug"], "volumes": order.volumes}
    await relay.start_and_follow(dst, f"/api/apps/{clone['slug']}/import", body, job, "  ")
    job.log(t("clone.copied"))
