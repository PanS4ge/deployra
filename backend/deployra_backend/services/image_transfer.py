"""Budowanie obrazu dla innego węzła: mocny serwer buduje i pakuje obraz, a słaby tylko go wczytuje.

Obraz jedzie tą samą drogą co przenoszona aplikacja (`/api/transfers`), spakowany lekkim gzipem. Docker czyta taki plik wprost.
"""

from __future__ import annotations

import shutil
import zlib
from typing import Any

from deployra_common.i18n import tr
from deployra_common.jobs import Job, JobFailed
from deployra_common.schemas import AppSpec, Prebuilt

from . import apps, git_build, transfer
from .vitals import format_bytes

LEVEL = 1  # sieć jest zwykle wolniejsza niż taki gzip, a wyższy poziom daje niewiele mniejszy plik


def build(ctx: Any, job: Job, spec: AppSpec) -> dict[str, Any]:
    """Obraz z repozytorium aplikacji, która działa gdzie indziej. Zwraca to, czego potrzebuje `Prebuilt`."""
    if spec.source.kind != "git" or spec.source.git_static_dir:
        raise JobFailed(tr("node.app.unknown_kind", kind=spec.source.kind))
    lock = ctx.deploy_lock(spec.slug)
    if not lock.acquire(blocking=False):
        raise JobFailed(tr("node.app.busy"))
    try:
        transfer.need_room(ctx.config)
        client = ctx.docker_for(spec.endpoint)
        tag, sha = apps.git_image(ctx, job, spec)
        subject = git_build.subject(ctx.config.builds_dir / spec.slug / "repo")
        running = ctx.state.get("apps", {}).get(spec.slug, {})
        apps.prune_builds(client, spec.slug, keep={tag, running.get("image"), running.get("previous_image")}, job=job)
        return {**_pack(ctx, job, client, tag), "image": tag, "sha": sha, "subject": subject[:500]}
    finally:
        lock.release()


def _pack(ctx: Any, job: Job, client: Any, tag: str) -> dict[str, Any]:
    transfer_id = transfer.new_id()
    path = transfer.bundle_path(ctx.config, transfer_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    packer, size = zlib.compressobj(LEVEL, zlib.DEFLATED, zlib.MAX_WBITS | 16), 0
    try:
        with transfer.careful(ctx.config, path) as out:
            for chunk in client.api.get_image(tag):
                size += len(chunk)
                out.write(packer.compress(chunk))
            out.write(packer.flush())
        job.log(tr("node.image.packed", size=format_bytes(path.stat().st_size)))
        return {"transfer": transfer_id, "size": size}
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def load(ctx: Any, job: Job, client: Any, ready: Prebuilt) -> tuple[str, str]:
    """Wczytuje obraz do Dockera i usuwa paczkę; zwraca (tag, sha commita)."""
    path = transfer.bundle_path(ctx.config, ready.transfer)
    if not path.is_file():
        raise JobFailed(tr("node.transfer.missing"))
    try:
        transfer.need_room(ctx.config, ready.size)
        with open(path, "rb") as file:
            for event in client.api.load_image(file):
                if error := event.get("error"):
                    raise JobFailed(str(error))
        if not apps.built(client, ready.image):
            raise JobFailed(tr("node.image.not_loaded", image=ready.image))
        job.log(tr("node.image.loaded", image=ready.image))
        return ready.image, ready.sha
    finally:
        path.unlink(missing_ok=True)


def forget(ctx: Any, slug: str) -> int:
    """Aplikacja zniknęła albo buduje się już gdzie indziej: usuwa jej obrazy i kopię repozytorium. Nie rusza tej, która tu działa."""
    if slug in ctx.state.get("apps", {}):
        return 0
    client, removed = ctx.docker_for("local"), 0
    for image in client.api.images(name=f"deployra/{slug}"):
        if any(tag.startswith(f"deployra/{slug}:") for tag in image.get("RepoTags") or []):
            try:
                client.api.remove_image(image["Id"], force=False)
                removed += 1
            except Exception:  # noqa: BLE001 — obraz w użyciu, zostaje
                pass
    shutil.rmtree(ctx.config.builds_dir / slug, ignore_errors=True)
    return removed
