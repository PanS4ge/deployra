"""Stacki compose, aplikacje, upload stron, konta SFTP i przenoszenie aplikacji między węzłami."""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from deployra_common.i18n import tr
from deployra_common.jobs import JobFailed
from deployra_common.schemas import AppSource, AppSpec, StackSpec, check_image, check_slug
from deployra_common.server import receive_verified_upload

from ..context import Context, get_ctx
from deployra_common.runtimes import KEEP_DIRS

from ..services import adopt, apps, compose, git_build, image_transfer, inplace, sftp_users, stack_uploads, stack_git, stackify, stacks as stack_svc, static_sites, transfer, vpn
from . import job_response, signed, signed_upload

router = APIRouter(prefix="/api", dependencies=[Depends(signed)])
upload_router = APIRouter(prefix="/api", dependencies=[Depends(signed_upload)])


# --- stacki --------------------------------------------------------------------------------


def _stack_target(ctx: Context, ep: str) -> tuple[object, "Path", dict[str, str]]:
    """(klient Dockera, katalog stacków, env z DOCKER_HOST) dla endpointu."""
    return ctx.docker_for(ep), compose.stacks_root(ctx.config.stacks_dir, ep), ctx.endpoints.docker_host_env(ep)


@router.get("/stacks")
def stacks(ep: str = "local", ctx: Context = Depends(get_ctx)) -> list[dict]:
    client, root, _ = _stack_target(ctx, ep)
    root.mkdir(parents=True, exist_ok=True)
    return compose.list_stacks(client, root)


@router.get("/stacks/{name}")
def stack(name: str, ep: str = "local", ctx: Context = Depends(get_ctx)) -> dict:
    _, root, _ = _stack_target(ctx, ep)
    try:
        return compose.read_stack(root, name)
    except FileNotFoundError:
        raise HTTPException(404, tr("node.stack_unmanaged")) from None


@router.get("/stacks/{name}/plan")
def stack_plan(name: str, fresh: bool = False, ep: str = "local", ctx: Context = Depends(get_ctx)) -> dict:
    """Wszystko, czego potrzeba, by zamienić stack na aplikację; `rebuilt` = pliku nie mieliśmy, powstał z kontenerów."""
    client, root, _ = _stack_target(ctx, ep)
    compose.check_name(name)
    found = stackify.stack(client, name)
    try:
        if fresh and found["compose"]:  # aplikacja dostanie inną nazwę, więc wolumeny trzeba wpisać po ich prawdziwych nazwach
            raise FileNotFoundError(name)
        stored = compose.read_stack(root, name)
        return {**found, "name": name, "compose": stored["compose"], "env": stored["env"], "notes": [], "rebuilt": False}
    except FileNotFoundError:
        if not found["compose"]:
            raise HTTPException(404, tr("node.stack_unmanaged")) from None
        return {**found, "name": name, "env": {}, "rebuilt": True}


@router.put("/stacks/{name}")
async def save_stack(name: str, spec: StackSpec, pull: bool = False, ep: str = "local", ctx: Context = Depends(get_ctx)) -> dict:
    compose.check_name(name)
    compose.parse_compose(spec.compose)
    _, root, env = _stack_target(ctx, ep)

    def work(job):
        stack_svc.deploy(job, root, name, spec, pull=pull, env=env, client=ctx.docker_for(ep))

    return job_response(ctx.jobs.start("stack", tr("node.job.stack_deploy", name=name), work))


@router.get("/stacks/{name}/history")
def stack_history(name: str, ep: str = "local", ctx: Context = Depends(get_ctx)) -> list[dict]:
    """Poprzednie wersje stacka bez zawartości plików."""
    return stack_svc.versions(compose.stacks_root(ctx.config.stacks_dir, ep), name)


@router.get("/stacks/{name}/history/{version_id}")
def stack_version(name: str, version_id: str, ep: str = "local", ctx: Context = Depends(get_ctx)) -> dict:
    try:
        return stack_svc.version(compose.stacks_root(ctx.config.stacks_dir, ep), name, version_id)
    except FileNotFoundError:
        raise HTTPException(404, tr("node.stack.no_version")) from None


@router.post("/stacks/{name}/{verb}")
async def stack_action(name: str, verb: str, service: str = "", ep: str = "local", ctx: Context = Depends(get_ctx)) -> dict:
    """Akcja na całym stacku albo na jednej usłudze (`service`)."""
    compose.check_name(name)
    _, root, env = _stack_target(ctx, ep)
    title = tr("node.job.stack_action", name=f"{name} / {service}" if service else name, action=verb)

    def work(job):
        stack_svc.run(job, root, name, verb, service or None, env=env, client=ctx.docker_for(ep))

    return job_response(ctx.jobs.start("stack", title, work))


@router.delete("/stacks/{name}")
async def remove_stack(name: str, volumes: bool = False, ep: str = "local", ctx: Context = Depends(get_ctx)) -> dict:
    compose.check_name(name)
    _, root, env = _stack_target(ctx, ep)

    def work(job):
        compose.remove(job, root, name, volumes, env)
        if volumes:
            compose.remove_volumes(ctx.docker_for(ep), job, name)
        stack_svc.forget(root, name)
        stack_git.forget(ctx.config, ep, name)

    return job_response(ctx.jobs.start("stack", tr("node.job.stack_remove", name=name), work))


@router.get("/stack-files/{name}")
def list_stack_files(name: str, ep: str = "local", ctx: Context = Depends(get_ctx)) -> dict:
    return stack_uploads.list_files(compose.stacks_root(ctx.config.stacks_dir, ep), name)


@upload_router.post("/stack-files/{name}")
async def upload_stack_files(name: str, request: Request, flatten: bool = False, ep: str = "local", ctx: Context = Depends(get_ctx)) -> dict:
    """ZIP z plikami użytkownika do katalogu stacka (przed wdrożeniem albo do istniejącego)."""
    compose.check_name(name)
    _, root, _ = _stack_target(ctx, ep)
    max_bytes = ctx.config.max_upload_mb * 1024 * 1024
    with tempfile.TemporaryDirectory(dir=ctx.config.srv_dir) as tmp:
        archive = Path(tmp) / "upload.zip"
        await receive_verified_upload(request, str(archive), max_bytes)
        try:
            count = await asyncio.to_thread(stack_uploads.add_zip, root, name, archive, max_bytes * 4, flatten)
        except JobFailed as exc:
            raise HTTPException(400, str(exc)) from None
        except Exception as exc:  # zipfile.BadZipFile itd.
            raise HTTPException(400, tr("node.unpack_failed", error=exc)) from None
    return {"files": count}


# --- aplikacje -----------------------------------------------------------------


class RemoveRequest(BaseModel):
    delete_data: bool = False


@router.get("/apps")
def list_apps(ctx: Context = Depends(get_ctx)) -> dict:
    return ctx.state.get("apps", {})


@router.post("/apps/deploy")
async def deploy(spec: AppSpec, ctx: Context = Depends(get_ctx)) -> dict:
    return job_response(ctx.jobs.start("deploy", tr("node.job.deploy", name=spec.slug), lambda job: apps.deploy(ctx, job, spec)))


def _git(call: Any) -> dict:
    try:
        return call()
    except JobFailed as exc:
        raise HTTPException(400, str(exc)) from None


@router.post("/git/inspect")
def git_inspect(source: AppSource, ctx: Context = Depends(get_ctx)) -> dict:
    """Kreator: gałęzie repozytorium i rozpoznany sposób uruchomienia."""
    return _git(lambda: git_build.inspect(ctx.config.data_dir, ctx.config.builds_dir, source))


@router.post("/git/heads")
def git_heads(source: AppSource, ctx: Context = Depends(get_ctx)) -> dict:
    """Commity gałęzi: panel sprawdza nimi, czy jest coś nowego, gdy serwer Gita nie może zadzwonić webhookiem."""
    return _git(lambda: git_build.remote_heads(ctx.config.data_dir, ctx.config.builds_dir, source.git_url or "", source.git_token, source.git_ssh_key))


@router.get("/apps/{slug}/vpn")
def vpn_status(slug: str, ctx: Context = Depends(get_ctx)) -> dict:
    """Tunel WireGuard aplikacji: czy działa i pod jakim IP widać ją w internecie."""
    check_slug(slug)
    return vpn.status(ctx, slug)


@router.post("/apps/{slug}/handover/commit")
async def commit_handover(slug: str, ctx: Context = Depends(get_ctx)) -> dict:
    """Wdrożenie bez przestojów: bramka już kieruje na nową wersję — stara znika."""
    check_slug(slug)
    title = tr("node.job.handover_commit", name=slug)
    return job_response(ctx.jobs.start("deploy", title, lambda job: apps.commit_handover(ctx, job, slug)))


@router.post("/apps/{slug}/handover/abort")
async def abort_handover(slug: str, ctx: Context = Depends(get_ctx)) -> dict:
    """Wdrożenie bez przestojów przerwane przed przełączeniem bramki: usuwa nową wersję."""
    check_slug(slug)
    title = tr("node.job.handover_abort", name=slug)
    return job_response(ctx.jobs.start("deploy", title, lambda job: apps.abort_handover(ctx, job, slug)))


@router.post("/apps/{slug}/rollback")
async def rollback(slug: str, spec: AppSpec, ctx: Context = Depends(get_ctx)) -> dict:
    check_slug(slug)
    return job_response(ctx.jobs.start("rollback", f"Rollback {slug}", lambda job: apps.rollback(ctx, job, slug, spec)))


@router.post("/apps/{slug}/remove")
async def remove_app(slug: str, body: RemoveRequest, ctx: Context = Depends(get_ctx)) -> dict:
    check_slug(slug)
    return job_response(ctx.jobs.start("remove", tr("node.job.remove", name=slug), lambda job: apps.remove(ctx, job, slug, body.delete_data)))


@upload_router.post("/apps/{slug}/upload")
async def upload_site(slug: str, request: Request, ctx: Context = Depends(get_ctx)) -> dict:
    """Wgranie strony jako ZIP (podmiana atomowa katalogu)."""
    check_slug(slug)
    max_bytes = ctx.config.max_upload_mb * 1024 * 1024
    with tempfile.TemporaryDirectory(dir=ctx.config.srv_dir) as tmp:
        archive = Path(tmp) / "upload.zip"
        await receive_verified_upload(request, str(archive), max_bytes)
        try:
            keep = KEEP_DIRS if ctx.state.get("apps", {}).get(slug, {}).get("kind") == "runtime" else ()
            count = static_sites.publish_zip(ctx.config.sites_dir, slug, archive, max_bytes * 4, keep)
        except JobFailed as exc:
            raise HTTPException(400, str(exc)) from None
        except Exception as exc:  # zipfile.BadZipFile itd.
            raise HTTPException(400, tr("node.unpack_failed", error=exc)) from None
    return {"files": count}


# --- przejęcie kontenera spoza Deployry ------------------------------------------------------


class AdoptRequest(BaseModel):
    container: str
    spec: AppSpec


@router.get("/containers/{cid}/adopt-plan")
def adopt_plan(cid: str, ctx: Context = Depends(get_ctx)) -> dict:
    return adopt.plan(ctx.docker, cid)


@router.post("/apps/{slug}/adopt")
async def adopt_container(slug: str, body: AdoptRequest, ctx: Context = Depends(get_ctx)) -> dict:
    check_slug(slug)
    if body.spec.slug != slug or body.spec.endpoint != "local":
        raise HTTPException(400, tr("node.adopt.bad_spec"))
    problems = adopt.plan(ctx.docker, body.container)["problems"]
    if problems:
        raise HTTPException(400, problems[0])
    title = tr("node.job.adopt", name=slug)
    return job_response(ctx.jobs.start("deploy", title, lambda job: adopt.adopt(ctx, job, body.container, body.spec)))


class AdoptStackRequest(BaseModel):
    stack: str
    spec: AppSpec


@router.post("/apps/{slug}/adopt-stack")
async def adopt_stack(slug: str, body: AdoptStackRequest, ctx: Context = Depends(get_ctx)) -> dict:
    check_slug(slug)
    compose.check_name(body.stack)
    if body.spec.slug != slug or body.spec.source.kind != "compose" or slug == body.stack:
        raise HTTPException(400, tr("node.adopt.bad_spec"))
    title = tr("node.job.adopt", name=slug)
    return job_response(ctx.jobs.start("deploy", title, lambda job: adopt.adopt_stack(ctx, job, body.stack, body.spec)))


class InplaceRequest(BaseModel):
    image: str
    verify: bool = False  # po starcie aplikacja musi odpowiedzieć przez HTTP (< 500) na porcie hosta
    health_path: str = Field("/", max_length=200, pattern=r"^/[A-Za-z0-9._~!$&'()*+,;=:@%/-]*$")  # jak AppSpec.health_path
    cleanup: bool = True  # usuń kopię starego kontenera i stary obraz, gdy nowy działa


@router.post("/containers/{cid}/update")
async def update_in_place(cid: str, body: InplaceRequest, ctx: Context = Depends(get_ctx)) -> dict:
    """Aktualizacja w miejscu: ten sam kontener (nazwa, porty, sieci, wolumeny, etykiety stacka) na nowym obrazie."""
    try:
        image = check_image(body.image)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    try:
        name = ctx.docker.api.inspect_container(cid)["Name"].lstrip("/")
    except Exception as exc:  # noqa: BLE001 — docker.errors.NotFound albo atrapa
        raise HTTPException(404, tr("node.inplace.no_container", name=cid)) from exc
    options = {"verify": body.verify, "health_path": body.health_path or "/", "cleanup": body.cleanup}
    title = tr("node.job.inplace", name=name)
    return job_response(ctx.jobs.start("deploy", title, lambda job: inplace.run(ctx, job, cid, image, **options)))


# --- przenoszenie między węzłami ---------------------------------------------------------


class ExportRequest(BaseModel):
    spec: AppSpec
    stop: bool = True
    resume: bool = False  # klon: oryginał rusza z powrotem zaraz po spakowaniu
    data: bool = True  # False: same pliki aplikacji, bez wolumenów i folderu data


class PowerRequest(BaseModel):
    kind: str
    running: bool


class ImportRequest(BaseModel):
    transfer: str
    replace: bool = False  # odświeżenie kopii na zapasowym węźle: poprzednie pliki znikają zamiast odkładać się obok
    source: str | None = None  # klon: paczka pochodzi z aplikacji o tym identyfikatorze
    volumes: dict[str, str] = Field(default_factory=dict)  # klon: stary wolumen → nowy


@router.post("/apps/{slug}/export")
async def export_app(slug: str, body: ExportRequest, ctx: Context = Depends(get_ctx)) -> dict:
    check_slug(slug)
    title = tr("node.job.export", name=slug)
    return job_response(ctx.jobs.start("export", title, lambda job: transfer.export(ctx, job, slug, body.spec, body.stop, body.resume, body.data)))


@router.post("/apps/{slug}/power")
async def power(slug: str, body: PowerRequest, ctx: Context = Depends(get_ctx)) -> dict:
    check_slug(slug)
    title = tr("node.job.start" if body.running else "node.job.stop", name=slug)
    return job_response(ctx.jobs.start("power", title, lambda job: transfer.set_running(ctx, job, slug, body.kind, body.running)))


@router.post("/apps/{slug}/image")
async def build_image(slug: str, spec: AppSpec, ctx: Context = Depends(get_ctx)) -> dict:
    """Buduje obraz dla aplikacji z innego węzła i zostawia go w paczce do pobrania."""
    if check_slug(slug) != spec.slug:
        raise HTTPException(400, tr("node.transfer.bad_id"))
    return job_response(ctx.jobs.start("deploy", tr("node.job.image", name=slug), lambda job: image_transfer.build(ctx, job, spec)))


@router.get("/apps/{slug}/image/{version}")
def has_image(slug: str, version: str, ep: str = "local", ctx: Context = Depends(get_ctx)) -> dict:
    """Czy ta wersja jest już na miejscu: wtedy powrót do niej nie wymaga budowania ani przesyłania."""
    return {"present": apps.built(ctx.docker_for(ep), f"deployra/{check_slug(slug)}:{version[:12]}")}


@router.delete("/apps/{slug}/image")
def forget_image(slug: str, ctx: Context = Depends(get_ctx)) -> dict:
    return {"removed": image_transfer.forget(ctx, check_slug(slug))}


@router.get("/transfers/{transfer_id}")
def download_transfer(transfer_id: str, ctx: Context = Depends(get_ctx)) -> FileResponse:
    path = transfer.bundle_path(ctx.config, transfer_id)
    if not path.is_file():
        raise HTTPException(404, tr("node.transfer.missing"))
    return FileResponse(path, media_type="application/x-tar")


@router.delete("/transfers/{transfer_id}")
def delete_transfer(transfer_id: str, ctx: Context = Depends(get_ctx)) -> dict:
    transfer.remove_bundle(ctx.config, transfer_id)
    return {"ok": True}


@upload_router.post("/transfers")
async def upload_transfer(request: Request, ctx: Context = Depends(get_ctx)) -> dict:
    transfer_id = transfer.new_id()
    path = transfer.bundle_path(ctx.config, transfer_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        transfer.need_room(ctx.config, int(request.headers.get("content-length") or 0))
    except JobFailed as exc:
        raise HTTPException(507, str(exc)) from exc
    try:
        size = await receive_verified_upload(request, str(path), ctx.config.max_transfer_mb * 1024 * 1024)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return {"transfer": transfer_id, "size": size}


@router.post("/apps/{slug}/import")
async def import_app(slug: str, body: ImportRequest, ctx: Context = Depends(get_ctx)) -> dict:
    check_slug(slug)
    transfer.bundle_path(ctx.config, body.transfer)
    loop = asyncio.get_running_loop()

    def work(job):
        if body.source:
            return transfer.import_copy(ctx, job, slug, body.transfer, body.source, body.volumes)
        result = transfer.import_bundle(ctx, job, slug, body.transfer, body.replace)
        if result["sftp"]:
            from ..app import ensure_sftp

            asyncio.run_coroutine_threadsafe(ensure_sftp(ctx), loop)
        return result

    return job_response(ctx.jobs.start("import", tr("node.job.import", name=slug), work))


# --- SFTP ----------------------------------------------------------------------


class SftpUser(BaseModel):
    slug: str
    password: str | None = None
    keys: list[str] | None = None


class SftpPortConfig(BaseModel):
    port: int


@router.get("/sftp")
def list_sftp(ctx: Context = Depends(get_ctx)) -> dict:
    return {
        "enabled": ctx.config.sftp_enabled,
        "port": ctx.state.get("sftp_port") or ctx.config.sftp_port,
        "fingerprint": ctx.sftp.fingerprint() if ctx.sftp else None,
        "users": sftp_users.list_users(ctx.state),
    }


@router.post("/sftp/config")
async def update_sftp_config(body: SftpPortConfig, ctx: Context = Depends(get_ctx)) -> dict:
    if not (1 <= body.port <= 65535):
        raise HTTPException(400, tr("node.bad_port"))
    ctx.state.update(sftp_port=body.port)
    if ctx.sftp:
        await ctx.sftp.stop()
        ctx.sftp = None
        from ..app import ensure_sftp

        await ensure_sftp(ctx)
    return {"ok": True, "port": body.port}


class WgPortConfig(BaseModel):
    port: int


@router.post("/wg/config")
async def update_wg_config(body: WgPortConfig, ctx: Context = Depends(get_ctx)) -> dict:
    if not (1 <= body.port <= 65535):
        raise HTTPException(400, tr("node.bad_port"))
    ctx.state.update(wg_port=body.port)
    wg_conf = ctx.state.get("wg")
    if wg_conf and isinstance(wg_conf, dict):
        wg_conf["listen_port"] = body.port
        ctx.state.update(wg=wg_conf)
        from ..services import wg_spoke

        try:
            wg_spoke.bring_up(wg_conf, ctx.config.wg_iface)
        except Exception:
            pass
    return {"ok": True, "port": body.port}


@router.put("/sftp/{username}")
async def set_sftp_user(username: str, body: SftpUser, ctx: Context = Depends(get_ctx)) -> dict:
    static_sites.ensure_site_dir(ctx.config.sites_dir, body.slug)
    result = sftp_users.set_user(ctx.state, username, body.slug, body.password, body.keys)
    from ..app import ensure_sftp

    await ensure_sftp(ctx)
    return result


@router.delete("/sftp/{username}")
def delete_sftp_user(username: str, ctx: Context = Depends(get_ctx)) -> dict:
    sftp_users.delete_user(ctx.state, username)
    return {"ok": True}
