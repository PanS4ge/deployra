"""Git: konta w ustawieniach, repozytoria i rozpoznawanie w kreatorze, karta „Git” aplikacji."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from deployra_common.client import RemoteError
from deployra_common.schemas import AppSource

from ..context import Panel, get_panel
from ..deps import current_user, require
from ..i18n import t
from ..permissions import Permission, has
from ..services import deploy, git_accounts, git_deploy
from ..web import redirect, render, toast
from .apps import _app, _errors

router = APIRouter(dependencies=[Depends(current_user)])
CHANGED = {"git-changed": True}


# --- konta -----------------------------------------------------------------------------------------------


@router.get("/settings/git")
def accounts_page(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_SETTINGS))):
    rows = [{**a, "apps": git_accounts.in_use(panel, a["id"])} for a in git_accounts.all_accounts(panel)]
    return render(request, "settings/git.html", title=t("git.accounts"), tab="git", accounts=rows, providers=git_accounts.PROVIDERS,
                  panel_domain=panel.db.setting("panel_domain"))  # fmt: skip


@router.post("/settings/git")
async def add_account(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_SETTINGS))):
    form = await request.form()
    await git_accounts.add(panel, str(form.get("provider") or ""), str(form.get("base_url") or ""), str(form.get("token") or ""), str(form.get("name") or ""))
    return redirect(request, "/settings/git", t("git.account_added"))


@router.post("/settings/git/{account_id}/delete")
def delete_account(request: Request, account_id: int, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_SETTINGS))):
    if used := git_accounts.in_use(panel, account_id):
        return toast(t("git.account_used", apps=", ".join(used[:5])), "err", status=400)
    panel.db.delete("git_accounts", account_id)
    return redirect(request, "/settings/git", t("git.account_deleted"))


# --- kreator ---------------------------------------------------------------------------------------------


@router.get("/git/repos")
async def repos(account: int, q: str = "", panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_SETTINGS))):
    row = git_accounts.get(panel, account)
    if not row:
        raise HTTPException(404, t("git.no_account"))
    try:
        return await git_accounts.repos(panel, row, q[:100])
    except git_accounts.GitError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)


def account_from(panel: Panel, user: dict, form: Any, current: int | None = None) -> int | None:
    """Konto z formularza. Token konta widzi wszystkie jego repozytoria, więc wybiera go tylko ktoś z dostępem do ustawień."""
    if "git_account" not in form or not has(user, Permission.ALLOW_SETTINGS):
        return current
    value = str(form.get("git_account") or "")
    return int(value) if value.isdigit() and git_accounts.get(panel, value) else None


@router.post("/git/inspect")
async def inspect(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT))):
    """Przycisk „Rozpoznaj”: gałęzie i podpowiedź, jak uruchomić to repozytorium. Czyta je węzeł, bo to on będzie je pobierał."""
    form = await request.form()
    node = panel.node(int(form.get("node_id") or 0))
    if not node or node["status"] != "paired":
        return JSONResponse({"error": t("msg.pick_paired_node")}, status_code=400)
    if not deploy.node_since(node, git_deploy.SINCE):
        return JSONResponse({"error": t("guest.old_node", version=".".join(map(str, git_deploy.SINCE)))}, status_code=400)
    app = panel.db.get("apps", int(form.get("app_id") or 0)) if has(user, Permission.ALLOW_DEPLOYMENT_MODIFICATIONS) else None
    stored = deploy.load(panel, app)[0].source if app else None
    get = lambda key: str(form.get(key) or "").strip()  # noqa: E731
    keep = stored if stored and stored.git_url == get("git_url") else None  # zapisany token tylko do tego samego repozytorium
    try:
        source = AppSource(kind="git", git_url=get("git_url"), git_branch=get("git_branch") or "main", build_context=get("build_context") or ".",
                           git_token=get("git_token") or (keep.git_token if keep else None), git_ssh_key=get("git_ssh_key") or (keep.git_ssh_key if keep else None))  # fmt: skip
        account = git_accounts.get(panel, account_from(panel, user, form))
        if account and not source.git_token and not source.git_ssh_key and source.git_url.startswith("https://") and git_accounts.repo_of(account, source.git_url):
            source.git_token = panel.sealer.unseal(account["token"])
        return await panel.node_client(node).post("/api/git/inspect", json=source.model_dump(mode="json"), timeout=200)
    except (ValidationError, ValueError) as exc:
        return JSONResponse({"error": _errors(exc)}, status_code=400)
    except RemoteError as exc:
        return JSONResponse({"error": str(exc.detail)}, status_code=400)


# --- karta aplikacji ----------------------------------------------------------------------------------------


@router.get("/apps/{app_id}/git")
def card(request: Request, app: dict = Depends(_app), panel: Panel = Depends(get_panel),
         user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT_MODIFICATIONS))):  # fmt: skip
    spec, _ = deploy.load(panel, app)
    if not git_deploy.has_repo(spec):
        raise HTTPException(404)
    conf = git_deploy.settings(app)
    domain = panel.db.setting("panel_domain") or request.url.hostname
    fitting = [a for a in git_accounts.all_accounts(panel) if git_accounts.repo_of(a, spec.source.git_url)]
    main = panel.db.get("apps", app["preview_of"]) if app.get("preview_of") else None
    return render(request, "apps/_git.html", app=app, spec=spec, conf=conf, accounts=fitting, any_accounts=bool(git_accounts.all_accounts(panel)),
                  hook_url=f"https://{domain}/hooks/git/{app['id']}", hook_secret=panel.sealer.unseal(app.get("webhook_secret")), main=main,
                  previews=git_deploy.previews(panel, app["id"]), domain=conf.get("domain") or git_deploy.suggested_domain(panel, app),
                  env=git_deploy.preview_env(panel, app), max_previews=git_deploy.MAX_PREVIEWS, minutes=git_deploy.POLL // 60)  # fmt: skip


@router.post("/apps/{app_id}/git")
async def save(request: Request, app: dict = Depends(_app), panel: Panel = Depends(get_panel),
               user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT_MODIFICATIONS))):  # fmt: skip
    form = await request.form()
    spec, _ = deploy.load(panel, app)
    before = git_deploy.settings(app)
    git_deploy.configure(panel, app, spec, account_from(panel, user, form, before["account"]), bool(form.get("auto")), bool(form.get("previews")),
                         str(form.get("domain") or ""), str(form.get("env") or "") if "env" in form else None)  # fmt: skip
    after = git_deploy.settings(panel.db.get("apps", app["id"]))
    if before["account"] != after["account"] or not (after["auto"] or after["previews"]):
        await git_deploy.disconnect(panel, app)
    await git_deploy.connect(panel, app["id"])
    if before["previews"] and not after["previews"]:
        for row in git_deploy.previews(panel, app["id"]):
            git_deploy.remove_preview(panel, row)
    elif after["previews"]:
        git_deploy.background(_quietly(git_deploy.sync_previews(panel, app["id"])))
    if after["auto"] and not after.get("sha"):
        git_deploy.background(_quietly(git_deploy.check(panel, panel.db.get("apps", app["id"]))))
    return toast(t("git.saved"), extra=CHANGED)


async def _quietly(work: Any) -> None:
    try:
        await work
    except git_deploy.ERRORS:  # opis błędu jest już na karcie albo w dzienniku
        pass


@router.post("/apps/{app_id}/git/check")
async def check(request: Request, app: dict = Depends(_app), panel: Panel = Depends(get_panel),
                user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT))):  # fmt: skip
    try:
        job = await git_deploy.check(panel, app, force=True)
        if git_deploy.settings(app)["previews"]:
            await git_deploy.sync_previews(panel, app["id"])
    except RemoteError as exc:
        return toast(str(exc.detail), "err", status=400)
    if job:
        return redirect(request, f"/apps/{app['id']}?job={job.id}")
    return toast(t("git.up_to_date"), extra=CHANGED)
