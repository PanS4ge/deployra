"""Stacki: wdrożenie z repozytorium Git, kopia zapasowa i próba jej odtworzenia. Reszta tras stacków jest w `apps_routes`."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from deployra_common.i18n import tr
from deployra_common.jobs import JobFailed
from deployra_common.schemas import AppSource, StackGitSpec

from ..context import Context, get_ctx
from ..services import compose, git_build, stack_git, transfer
from . import job_response, signed

router = APIRouter(prefix="/api", dependencies=[Depends(signed)])


@router.post("/git/composes")
def git_composes(source: AppSource, ctx: Context = Depends(get_ctx)) -> dict:
    """Pliki compose w repozytorium, z treścią, usługami i przykładowym .env."""
    try:
        return git_build.composes(ctx.config.data_dir, ctx.config.builds_dir, source)
    except JobFailed as exc:
        raise HTTPException(400, str(exc)) from None


@router.put("/stacks/{name}/git")
async def deploy_from_git(name: str, spec: StackGitSpec, ep: str = "local", ctx: Context = Depends(get_ctx)) -> dict:
    compose.check_name(name)
    client, root, env = ctx.docker_for(ep), compose.stacks_root(ctx.config.stacks_dir, ep), ctx.endpoints.docker_host_env(ep)
    return job_response(ctx.jobs.start("stack", tr("node.job.stack_deploy", name=name),
                                       lambda job: stack_git.deploy(job, ctx.config, root, name, spec, endpoint=ep, env=env, client=client)))  # fmt: skip


@router.get("/stacks/{name}/data")
def stack_data(name: str, ctx: Context = Depends(get_ctx)) -> dict:
    """Co obejmie kopia: wolumeny i foldery hosta, o które trzeba zapytać osobno."""
    compose.check_name(name)
    volumes = ctx.docker.api.volumes(filters={"label": f"com.docker.compose.project={name}"}).get("Volumes") or []
    return {"volumes": sorted(v["Name"] for v in volumes), "folders": transfer.host_folders(ctx.docker, name, compose.stacks_root(ctx.config.stacks_dir, "local"))}


class StackExport(BaseModel):
    stop: bool = False
    folders: list[str] = Field(default_factory=list, max_length=50)


class StackImport(BaseModel):
    transfer: str


def _known(ctx: Context, name: str) -> None:
    if not (compose.stacks_root(ctx.config.stacks_dir, "local") / compose.check_name(name) / compose.COMPOSE_FILE).exists():
        raise HTTPException(404, tr("node.stack_unmanaged"))


@router.post("/stacks/{name}/export")
async def export_stack(name: str, body: StackExport, ctx: Context = Depends(get_ctx)) -> dict:
    _known(ctx, name)
    return job_response(ctx.jobs.start("export", tr("node.job.export", name=name), lambda job: transfer.export_stack(ctx, job, name, body.stop, body.folders)))


@router.post("/stacks/{name}/import")
async def import_stack(name: str, body: StackImport, ctx: Context = Depends(get_ctx)) -> dict:
    """Stack staje na czas podmiany danych i rusza na nowo z odtworzonego pliku."""
    _known(ctx, name)
    transfer.bundle_path(ctx.config, body.transfer)
    root = compose.stacks_root(ctx.config.stacks_dir, "local")

    def work(job):
        transfer.set_running(ctx, job, name, "compose", False)
        try:
            return transfer.import_bundle(ctx, job, name, body.transfer)
        finally:
            compose.up(job, root, name, client=ctx.docker)

    return job_response(ctx.jobs.start("import", tr("node.job.import", name=name), work))


@router.post("/transfers/{transfer_id}/verify")
async def verify_transfer(transfer_id: str, ctx: Context = Depends(get_ctx)) -> dict:
    transfer.bundle_path(ctx.config, transfer_id)
    return job_response(ctx.jobs.start("verify", tr("node.job.verify"), lambda job: transfer.verify(ctx, job, transfer_id)))
