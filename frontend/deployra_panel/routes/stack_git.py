"""Stacki z repozytorium Git: lista plików compose do wyboru, zapis z wdrożeniem i zakładka „Git” na stronie stacka."""

from __future__ import annotations

import secrets
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from deployra_common import hostaccess
from deployra_common.client import RemoteError

from ..context import Panel, get_panel
from ..deps import current_user, node_or_404, require
from ..i18n import t
from ..permissions import Permission, has
from ..services import git_accounts, git_deploy, stack_check, stack_git, stack_rows
from ..web import redirect, render, toast
from .docker import _client, _errors, ep_param
from .git import account_from
from .stacks import NAME, _app_id, _form_env, _port_clash, stack_name, strict_for

router = APIRouter(dependencies=[Depends(current_user)])


def form_row(panel: Panel, node: dict, ep: str, value: Any) -> dict[str, Any] | None:
    """Stack, z którego formularz bierze zapisany token (edycja albo kopia). Tylko z tego samego węzła."""
    row = stack_rows.get(panel, int(value)) if str(value or "").isdigit() else None
    return row if row and row["node_id"] == node["id"] and row["ep"] == ep and stack_git.has_repo(row) else None


def _repo(panel: Panel, user: dict, form: Any, like: dict[str, Any] | None) -> tuple[str, str, int | None, dict[str, str]]:
    """(adres, gałąź, konto, token i klucz). Zapisane dane pasują tylko do tego samego adresu."""
    get = lambda key: str(form.get(key) or "").strip()  # noqa: E731
    keep = like if like and stack_git.settings(like)["url"] == get("git_url") else None
    account = account_from(panel, user, form, stack_git.settings(keep)["account"] if keep else None)
    own = {"token": get("git_token"), "ssh_key": str(form.get("git_ssh_key") or "").strip()}
    if own["ssh_key"]:
        own["ssh_key"] = own["ssh_key"].replace("\r\n", "\n") + "\n"
    if not any(own.values()) and keep and not account:
        own = stack_git.own_secret(panel, keep)
    return get("git_url"), get("git_branch") or "main", account, own


@router.post("/nodes/{node_id}/stacks/git/files")
async def files(request: Request, node: dict = Depends(node_or_404), ep: str = Depends(ep_param), panel: Panel = Depends(get_panel),
                user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT))):  # fmt: skip
    """Pliki compose z repozytorium. Czyta je węzeł, bo to on będzie je pobierał."""
    form = await request.form()
    try:
        stack_git.need_node(node)
        url, branch, account, own = _repo(panel, user, form, form_row(panel, node, ep, form.get("like")))
        source = stack_git.source(panel, url, branch, account, own)
        if not source.git_url:
            raise ValueError(t("stackgit.need_url"))
        found = await _client(panel, node).post("/api/git/composes", json=source.model_dump(mode="json"), timeout=200)
    except (ValidationError, ValueError) as exc:
        return JSONResponse({"error": _errors(exc) if isinstance(exc, ValidationError) else str(exc)}, status_code=400)
    except RemoteError as exc:
        return JSONResponse({"error": str(exc.detail)}, status_code=400)
    for file in found["files"]:
        file["host"] = hostaccess.compose_problems(file["compose"], {})
    return found


@router.post("/nodes/{node_id}/stacks/git")
async def save(request: Request, node: dict = Depends(node_or_404), ep: str = Depends(ep_param), panel: Panel = Depends(get_panel),
               user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT))):  # fmt: skip
    """Nowy stack z repozytorium albo zmiana repozytorium, gałęzi czy pliku istniejącego. Od razu wdraża."""
    form = await request.form()
    name = str(form.get("name") or "").strip().lower()
    if not NAME.match(name):
        return toast(t("stackgit.bad_name"), "err", status=400)
    if _app_id(panel, node, name, ep):
        return toast(t("stacks.is_app", name=name), "err", status=409)
    old = stack_rows.find(panel, node["id"], ep, name)
    if stack_git.has_repo(old) and str(form.get("edit") or "") != str(old["id"]):  # kreator nie podmienia repozytorium działającego stacka
        return toast(t("stackgit.taken", name=name), "err", status=409)
    host = has(user, Permission.ALLOW_DOCKER_HOST) and bool(form.get("host"))
    try:
        stack_git.need_node(node)
        env = _form_env(str(form.get("env") or ""), [str(p) for p in form.getlist("profiles")])
        url, branch, account, own = _repo(panel, user, form, form_row(panel, node, ep, form.get("like")))
        text = str(form.get("compose") or "").replace("\r\n", "\n")  # to, co człowiek widział przy wyborze pliku; węzeł sprawdzi właściwy commit
        if text:
            if (problems := hostaccess.compose_problems(text, env)) and not host:
                return toast(t("stackgit.wants_host" if has(user, Permission.ALLOW_DOCKER_HOST) else "stackgit.no_host", problems="; ".join(problems[:5])), "err", status=400)
            report = stack_check.look(text, env)
            if clash := await _port_clash(panel, node, name, [] if report["error"] else stack_check.host_ports(report)):
                return clash
        row = stack_rows.ensure(panel, node["id"], ep, name)
        try:
            fresh = stack_git.configure(panel, row, url=url, branch=branch, path=str(form.get("path") or ""), account_id=account, own=own,
                                        auto=bool(form.get("git_auto")), strict=not host, env=env)  # fmt: skip
        except ValueError:
            if not old:
                stack_rows.forget(panel, row)
            raise
    except (ValidationError, ValueError) as exc:
        return toast(_errors(exc) if isinstance(exc, ValidationError) else str(exc), "err", status=400)
    await stack_git.rehook(panel, row, row["id"])
    job = stack_git.start(panel, stack_rows.get(panel, fresh["id"]), env=env, pull=bool(form.get("pull")))
    return redirect(request, f"/jobs/{job.id}")


def git_row(name: str = Depends(stack_name), node: dict = Depends(node_or_404), ep: str = Depends(ep_param), panel: Panel = Depends(get_panel)) -> dict[str, Any]:
    row = stack_rows.find(panel, node["id"], ep, name)
    if not stack_git.has_repo(row):
        raise HTTPException(404, t("stackgit.none"))
    return row


@router.get("/nodes/{node_id}/stacks/{name}/git")
def card(request: Request, row: dict = Depends(git_row), node: dict = Depends(node_or_404), panel: Panel = Depends(get_panel),
         user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT))):  # fmt: skip
    conf = stack_git.settings(row)
    account = git_accounts.get(panel, conf["account"])
    domain = panel.db.setting("panel_domain") or request.url.hostname
    return render(request, "nodes/_stack_git.html", node=node, row=row, conf=conf, account=account, minutes=git_deploy.POLL // 60,
                  hook_url=f"https://{domain}/hooks/stack/{row['id']}", hook_secret=panel.sealer.unseal(row["webhook_secret"]))  # fmt: skip


@router.post("/nodes/{node_id}/stacks/{name}/git/auto")
async def auto(request: Request, row: dict = Depends(git_row), panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT))):
    stack_git.update(panel, row["id"], auto=bool((await request.form()).get("auto")))
    await stack_git.rehook(panel, row, row["id"])
    return toast(t("git.saved"), extra={"stack-git": True})


@router.post("/nodes/{node_id}/stacks/{name}/git/check")
async def check(request: Request, row: dict = Depends(git_row), panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT))):
    try:
        job = await stack_git.check(panel, row, force=True)
    except RemoteError as exc:
        return toast(str(exc.detail), "err", status=400)
    return redirect(request, f"/jobs/{job.id}") if job else toast(t("git.up_to_date"), extra={"stack-git": True})


@router.post("/nodes/{node_id}/stacks/{name}/git/deploy")
async def deploy_latest(request: Request, row: dict = Depends(git_row), panel: Panel = Depends(get_panel),
                        user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT))):  # fmt: skip
    """Koniec gałęzi, także po powrocie do starszej wersji."""
    if stack_rows.busy(panel, row):
        return toast(t("stackgit.busy"), "err", status=409)
    return redirect(request, f"/jobs/{stack_git.start(panel, row, strict=strict_for(user, row)).id}")


@router.post("/nodes/{node_id}/stacks/{name}/git/rotate")
async def rotate(request: Request, row: dict = Depends(git_row), panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT))):
    panel.db.update("stacks", row["id"], webhook_secret=panel.sealer.seal(secrets.token_urlsafe(32)))
    await stack_git.connect(panel, row["id"])
    return toast(t("stackgit.rotated"), extra={"stack-git": True})
