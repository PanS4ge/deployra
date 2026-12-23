"""Przenoszenie aplikacji między węzłami: paczka z plikami, stackiem compose, wolumenami i kontami SFTP.

Paczka to zwykły tar w `/srv/deployra/transfer/<id>.tar`, który panel pobiera ze starego węzła
i wysyła na nowy. Wolumeny pakuje i rozpakowuje jednorazowy kontener (`alpine` + tar), bo backend
nie widzi /var/lib/docker — katalog transferu ma tę samą ścieżkę na hoście i w kontenerze backendu.
Ścieżki hosta montowane w aplikacji (np. /mnt/media) nie są przenoszone — trafiają do logu.

Tą samą paczką robi się klon aplikacji (`import_copy`): dane trafiają pod nową nazwę i do nowych wolumenów, a oryginał
rusza z powrotem zaraz po spakowaniu (`resume`).
"""

from __future__ import annotations

import json
import re
import secrets
import shutil
import tarfile
import time
from pathlib import Path
from typing import Any

from deployra_common.i18n import tr
from deployra_common.jobs import Job, JobFailed
from deployra_common.runtimes import KEEP_DIRS
from deployra_common.schemas import AppSpec, check_slug

from . import apps, compose, docker_svc, runtime, static_sites, vpn
from .vitals import format_bytes

HELPER_IMAGE = "alpine:3.20"
SKIP_FILES = (".deployra", "node_modules")  # odbudowywane przy wdrożeniu na nowym węźle
_ID = re.compile(r"^[0-9a-f]{16}$")
_VOLUME = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,254}$")
_ANONYMOUS = re.compile(r"^[0-9a-f]{64}$")
_PROJECT, _KEY = "com.docker.compose.project", "com.docker.compose.volume"
_PAIRED = "plugins/DeployraBridge/config.yml"  # sekret parowania serwera Minecraft: kopia z nim podszywałaby się pod oryginał


def transfer_dir(cfg: Any) -> Path:
    return cfg.srv_dir / "transfer"


def bundle_path(cfg: Any, transfer_id: str) -> Path:
    if not _ID.match(transfer_id):
        raise ValueError(tr("node.transfer.bad_id"))
    return transfer_dir(cfg) / f"{transfer_id}.tar"


def new_id() -> str:
    return secrets.token_hex(8)


def _helper(ctx: Any, job: Job, binds: dict[str, dict[str, str]], command: list[str]) -> None:
    client = ctx.docker
    runtime.ensure_image(client, job, HELPER_IMAGE)
    host_config = client.api.create_host_config(binds=binds, network_mode="none")
    cid = client.api.create_container(HELPER_IMAGE, command=command, labels={docker_svc.SYSTEM_LABEL: "transfer"},
                                      host_config=host_config)["Id"]  # fmt: skip
    try:
        client.api.start(cid)
        code = client.api.wait(cid, timeout=6 * 3600).get("StatusCode", 1)
        if code != 0:
            logs = client.api.logs(cid, tail=20)
            text = logs.decode(errors="replace") if isinstance(logs, bytes) else str(logs)
            raise JobFailed(tr("node.transfer.helper_failed", code=code, logs=text.strip()))
    finally:
        client.api.remove_container(cid, force=True)


def _tar_dir(source: Path, target: Path, skip: tuple[str, ...] = ()) -> None:
    def keep(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
        parts = info.name.split("/")
        return None if len(parts) > 1 and parts[1] in skip else info

    with tarfile.open(target, "w:gz") as tar:
        tar.add(source, arcname=".", filter=keep)


def _app_data(member: tarfile.TarInfo, path: str) -> tarfile.TarInfo | None:
    """Filtr „data”, ale z właścicielem i uprawnieniami: aplikacja działająca jako np. uid 1000 ma dalej móc pisać w swoich
    plikach, a PostgreSQL nie ruszy, gdy jego folder nie ma `0700`. Setuid znika, setgid zostaje tylko na folderach."""
    safe = tarfile.data_filter(member, path)
    return safe.replace(uid=member.uid, gid=member.gid, mode=member.mode & (0o3777 if member.isdir() else 0o1777), deep=False)


def _untar(archive: Path, target: Path) -> None:
    """Paczka z drugiego węzła: manifest i archiwa, które czyta tylko sam węzeł."""
    with tarfile.open(archive) as tar:
        tar.extractall(target, filter="data")


def _untar_app(archive: Path, target: Path) -> None:
    """Folder aplikacji albo stacka z paczki."""
    with tarfile.open(archive) as tar:
        tar.extractall(target, filter=_app_data)


def _set_aside(path: Path, job: Job, quiet: bool = False) -> Path | None:
    """Coś już tu leży (np. stara kopia po wcześniejszych przenosinach) — odkładamy zamiast nadpisywać."""
    if not path.exists():
        return None
    backup = path.with_name(f".bak-{path.name}-{int(time.time())}")
    path.rename(backup)
    if not quiet:
        job.log(tr("node.transfer.set_aside", path=str(path), backup=backup.name))
    return backup


def app_volumes(ctx: Any, slug: str, spec: AppSpec) -> tuple[list[dict[str, Any]], list[str]]:
    """(wolumeny Dockera do przeniesienia, pominięte ścieżki hosta)."""
    if spec.source.kind == "compose":
        found = ctx.docker.api.volumes(filters={"label": f"com.docker.compose.project={slug}"}).get("Volumes") or []
        volumes = {v["Name"]: v.get("Labels") or {} for v in found}
        # stack zamieniony na aplikację może używać też wolumenów spoza projektu (utworzonych ręcznie, anonimowych)
        for c in ctx.docker.api.containers(all=True, filters={"label": f"com.docker.compose.project={slug}"}):
            for mount in (c.get("Mounts") or []) if (c.get("Labels") or {}).get("com.docker.compose.project") == slug else []:
                if mount.get("Type") == "volume" and mount.get("Name"):
                    volumes.setdefault(mount["Name"], {})
        return [{"name": name, "labels": labels} for name, labels in volumes.items()], []
    named = [v.source for v in spec.volumes if not v.source.startswith("/")]
    skipped = [v.source for v in spec.volumes if v.source.startswith("/")]
    return [{"name": name, "labels": {}} for name in dict.fromkeys(named)], skipped


def _unlisted(ctx: Any, slug: str, spec: AppSpec) -> list[str]:
    """Wolumeny kontenera spoza ustawień aplikacji (np. anonimowy z obrazu) — nie ma ich w paczce, więc trzeba o nich powiedzieć."""
    existing = docker_svc.find_container(ctx.docker, apps.container_name(slug)) if spec.source.kind != "compose" else None
    known = {v.source for v in spec.volumes}
    mounts = (ctx.docker.api.inspect_container(existing["Id"]).get("Mounts") or []) if existing else []
    return [f"{m['Name'][:20]} ({m.get('Destination')})" for m in mounts if m.get("Type") == "volume" and m.get("Name") and m["Name"] not in known]


def _active(ctx: Any, slug: str, kind: str) -> bool:
    if kind != "compose":
        return (docker_svc.find_container(ctx.docker, apps.container_name(slug)) or {}).get("State") == "running"
    found = ctx.docker.api.containers(filters={"label": f"{_PROJECT}={slug}"})
    return any((c.get("Labels") or {}).get(_PROJECT) == slug and c.get("State") == "running" for c in found)


def set_running(ctx: Any, job: Job, slug: str, kind: str, running: bool) -> None:
    """Zatrzymanie aplikacji na czas pakowania (spójne dane) i ponowne uruchomienie, gdy coś pójdzie nie tak."""
    check_slug(slug)
    if kind == "compose":
        root = compose.stacks_root(ctx.config.stacks_dir, "local")
        if (root / slug / compose.COMPOSE_FILE).exists():
            compose.action(job, root, slug, "start" if running else "stop")
        return
    existing = docker_svc.find_container(ctx.docker, apps.container_name(slug))
    tunnel = docker_svc.find_container(ctx.docker, vpn.container_name(slug)) if existing else None
    if tunnel and running:  # aplikacja korzysta z jego sieci, więc tunel wstaje pierwszy
        ctx.docker.api.start(tunnel["Id"])
        vpn.armed(ctx.docker, tunnel["Id"])
    if existing:
        (ctx.docker.api.start if running else ctx.docker.api.stop)(existing["Id"])
        if tunnel and not running:  # po przeniesieniu ten sam klucz działa na nowym węźle — dwa tunele by się przerywały
            ctx.docker.api.stop(tunnel["Id"])
        job.log(tr("node.transfer.started" if running else "node.transfer.stopped", name=apps.container_name(slug)))


def export(ctx: Any, job: Job, slug: str, spec: AppSpec, stop: bool, resume: bool = False, data: bool = True) -> dict[str, Any]:
    """`resume`: aplikacja rusza z powrotem zaraz po spakowaniu (klon), a nie zostaje zatrzymana (przenosiny).
    `data=False`: same pliki aplikacji, bez wolumenów i folderu `data`."""
    cfg, kind = ctx.config, spec.source.kind
    check_slug(slug)
    transfer_id = new_id()
    root = transfer_dir(cfg)
    work = root / f".out-{transfer_id}"
    (work / "volumes").mkdir(parents=True)
    stopped = False
    try:
        if stop and kind != "static" and not (resume and not _active(ctx, slug, kind)):  # wyłączonej nie ma po co włączać
            set_running(ctx, job, slug, kind, False)
            stopped = True
        manifest: dict[str, Any] = {"version": 1, "slug": slug, "kind": kind, "files": False, "stack": False, "volumes": [], "sftp": {}}
        site = static_sites.site_dir(cfg.sites_dir, slug)
        if (kind in ("static", "runtime") or (kind == "git" and spec.source.git_static_dir)) and site.is_dir():
            job.log(tr("node.transfer.packing_files"))
            _tar_dir(site, work / "files.tar.gz", (*SKIP_FILES, *(() if data else KEEP_DIRS)) if kind == "runtime" else ())
            manifest["files"] = True
        stack = compose.stacks_root(cfg.stacks_dir, "local") / slug
        if kind == "compose" and stack.is_dir():
            _tar_dir(stack, work / "stack.tar.gz")
            manifest["stack"] = True
        volumes, skipped = app_volumes(ctx, slug, spec) if data else ([], [])
        for volume in volumes:
            job.log(tr("node.transfer.packing_volume", name=volume["name"]))
            _helper(ctx, job, {volume["name"]: {"bind": "/v", "mode": "ro"}, str(work / "volumes"): {"bind": "/out", "mode": "rw"}},
                    ["tar", "czf", f"/out/{volume['name']}.tar.gz", "-C", "/v", "."])  # fmt: skip
            manifest["volumes"].append(volume)
        for path in skipped:
            job.log(tr("node.transfer.skipped_bind", path=path))
        if resume:
            for name in _unlisted(ctx, slug, spec) if data else []:
                job.log(tr("node.transfer.unlisted", name=name))
            if stopped:  # przerwa trwa tylko tyle, co pakowanie
                set_running(ctx, job, slug, kind, True)
                stopped = False
        manifest["sftp"] = {name: info for name, info in (ctx.state.get("sftp_users") or {}).items() if info.get("slug") == slug}
        (work / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        bundle = root / f"{transfer_id}.tar"
        with tarfile.open(bundle, "w") as tar:
            tar.add(work, arcname=".")
        size = bundle.stat().st_size
        job.log(tr("node.transfer.packed", size=format_bytes(size)))
        return {"transfer": transfer_id, "size": size, "volumes": [v["name"] for v in volumes], "skipped": skipped}
    except BaseException:
        if stopped:
            set_running(ctx, job, slug, kind, True)
        raise
    finally:
        shutil.rmtree(work, ignore_errors=True)


def import_bundle(ctx: Any, job: Job, slug: str, transfer_id: str, replace: bool = False) -> dict[str, Any]:
    """Rozpakowuje paczkę. To, co już leżało na jej miejscu, zostaje obok jako `.bak-…`; z `replace` (kopia na zapasowym
    węźle odświeżana co jakiś czas) znika po udanym rozpakowaniu, a po nieudanym wraca na swoje miejsce."""
    cfg = ctx.config
    check_slug(slug)
    bundle = bundle_path(cfg, transfer_id)
    if not bundle.is_file():
        raise JobFailed(tr("node.transfer.missing"))
    free = shutil.disk_usage(cfg.srv_dir).free
    if free < bundle.stat().st_size * 2:
        raise JobFailed(tr("node.transfer.no_space", free=format_bytes(free), need=format_bytes(bundle.stat().st_size * 2)))
    work = transfer_dir(cfg) / f".in-{transfer_id}"
    aside: dict[Path, Path] = {}

    def make_room(path: Path) -> None:
        backup = _set_aside(path, job, quiet=replace)
        if backup:
            aside[path] = backup
        path.mkdir(parents=True)

    try:
        _untar(bundle, work)
        manifest = json.loads((work / "manifest.json").read_text(encoding="utf-8"))
        if manifest.get("slug") != slug:
            raise JobFailed(tr("node.transfer.wrong_app", slug=manifest.get("slug")))
        if manifest.get("files"):
            job.log(tr("node.transfer.unpacking_files"))
            site = static_sites.site_dir(cfg.sites_dir, slug)
            make_room(site)
            _untar_app(work / "files.tar.gz", site)
        if manifest.get("stack"):
            stack = compose.stacks_root(cfg.stacks_dir, "local") / slug
            make_room(stack)
            _untar_app(work / "stack.tar.gz", stack)
        client = ctx.docker
        for volume in manifest.get("volumes") or []:
            name = volume["name"]
            try:
                client.api.inspect_volume(name)
                job.log(tr("node.transfer.volume_overwrite", name=name))
            except Exception:  # noqa: BLE001 — wolumenu nie ma, tworzymy (z etykietami compose, żeby compose go przyjął)
                client.api.create_volume(name, labels=volume.get("labels") or None)
            job.log(tr("node.transfer.unpacking_volume", name=name))
            _helper(ctx, job, {name: {"bind": "/v", "mode": "rw"}, str(work / "volumes"): {"bind": "/in", "mode": "ro"}},
                    ["sh", "-c", f"find /v -mindepth 1 -delete && tar xzf /in/{name}.tar.gz -C /v"])  # fmt: skip
        imported = _import_sftp(ctx, job, manifest.get("sftp") or {}, slug)
        if replace:
            for backup in aside.values():
                shutil.rmtree(backup, ignore_errors=True)
        return {"files": bool(manifest.get("files")), "volumes": [v["name"] for v in manifest.get("volumes") or []], "sftp": imported}
    except BaseException:
        for path, backup in aside.items() if replace else ():
            shutil.rmtree(path, ignore_errors=True)
            backup.rename(path)
        raise
    finally:
        shutil.rmtree(work, ignore_errors=True)
        bundle.unlink(missing_ok=True)


def _copy_name(volume: dict[str, Any], slug: str, kind: str, names: dict[str, str]) -> str | None:
    """Nazwa wolumenu w klonie: podana przez panel albo, w compose, taka, jaką nada mu projekt klona."""
    name, key = volume["name"], (volume.get("labels") or {}).get(_KEY)
    if name in names:
        return names[name]
    return f"{slug}_{key}" if kind == "compose" and key and not _ANONYMOUS.match(name) else None


def import_copy(ctx: Any, job: Job, slug: str, transfer_id: str, source: str, names: dict[str, str]) -> dict[str, Any]:
    """Paczka aplikacji `source` jako dane nowej aplikacji `slug`. Nic, co już istnieje, nie jest nadpisywane, kont SFTP
    oryginału klon nie dostaje, a po błędzie nie zostają po nim ani pliki, ani wolumeny."""
    cfg, client = ctx.config, ctx.docker
    check_slug(slug)
    bundle = bundle_path(cfg, transfer_id)
    if not bundle.is_file():
        raise JobFailed(tr("node.transfer.missing"))
    work = transfer_dir(cfg) / f".in-{transfer_id}"
    folders: list[Path] = []
    created: list[str] = []
    try:
        size, free = bundle.stat().st_size, shutil.disk_usage(cfg.srv_dir).free
        if free < size * 2:
            raise JobFailed(tr("node.transfer.no_space", free=format_bytes(free), need=format_bytes(size * 2)))
        _untar(bundle, work)
        manifest = json.loads((work / "manifest.json").read_text(encoding="utf-8"))
        if manifest.get("slug") != source or slug == source:
            raise JobFailed(tr("node.transfer.wrong_app", slug=manifest.get("slug")))
        for part, folder, text in (("files", static_sites.site_dir(cfg.sites_dir, slug), "node.transfer.unpacking_files"),
                                   ("stack", compose.stacks_root(cfg.stacks_dir, "local") / slug, "node.transfer.unpacking_files")):  # fmt: skip
            if manifest.get(part):
                job.log(tr(text))
                _set_aside(folder, job)
                folder.mkdir(parents=True)
                folders.append(folder)
                _untar_app(work / f"{part}.tar.gz", folder)
                (folder / _PAIRED).unlink(missing_ok=True)
                if part == "stack" and not (folder / compose.OVERRIDE_FILE).exists():  # znak, że folder należy do aplikacji
                    (folder / compose.OVERRIDE_FILE).write_text("services: {}\n", encoding="utf-8")
        kind = manifest.get("kind") or ""
        for volume in manifest.get("volumes") or []:
            old, name = volume["name"], _copy_name(volume, slug, kind, names)
            if not name:
                job.log(tr("node.transfer.volume_left", name=old))
                continue
            if not _VOLUME.match(name) or not _VOLUME.match(old) or name == old:
                raise JobFailed(tr("node.transfer.volume_taken", name=name))
            try:
                client.api.inspect_volume(name)
            except Exception:  # noqa: BLE001 — wolny, o to chodzi
                pass
            else:
                raise JobFailed(tr("node.transfer.volume_taken", name=name))
            labels = {_PROJECT: slug, _KEY: name.removeprefix(f"{slug}_")} if kind == "compose" else None
            client.api.create_volume(name, labels=labels)
            created.append(name)
            job.log(tr("node.transfer.unpacking_volume", name=name))
            _helper(ctx, job, {name: {"bind": "/v", "mode": "rw"}, str(work / "volumes"): {"bind": "/in", "mode": "ro"}},
                    ["sh", "-c", f"tar xzf /in/{old}.tar.gz -C /v && rm -f /v/{_PAIRED}"])  # fmt: skip
        return {"files": bool(manifest.get("files")), "volumes": created, "sftp": []}
    except BaseException:
        for folder in folders:
            shutil.rmtree(folder, ignore_errors=True)
        for name in created:
            try:
                client.api.remove_volume(name)
            except Exception as exc:  # noqa: BLE001 — zostanie do ręcznego usunięcia, ale właściwy błąd ma dojść do użytkownika
                job.log(f"  {name}: {exc}")
        raise
    finally:
        shutil.rmtree(work, ignore_errors=True)
        bundle.unlink(missing_ok=True)


def _import_sftp(ctx: Any, job: Job, users: dict[str, dict], slug: str) -> list[str]:
    imported: list[str] = []

    def change(current: dict) -> dict:
        for name, info in users.items():
            if name in current and current[name].get("slug") != slug:
                job.log(tr("node.transfer.sftp_taken", name=name))
                continue
            current[name] = {"slug": slug, "hash": info.get("hash"), "keys": info.get("keys") or []}
            imported.append(name)
        return current

    if users:
        ctx.state.mutate("sftp_users", change)
    return imported


def remove_bundle(cfg: Any, transfer_id: str) -> None:
    bundle_path(cfg, transfer_id).unlink(missing_ok=True)


def cleanup(cfg: Any, max_age: float = 24 * 3600) -> None:
    """Paczki, których panel nie odebrał (np. przerwane przenosiny)."""
    root = transfer_dir(cfg)
    if not root.is_dir():
        return
    for path in root.iterdir():
        if time.time() - path.stat().st_mtime > max_age:
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
            else:
                path.unlink(missing_ok=True)
