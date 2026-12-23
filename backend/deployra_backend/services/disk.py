"""Miejsce na dysku węzła: bezpieczne sprzątanie po Dockerze i zużycie dysku przez aplikacje.

Sprzątanie usuwa tylko to, co da się odzyskać: obrazy bez nazwy, stary cache budowania, a przy mało wolnym miejscu także
nieużywane obrazy z rejestru (pobiorą się ponownie) i obrazy zbudowane dla aplikacji, których już nie ma. Nie rusza
kontenerów, wolumenów ani obrazu, do którego aplikacja mogłaby wrócić przyciskiem „Cofnij”.
"""

from __future__ import annotations

import calendar
import os
import re
import shutil
import threading
import time
from pathlib import Path
from typing import Any

from deployra_common.i18n import tr

from . import ingress, static_sites
from .docker_svc import APP_LABEL, SYSTEM_LABEL

FRESH = 24  # h: nowszych rzeczy nie ruszamy, bo mogą być częścią trwającego wdrożenia
USAGE_TTL = 900
_CLEANING = threading.Lock()
_USAGE_LOCK = threading.Lock()
_USAGE: dict[int, tuple[float, dict[str, int]]] = {}
_STAMP = re.compile(r"(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)")


def _free(path: str) -> int:
    try:
        return shutil.disk_usage(path).free
    except OSError:
        return 0


def _tagged_at(info: dict) -> float:
    """Kiedy obraz trafił na ten serwer (pobranie albo zbudowanie); nieznane = teraz, czyli nie do ruszenia."""
    match = _STAMP.match(str((info.get("Metadata") or {}).get("LastTagTime") or ""))
    if not match or match.group(1) == "0001":
        return time.time()
    return calendar.timegm(tuple(int(x) for x in match.groups()) + (0, 0, 0))


def _needed(ctx: Any) -> set[str]:
    """Obrazy, z których korzysta Deployra, nawet gdy nie ma teraz ich kontenera."""
    out = {ingress.IMAGE, ctx.config.static_image}
    for info in (ctx.state.get("apps", {}) or {}).values():
        out |= {str(info[key]) for key in ("image", "previous_image") if info.get(key)}
    return out | {f"docker.io/library/{name}" for name in out} | {name if ":" in name.rsplit("/", 1)[-1] else f"{name}:latest" for name in out}


def _unused(ctx: Any, client: Any, days: int) -> list[dict]:
    used = {c.get("ImageID") for c in client.api.containers(all=True)}
    keep, slugs, out = _needed(ctx), set(ctx.state.get("apps", {}) or {}), []
    for image in client.api.images():
        tags = [tag for tag in image.get("RepoTags") or [] if tag != "<none>:<none>"]
        labels = image.get("Labels") or {}
        if not tags or image["Id"] in used or keep.intersection(tags) or any(key.startswith("deployra.component") for key in labels):
            continue
        built = [tag.split("/", 1)[1].rsplit(":", 1)[0] for tag in tags if tag.startswith("deployra/")]
        try:
            info = client.api.inspect_image(image["Id"])
        except Exception:  # noqa: BLE001 — obraz właśnie zniknął
            continue
        orphan = len(built) == len(tags) and not slugs.intersection(built)
        if not (orphan or info.get("RepoDigests")) or time.time() - _tagged_at(info) < max(days * 24, FRESH) * 3600:
            continue  # zbudowany lokalnie poza Deployrą: nie ma go skąd pobrać ponownie
        out.append({"id": image["Id"], "tags": tags, "size": int(image.get("Size") or 0)})
    return out


def cleanup(ctx: Any, deep: bool = False, days: int = 7) -> dict[str, Any]:
    """Jedno sprzątanie na raz i nigdy w trakcie wdrożenia. `deep`: także nieużywane obrazy z nazwą."""
    if any(not job.done for job in ctx.jobs.list()):
        return {"busy": True, "freed": 0, "images": [], "errors": []}
    if not _CLEANING.acquire(blocking=False):
        return {"busy": True, "freed": 0, "images": [], "errors": []}
    try:
        before, removed, errors, cache = _free(ctx.vitals.disk_path), [], [], 0
        reclaimed = 0
        for endpoint in ctx.endpoints.list():
            try:
                client = ctx.docker_for(endpoint.id)
                for box in client.api.containers(all=True, filters={"label": f"{SYSTEM_LABEL}=dbtest"}):  # po przerwanym teście kopii
                    if time.time() - float(box.get("Created") or 0) > 3600:
                        client.api.remove_container(box["Id"], force=True, v=True)
                pruned = client.api.prune_images(filters={"dangling": True, "until": f"{FRESH}h"})
                reclaimed += int((pruned or {}).get("SpaceReclaimed") or 0)
                if deep:
                    for image in _unused(ctx, client, days):
                        try:
                            for tag in image["tags"]:
                                client.api.remove_image(tag)
                            removed.append(image["tags"][0])
                            reclaimed += image["size"]
                        except Exception as exc:  # noqa: BLE001 — np. inny obraz z niego korzysta
                            errors.append(f"{image['tags'][0]}: {exc}"[:200])
            except Exception as exc:  # noqa: BLE001 — jeden zepsuty Docker nie zatrzymuje pozostałych
                errors.append(f"{endpoint.name}: {exc}"[:200])
                continue
            try:
                result = client.api.prune_builds(filters={"until": f"{(1 if deep else max(days, 1)) * 24}h"})
                cache += int((result or {}).get("SpaceReclaimed") or 0)
            except Exception as exc:  # noqa: BLE001 — stary Docker bez BuildKit
                errors.append(f"{endpoint.name}: {tr('node.disk.no_cache_prune')} ({exc})"[:200])
        freed = max(_free(ctx.vitals.disk_path) - before, 0)
        return {"busy": False, "freed": freed or reclaimed + cache, "cache": cache, "images": removed, "errors": errors[:10]}
    finally:
        _CLEANING.release()


# --- zużycie przez aplikacje --------------------------------------------------------------------------


def folder_size(root: Path) -> int:
    """Zajęte miejsce w katalogu, bez wychodzenia przez dowiązania."""
    total, stack = 0, [str(root)]
    while stack:
        try:
            with os.scandir(stack.pop()) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        else:
                            info = entry.stat(follow_symlinks=False)
                            blocks = getattr(info, "st_blocks", 0) * 512
                            total += blocks or info.st_size  # pliki rzadkie liczą się tyle, ile naprawdę zajmują
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def _usage(ctx: Any) -> dict[str, int]:
    client, out = ctx.docker, {}
    slugs = set(ctx.state.get("apps", {}) or {})
    data = client.api.df() or {}
    sizes = {v["Name"]: max(int((v.get("UsageData") or {}).get("Size") or 0), 0) for v in data.get("Volumes") or []}
    owner = {v["Name"]: (v.get("Labels") or {}).get("com.docker.compose.project") for v in data.get("Volumes") or []}
    for box in data.get("Containers") or []:
        labels = box.get("Labels") or {}
        slug = labels.get(APP_LABEL) or labels.get("com.docker.compose.project")
        if slug not in slugs:
            continue
        out[slug] = out.get(slug, 0) + max(int(box.get("SizeRw") or 0), 0)
        for mount in box.get("Mounts") or []:
            if mount.get("Type") == "volume" and not owner.get(mount.get("Name")):
                owner[mount["Name"]] = slug
    for name, slug in owner.items():
        if slug in slugs:
            out[slug] = out.get(slug, 0) + sizes.get(name, 0)
    for slug in slugs:
        folder = static_sites.site_dir(ctx.config.sites_dir, slug)
        if folder.is_dir():
            out[slug] = out.get(slug, 0) + folder_size(folder)
    return out


def usage(ctx: Any, fresh: bool = False) -> dict[str, Any]:
    """Bajty zajęte przez każdą aplikację: wolumeny, zapisane w kontenerze pliki i katalog strony. Liczenie bywa wolne, więc wynik chwilę pamiętamy."""
    with _USAGE_LOCK:
        at, apps = _USAGE.get(id(ctx), (0.0, {}))
        if fresh or time.time() - at > USAGE_TTL:
            at, apps = time.time(), _usage(ctx)
            _USAGE[id(ctx)] = (at, apps)
        return {"at": at, "apps": apps}
