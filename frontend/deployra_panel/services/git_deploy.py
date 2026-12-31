"""Automatyczne wdrażanie z Gita i podgląd pull requestów.

O zmianie mówi webhook, a gdy serwer Gita nie sięga do panelu (panel w VPN-ie, prywatna sieć), panel sam sprawdza
ostatni commit co kilka minut. Podgląd to zwykła aplikacja z `apps.preview_of`: ma własną subdomenę, śpi bez odwiedzin,
nie dostaje wolumenów aplikacji głównej i znika po zamknięciu pull requesta.

Ustawienia aplikacji są w `apps.git`: {account, auto, previews, domain, env (zaszyfrowane), hook, hook_ok_at, error, sha, pending, checked_at}.
"""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any

import httpx
from loguru import logger

from deployra_common import envfile
from deployra_common.client import RemoteError
from deployra_common.jobs import Job, JobFailed
from deployra_common.schemas import AppSpec, check_domain

from ..i18n import t
from . import app_versions, deploy, env_groups, git_accounts, hours, projects, suffixes

SINCE = (5, 2, 0)  # węzeł: Git bez Dockerfile, rozpoznawanie repozytorium, sprawdzanie commitów
POLL = 300  # s między sprawdzeniami, gdy nie ma działającego webhooka
POLL_BACKUP = 3600  # s, gdy webhook działa: tylko na wypadek zgubionego powiadomienia
MAX_PREVIEWS = 5
PREVIEW_SLEEP = 30  # min bez odwiedzin
ERRORS = (git_accounts.GitError, RemoteError, httpx.HTTPError, LookupError, ValueError, JobFailed)

_LOCKS: dict[int, asyncio.Lock] = {}
_TASKS: set[Any] = set()


def settings(app: dict) -> dict[str, Any]:
    return {"account": None, "auto": None, "previews": False, **(app.get("git") or {})}


def update(panel: Any, app_id: int, **values: Any) -> dict[str, Any]:
    app = panel.db.get("apps", app_id)
    if not app:
        return {}
    merged = {**(app.get("git") or {}), **values}
    panel.db.update("apps", app_id, git=merged)
    return merged


def has_repo(spec: AppSpec) -> bool:
    return bool(spec.source.git_url)


def with_token(panel: Any, app: dict, spec: AppSpec) -> AppSpec:
    """Specyfikacja z tokenem konta Git; własny token albo klucz aplikacji ma pierwszeństwo."""
    if not has_repo(spec) or spec.source.git_token or spec.source.git_ssh_key:
        return spec
    account = git_accounts.get(panel, settings(app)["account"])
    if not account or not str(spec.source.git_url).startswith("https://") or not git_accounts.repo_of(account, spec.source.git_url):
        return spec
    return spec.model_copy(update={"source": spec.source.model_copy(update={"git_token": panel.sealer.unseal(account["token"])})})


def background(work: Any) -> Any:
    task = asyncio.ensure_future(work)
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)
    return task


# --- webhook --------------------------------------------------------------------------------------------


def hook_url(panel: Any, app_id: int) -> str | None:
    domain = str(panel.db.setting("panel_domain") or "").strip()
    return f"https://{domain}/hooks/git/{app_id}" if domain else None


async def connect(panel: Any, app_id: int) -> None:
    """Zakłada webhook w repozytorium konta. Bez niego też działa, tylko z opóźnieniem do kilku minut."""
    app = panel.db.get("apps", app_id)
    if not app:
        return
    spec, _ = deploy.load(panel, app)
    conf = settings(app)
    account = git_accounts.get(panel, conf["account"])
    repo, url = git_accounts.repo_of(account, spec.source.git_url), hook_url(panel, app_id)
    if not account or not repo or not (conf["auto"] or conf["previews"]):
        return
    if not url:
        update(panel, app_id, hook=None, error=t("git.no_panel_domain"))
        return
    try:
        hook = await git_accounts.ensure_hook(panel, account, repo, url, panel.sealer.unseal(app["webhook_secret"]))
        update(panel, app_id, hook=hook, error=None)
    except git_accounts.GitError as exc:
        update(panel, app_id, hook=None, error=t("git.hook_failed", error=exc))


async def disconnect(panel: Any, app: dict) -> None:
    conf = settings(app)
    account = git_accounts.get(panel, conf["account"])
    try:
        spec, _ = deploy.load(panel, app)
        repo = git_accounts.repo_of(account, spec.source.git_url)
        if account and repo and conf.get("hook"):
            await git_accounts.drop_hook(panel, account, repo, conf["hook"])
    except ERRORS as exc:
        logger.info(f"webhook {app['slug']}: {exc}")
    if panel.db.get("apps", app["id"]):
        update(panel, app["id"], hook=None, hook_ok_at=None)


# --- nowe commity -----------------------------------------------------------------------------------------


async def latest(panel: Any, app: dict, spec: AppSpec) -> str | None:
    account = git_accounts.get(panel, settings(app)["account"])
    if repo := git_accounts.repo_of(account, spec.source.git_url):
        return await git_accounts.head(panel, account, repo, spec.source.git_branch)
    node = panel.node(app["node_id"])
    if not node or node["status"] != "paired" or not deploy.node_since(node, SINCE):
        return None
    heads = await panel.node_client(node).post("/api/git/heads", json=spec.source.model_dump(mode="json"), timeout=100)
    return (heads.get("branches") or {}).get(spec.source.git_branch)


def _busy(panel: Any, app: dict) -> bool:
    job = panel.jobs.get(app.get("last_job") or "")
    return bool(job and not job.done)


def redeploy(panel: Any, app: dict, sha: str | None) -> Any:
    """Wdraża nowy commit; gdy trwa poprzednie wdrożenie, zostaje zapamiętany na zaraz po nim."""
    if _busy(panel, app):
        update(panel, app["id"], pending=sha or True)
        return None
    update(panel, app["id"], pending=None, sha=sha or settings(app).get("sha"))
    hours.recheck(panel, app["id"])
    job = panel.jobs.start("deploy", f"Deploy {app['slug']}", lambda job: deploy.run(panel, job, app["id"]))
    panel.db.update("apps", app["id"], last_job=job.id)
    return job


async def check(panel: Any, app: dict, force: bool = False) -> Any:
    """Czy na gałęzi jest nowy commit. Pierwszy odczyt tylko zapamiętuje, na czym aplikacja stoi."""
    spec, options = deploy.load(panel, app)
    conf = settings(app)
    try:
        sha = await latest(panel, app, spec)
    except ERRORS as exc:
        update(panel, app["id"], checked_at=time.time(), poll_error=getattr(exc, "detail", None) or str(exc))
        if force:
            raise
        return None
    known = settings(panel.db.get("apps", app["id"]) or app).get("sha")
    update(panel, app["id"], checked_at=time.time(), poll_error=None, sha=known or sha)
    if not sha or not known or sha == known:
        return None
    if app_versions.pinned(spec, options):  # ktoś świadomie wrócił do wcześniejszego commita
        if force:
            raise ValueError(t("versions.auto_waits"))
        return None
    panel.notify(t("git.new_commit", commit=sha[:12], name=app["name"]))
    return redeploy(panel, panel.db.get("apps", app["id"]), sha) if conf["auto"] or force else None


async def tick(panel: Any) -> None:
    """Co minutę: odłożone wdrożenia i aplikacje, dla których minął czas sprawdzenia. Sama praca idzie w tle."""
    moment, due = time.time(), []
    for app in panel.db.fetchall("SELECT * FROM apps WHERE git IS NOT NULL"):
        conf = settings(app)
        if conf.get("pending") and not _busy(panel, app):
            if app_versions.is_pinned(panel, app):
                update(panel, app["id"], pending=None)
                continue
            redeploy(panel, app, conf["pending"] if isinstance(conf["pending"], str) else None)
            continue
        if app.get("preview_of") or not (conf["auto"] or conf["previews"]) or app["status"] == "deploying":
            continue
        every = POLL_BACKUP if conf.get("hook_ok_at") else POLL
        if moment - (conf.get("checked_at") or 0) >= every:
            due.append(app)
    if due and not any(getattr(task, "git_poll", False) for task in _TASKS):
        background(_poll(panel, due)).git_poll = True


async def _poll(panel: Any, apps: list[dict]) -> None:
    gate = asyncio.Semaphore(4)

    async def one(app: dict) -> None:
        async with gate:
            try:
                await check(panel, app)
                if settings(app)["previews"]:
                    await sync_previews(panel, app["id"])
            except ERRORS as exc:
                logger.info(f"git {app['slug']}: {exc}")

    await asyncio.gather(*(one(app) for app in apps))


# --- podgląd pull requestów -----------------------------------------------------------------------------------


def previews(panel: Any, app_id: int) -> list[dict[str, Any]]:
    return panel.db.fetchall("SELECT * FROM apps WHERE preview_of = ? ORDER BY id", [app_id])


def suggested_domain(panel: Any, app: dict) -> str:
    base = str(panel.db.setting("base_domain") or "")
    if base:
        return base
    first = next((d for d in app.get("domains") or [] if not d.startswith("*.")), "")
    return suffixes.parent(first)


def configure(panel: Any, app: dict, spec: AppSpec, account_id: int | None, auto: bool, with_previews: bool, domain: str, env: str | None) -> None:
    """Ustawienia z karty „Git”. ValueError z powodem, gdy czegoś brakuje."""
    account = git_accounts.get(panel, account_id)
    if account_id and not git_accounts.repo_of(account, spec.source.git_url):
        raise ValueError(t("git.other_server"))
    values: dict[str, Any] = {"account": account_id, "auto": auto, "previews": with_previews}
    if with_previews:
        if not account:
            raise ValueError(t("git.previews_need_account"))
        if app.get("owner_id") or app.get("preview_of"):
            raise ValueError(t("git.previews_not_here"))
        values["domain"] = check_domain(domain.strip().lower().removeprefix("*."))
    if env is not None:
        envfile.parse(env)
        values["env"] = panel.sealer.seal(env) if env.strip() else None
    update(panel, app["id"], **values)


def preview_env(panel: Any, app: dict) -> str:
    sealed = settings(app).get("env")
    return panel.sealer.unseal(sealed) if sealed else ""


def _slug(app: dict, number: int) -> str:
    tail = f"-pr{number}"
    return app["slug"][: 40 - len(tail)].rstrip("-") + tail


def preview_spec(panel: Any, app: dict, pull: dict[str, Any]) -> tuple[AppSpec, dict[str, Any]]:
    """Aplikacja główna → podgląd: inna gałąź i domena, własne zmienne, bez danych, tunelu i stałego portu."""
    spec, options = deploy.load(panel, app)
    conf, slug = settings(app), _slug(app, pull["number"])
    domain = f"{slug}.{conf['domain']}"
    extra, extra_scopes = envfile.parse(preview_env(panel, app))
    env = dict(spec.env)
    for own in [d for d in spec.domains if not d.startswith("*.")]:  # adres strony w ustawieniach ma prowadzić do podglądu
        env = {k: re.sub(rf"(?<![\w.-]){re.escape(own)}(?![\w-])", domain, v) for k, v in env.items()}
    data = spec.model_dump()
    data["source"]["git_branch"] = pull["branch"]
    data.update(slug=slug, domains=[domain], host_port=None, volumes=[], vpn=None, zero_downtime=False,
                env={**env, **extra, "DEPLOYRA_PREVIEW": str(pull["number"])}, env_scopes={**spec.env_scopes, **extra_scopes})  # fmt: skip
    return AppSpec.model_validate(data), {k: options.get(k) for k in ("https", "force_ssl", "dns")}


async def sync_previews(panel: Any, app_id: int) -> None:
    """Otwarte pull requesty ↔ aplikacje podglądu: brakujące powstają, zmienione wdrażają się od nowa, zamknięte znikają."""
    async with _LOCKS.setdefault(app_id, asyncio.Lock()):
        app = panel.db.get("apps", app_id)
        if not app:
            return
        spec, _ = deploy.load(panel, app)
        conf = settings(app)
        account = git_accounts.get(panel, conf["account"])
        repo = git_accounts.repo_of(account, spec.source.git_url)
        if not conf["previews"] or not account or not repo:
            return
        pulls = [p for p in await git_accounts.pulls(panel, account, repo) if not p["fork"] and p["branch"] != spec.source.git_branch]
        current = {(row.get("preview") or {}).get("number"): row for row in previews(panel, app_id)}
        for number, row in current.items():
            if number not in {p["number"] for p in pulls}:
                remove_preview(panel, row)
        wanted = sorted(pulls, key=lambda p: p["number"], reverse=True)
        slots = MAX_PREVIEWS - sum(1 for p in pulls if p["number"] in current)
        for pull in wanted:
            row = current.get(pull["number"])
            if row:
                known = row.get("preview") or {}
                panel.db.update("apps", row["id"], preview={**known, **_facts(pull)})
                if known.get("sha") != pull["sha"]:
                    redeploy(panel, panel.db.get("apps", row["id"]), pull["sha"])
            elif slots > 0:
                slots -= 1
                _create_preview(panel, app, pull)


def _facts(pull: dict[str, Any]) -> dict[str, Any]:
    return {k: pull.get(k) for k in ("number", "title", "branch", "sha", "url")}


def _create_preview(panel: Any, app: dict, pull: dict[str, Any]) -> None:
    try:
        spec, options = preview_spec(panel, app, pull)
        app_id = deploy.create_app_row(panel, f"{app['name']} · PR #{pull['number']}"[:60], app["node_id"], spec, options)
    except ValueError as exc:  # np. nazwa zajęta przez inną aplikację albo gałąź z dziwnym znakiem
        logger.warning(f"podgląd {app['slug']} #{pull['number']}: {exc}")
        return
    panel.db.update("apps", app_id, preview_of=app["id"], preview=_facts(pull), git={"account": settings(app)["account"], "auto": False},
                    sleep={"mode": "on", "minutes": PREVIEW_SLEEP}, build_on=app.get("build_on"))  # fmt: skip
    env_groups.set_attached(panel, app_id, env_groups.attached_ids(panel, app["id"]))
    projects.follow(panel, app["id"], app_id)
    redeploy(panel, panel.db.get("apps", app_id), pull["sha"])
    panel.notify(t("git.preview_created", number=pull["number"], name=app["name"], domain=spec.domains[0]))


def remove_preview(panel: Any, row: dict) -> Any:
    from . import scheduled_tasks, uptime

    async def work(job: Job) -> None:
        for _ in range(120):  # trwające wdrożenie postawiłoby kontener z powrotem
            running = panel.jobs.get(row.get("last_job") or "")
            if not running or running.done:
                break
            await asyncio.sleep(1)
        await deploy.remove(panel, job, row["id"], True)
        uptime.remove_for(panel, "app", row["id"])
        scheduled_tasks.remove_for_app(panel, row["id"])

    return panel.jobs.start("remove", t("jobs.title_remove", name=row["slug"]), work)


# --- miejsca, które woła reszta panelu ---------------------------------------------------------------------------


def after_deploy(panel: Any, app_id: int, sha: str | None) -> None:
    app = panel.db.get("apps", app_id)
    if app and sha and app.get("git") is not None:
        update(panel, app_id, sha=sha)


async def forget(panel: Any, job: Job, app: dict) -> None:
    """Aplikacja znika: razem z nią podglądy jej pull requestów i webhook w repozytorium."""
    from . import scheduled_tasks, uptime

    for row in previews(panel, app["id"]):
        await deploy.remove(panel, job, row["id"], True)
        uptime.remove_for(panel, "app", row["id"])
        scheduled_tasks.remove_for_app(panel, row["id"])
    if settings(app).get("hook"):
        await disconnect(panel, app)
