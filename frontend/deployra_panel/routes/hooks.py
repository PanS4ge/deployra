"""Webhooki Gita (GitHub / Gitea / Forgejo / GitLab): push na właściwą gałąź → wdrożenie, pull request → podgląd."""

from __future__ import annotations

import hashlib
import hmac
import json
import time

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from ..i18n import t
from ..services import deploy, git_deploy

router = APIRouter()


def verify_signature(secret: str, body: bytes, headers) -> bool:
    if token := headers.get("x-gitlab-token"):  # GitLab przysyła sam sekret zamiast podpisu
        return hmac.compare_digest(token.encode(), secret.encode())
    signature = headers.get("x-hub-signature-256") or ""
    if not signature and headers.get("x-gitea-signature"):
        signature = "sha256=" + headers["x-gitea-signature"]
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return bool(signature) and hmac.compare_digest(expected, signature)


def _event(headers) -> str:
    event = headers.get("x-github-event") or headers.get("x-gitea-event") or headers.get("x-gitlab-event") or "push"
    return {"Push Hook": "push", "Merge Request Hook": "pull_request"}.get(event, event)


@router.post("/hooks/git/{app_id}")
async def git_hook(app_id: int, request: Request) -> JSONResponse:
    panel = request.app.state.panel
    app = panel.db.get("apps", app_id)
    if not app or app["kind"] not in ("git", "runtime"):
        raise HTTPException(404, t("msg.no_git_app"))
    body = await request.body()
    secret = panel.sealer.unseal(app.get("webhook_secret"))
    if not secret or not verify_signature(secret, body, request.headers):
        raise HTTPException(403, t("msg.bad_signature"))
    spec, _ = deploy.load(panel, app)
    if not git_deploy.has_repo(spec):
        raise HTTPException(404, t("msg.no_git_app"))
    conf = git_deploy.settings(app)
    if app.get("git") is not None:  # webhook dociera, więc panel nie musi często pytać sam
        git_deploy.update(panel, app_id, hook_ok_at=time.time())
    event = _event(request.headers)
    if event == "ping":
        return JSONResponse({"ok": True, "pong": True})
    if event.startswith("pull_request") and conf["previews"]:
        git_deploy.background(_previews(panel, app_id))
        return JSONResponse({"ok": True, "previews": True}, status_code=202)
    if event != "push":
        return JSONResponse({"ok": True, "ignored": f"zdarzenie {event}"})
    try:
        payload = json.loads(body or b"{}")
    except ValueError:
        raise HTTPException(400, t("msg.bad_json")) from None
    if not isinstance(payload, dict):
        raise HTTPException(400, t("msg.bad_json"))
    if payload.get("ref") != f"refs/heads/{spec.source.git_branch}":
        return JSONResponse({"ok": True, "ignored": t("msg.ignored_branch", ref=payload.get("ref"))})
    if conf["auto"] is False:
        return JSONResponse({"ok": True, "ignored": t("git.auto_is_off")})
    sha = str(payload.get("after") or (payload.get("head_commit") or {}).get("id") or "")
    if sha and not sha.strip("0"):  # skasowana gałąź
        return JSONResponse({"ok": True, "ignored": t("msg.ignored_branch", ref=payload.get("ref"))})
    panel.notify(t("msg.webhook_deploy", commit=sha[:12], slug=app["slug"]))
    if app.get("git") is None:  # aplikacja sprzed kont Git: jak dotąd, bez śledzenia commitów
        from .apps import start_deploy

        job = start_deploy(panel, app)
    else:
        job = git_deploy.redeploy(panel, app, sha or None)
    return JSONResponse({"ok": True, "job": job.id if job else None, "queued": job is None}, status_code=202)


async def _previews(panel, app_id: int) -> None:
    from loguru import logger

    try:
        await git_deploy.sync_previews(panel, app_id)
    except git_deploy.ERRORS as exc:
        logger.warning(f"podglądy aplikacji #{app_id}: {exc}")
