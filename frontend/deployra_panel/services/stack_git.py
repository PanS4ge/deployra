"""Stacki z repozytorium Git: wdrożenie wskazanego pliku compose, webhook i sprawdzanie nowych commitów.

Ustawienia są w `stacks.git`: {url, branch, path, account, auto, hook, hook_ok_at, error, poll_error, checked_at, pending,
sha (commit, który działa), subject, seen (ostatni commit, na który panel zareagował), commit (powrót do wersji: nowsze czekają)}.
Token i klucz SSH leżą osobno, zaszyfrowane, w `stacks.git_secret`. Są tam też zmienne z formularza, dopóki pierwsze wdrożenie
się nie uda (`env`): węzeł jeszcze ich nie ma, a człowiek nie powinien wpisywać haseł od nowa.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from loguru import logger

from deployra_common.jobs import Job
from deployra_common.schemas import AppSource, StackGitSpec

from ..i18n import t
from . import deploy, git_accounts, git_deploy, relay, stack_rows

SINCE = (6, 0, 0)
ERRORS = git_deploy.ERRORS


def supported(node: dict[str, Any]) -> bool:
    return deploy.node_since(node, SINCE)


def since_text() -> str:
    return ".".join(map(str, SINCE))


def need_node(node: dict[str, Any]) -> None:
    if not supported(node):
        raise ValueError(t("guest.old_node", version=since_text()))


# --- ustawienia ------------------------------------------------------------------------------------------


def has_repo(row: dict[str, Any] | None) -> bool:
    return bool(row and (row.get("git") or {}).get("url"))


def settings(row: dict[str, Any]) -> dict[str, Any]:
    return {"account": None, "auto": False, **(row.get("git") or {})}


def update(panel: Any, stack_id: int, **values: Any) -> dict[str, Any]:
    row = stack_rows.get(panel, stack_id)
    if not row:
        return {}
    merged = {**(row.get("git") or {}), **values}
    panel.db.update("stacks", stack_id, git=merged)
    return merged


def _secret(panel: Any, row: dict[str, Any] | None) -> dict[str, Any]:
    return json.loads(panel.sealer.unseal(row["git_secret"])) if row and row.get("git_secret") else {}


def _seal(panel: Any, values: dict[str, Any]) -> str | None:
    values = {k: v for k, v in values.items() if v}
    return panel.sealer.seal(json.dumps(values)) if values else None


def own_secret(panel: Any, row: dict[str, Any] | None) -> dict[str, str]:
    """Token i klucz wpisane przy tym stacku (bez tokena konta Git)."""
    return {k: v for k, v in _secret(panel, row).items() if k in ("token", "ssh_key")}


def draft_env(panel: Any, row: dict[str, Any] | None) -> dict[str, str] | None:
    return _secret(panel, row).get("env")


def source(panel: Any, url: str, branch: str, account_id: int | None, own: dict[str, str]) -> AppSource:
    """Adres i dane do repozytorium. Wpisany token albo klucz ma pierwszeństwo przed kontem Git."""
    token, key = own.get("token") or None, own.get("ssh_key") or None
    account = git_accounts.get(panel, account_id)
    if account and not token and not key and url.startswith("https://") and git_accounts.repo_of(account, url):
        token = panel.sealer.unseal(account["token"])
    return AppSource(kind="git", git_url=url, git_branch=branch or "main", git_token=token, git_ssh_key=key)


def _source(panel: Any, row: dict[str, Any]) -> AppSource:
    conf = settings(row)
    return source(panel, conf["url"], conf["branch"], conf["account"], own_secret(panel, row))


def configure(panel: Any, row: dict[str, Any], *, url: str, branch: str, path: str, account_id: int | None, own: dict[str, str], auto: bool, strict: bool,
              env: dict[str, str] | None = None) -> dict[str, Any]:  # fmt: skip
    """Zapisuje repozytorium stacka. Inne repozytorium, gałąź albo plik zaczyna od nowa: bez powrotu i znanych commitów."""
    checked = StackGitSpec(git_url=url, git_branch=branch, path=path)
    if account_id and not git_accounts.repo_of(git_accounts.get(panel, account_id), url):
        raise ValueError(t("git.other_server"))
    old = row.get("git") or {}
    fresh = {"url": checked.git_url, "branch": checked.git_branch, "path": checked.path, "account": account_id}
    same = all(old.get(k) == v for k, v in fresh.items())
    git = {**old, **fresh, "auto": auto, "commit": None, **({} if same else {"seen": None, "sha": None, "subject": None, "poll_error": None})}
    panel.db.update("stacks", row["id"], git=git, git_secret=_seal(panel, {**own, "env": env}), strict=int(strict))
    return stack_rows.get(panel, row["id"])  # type: ignore[return-value]


# --- wdrożenie -------------------------------------------------------------------------------------------


def start(panel: Any, row: dict[str, Any], *, env: dict[str, str] | None = None, commit: str | None = None, pin: bool = False, note: str = "",
          pull: bool = False, strict: bool | None = None, seen: str | None = None) -> Job:  # fmt: skip
    """Zadanie wdrożenia. Bez `commit` idzie koniec gałęzi i kończy się powrót do starszej wersji; `pin` taki powrót zaczyna."""
    conf = settings(row)
    from_git, draft = _source(panel, row), draft_env(panel, row)
    env = draft if env is None else env
    spec = StackGitSpec(git_url=conf["url"], git_branch=conf["branch"], git_token=from_git.git_token, git_ssh_key=from_git.git_ssh_key, git_commit=commit,
                        path=conf["path"], env=env, note=note[:200], pull=pull, strict=bool(row["strict"]) if strict is None else strict)  # fmt: skip
    node = panel.node(row["node_id"])
    need_node(node or {})
    update(panel, row["id"], pending=None, **({"seen": seen} if seen else {}))

    async def work(job: Job) -> Any:
        client = panel.node_client(node)
        try:
            started = await client.put(stack_rows.api(row, "/git"), json=spec.model_dump(mode="json"))
            done = (await relay.follow_remote_job(client, started["job"]["id"], job)).get("result") or {}
        except Exception as exc:
            await _failed(panel, row, str(getattr(exc, "detail", None) or exc) or type(exc).__name__)
            raise
        values: dict[str, Any] = {"sha": done.get("sha"), "subject": done.get("subject"), "deployed_at": time.time()}
        if not commit:
            values.update(seen=done.get("sha"), commit=None)
        elif pin:
            values["commit"] = commit
        update(panel, row["id"], **values)
        if now := stack_rows.get(panel, row["id"]):
            clean = {"git_secret": _seal(panel, own_secret(panel, now))} if draft and draft_env(panel, now) == draft else {}
            panel.db.update("stacks", row["id"], last_error=None, **clean)
        return done

    job = panel.jobs.start("stack", t("jobs.title_stack", name=row["name"], node=node["name"]), work)
    panel.db.update("stacks", row["id"], last_job=job.id)
    return job


async def restored(panel: Any, row: dict[str, Any]) -> None:
    """Po przywróceniu kopii działa commit z tamtej chwili, więc nowsze czekają tak samo jak po powrocie z historii."""
    row = stack_rows.get(panel, row["id"]) or row
    if not has_repo(row):
        return
    sha = ((await panel.node_client(panel.node(row["node_id"])).get(stack_rows.api(row))).get("git") or {}).get("sha")
    if sha and sha != settings(row).get("sha"):
        update(panel, row["id"], sha=sha, subject=None, commit=sha, deployed_at=time.time())


async def _failed(panel: Any, row: dict[str, Any], message: str) -> None:
    from . import alerts
    from .notify import Message

    if stack_rows.get(panel, row["id"]):
        panel.db.update("stacks", row["id"], last_error=message[:1500])
    await alerts.event(panel, "deploy_failed", Message(t("alerts.title.deploy_failed", name=row["name"]), message[:1500], "err"))


# --- webhook ---------------------------------------------------------------------------------------------


def hook_url(panel: Any, stack_id: int) -> str | None:
    domain = str(panel.db.setting("panel_domain") or "").strip()
    return f"https://{domain}/hooks/stack/{stack_id}" if domain else None


async def connect(panel: Any, stack_id: int) -> None:
    """Webhook w repozytorium konta. Bez niego też działa, tylko z opóźnieniem do kilku minut."""
    row = stack_rows.get(panel, stack_id)
    if not has_repo(row):
        return
    conf = settings(row)
    account = git_accounts.get(panel, conf["account"])
    repo, url = git_accounts.repo_of(account, conf["url"]), hook_url(panel, stack_id)
    if not account or not repo or not conf["auto"]:
        return
    if not url:
        update(panel, stack_id, hook=None, error=t("git.no_panel_domain"))
        return
    try:
        hook = await git_accounts.ensure_hook(panel, account, repo, url, panel.sealer.unseal(row["webhook_secret"]))
        update(panel, stack_id, hook=hook, error=None)
    except git_accounts.GitError as exc:
        update(panel, stack_id, hook=None, error=t("git.hook_failed", error=exc))


async def disconnect(panel: Any, row: dict[str, Any]) -> None:
    """Usuwa webhook z repozytorium zapisanego w `row` (także już zmienionego w bazie)."""
    conf = settings(row)
    account = git_accounts.get(panel, conf["account"])
    repo = git_accounts.repo_of(account, conf.get("url"))
    if account and repo and conf.get("hook"):
        try:
            await git_accounts.drop_hook(panel, account, repo, conf["hook"])
        except ERRORS as exc:
            logger.info(f"webhook stacka {row['name']}: {exc}")
    update(panel, row["id"], hook=None, hook_ok_at=None)


async def rehook(panel: Any, before: dict[str, Any], stack_id: int) -> None:
    """Po zmianie ustawień: stary webhook znika, gdy zmieniło się repozytorium, konto albo automat jest wyłączony."""
    after = stack_rows.get(panel, stack_id) or {}
    a, b = settings(before), settings(after)
    if a.get("hook") and (not b["auto"] or (a["account"], a["url"]) != (b["account"], b["url"])):
        await disconnect(panel, before)
    await connect(panel, stack_id)


# --- nowe commity ----------------------------------------------------------------------------------------


async def latest(panel: Any, row: dict[str, Any]) -> str | None:
    conf = settings(row)
    account = git_accounts.get(panel, conf["account"])
    if repo := git_accounts.repo_of(account, conf["url"]):
        return await git_accounts.head(panel, account, repo, conf["branch"])
    node = panel.node(row["node_id"])
    if not node or node["status"] != "paired" or not supported(node):
        return None
    heads = await panel.node_client(node).post("/api/git/heads", json=_source(panel, row).model_dump(mode="json"), timeout=100)
    return (heads.get("branches") or {}).get(conf["branch"])


def redeploy(panel: Any, row: dict[str, Any], sha: str | None) -> Job | None:
    """Wdraża koniec gałęzi; gdy stack jest zajęty, zostaje to na zaraz po bieżącym zadaniu."""
    if stack_rows.busy(panel, row):
        update(panel, row["id"], pending=sha or True)
        return None
    return start(panel, row, seen=sha)


async def check(panel: Any, row: dict[str, Any], force: bool = False) -> Job | None:
    """Czy na gałęzi jest nowy commit. Nieudany nie wdraża się w kółko: czeka na następny (albo na przycisk)."""
    try:
        sha = await latest(panel, row)
    except ERRORS as exc:
        update(panel, row["id"], checked_at=time.time(), poll_error=str(getattr(exc, "detail", None) or exc))
        if force:
            raise
        return None
    row = stack_rows.get(panel, row["id"]) or row
    conf = settings(row)
    update(panel, row["id"], checked_at=time.time(), poll_error=None, **({} if conf.get("seen") or conf.get("sha") else {"seen": sha}))
    if not sha or sha == conf.get("sha") or (not force and (sha == conf.get("seen") or not (conf.get("seen") or conf.get("sha")))):
        return None
    if conf.get("commit"):
        if force:
            raise ValueError(t("stackgit.waits"))
        return None
    if not conf["auto"] and not force:
        return None
    panel.notify(t("git.new_commit", commit=sha[:12], name=row["name"]))
    return redeploy(panel, row, sha)


async def tick(panel: Any) -> None:
    """Co minutę: odłożone wdrożenia i stacki, dla których minął czas sprawdzenia. Sama praca idzie w tle."""
    moment, due = time.time(), []
    for row in panel.db.fetchall("SELECT * FROM stacks WHERE git IS NOT NULL"):
        conf = settings(row)
        if not has_repo(row) or stack_rows.busy(panel, row):
            continue
        if conf.get("pending"):
            if conf.get("commit"):
                update(panel, row["id"], pending=None)
            else:
                try:
                    redeploy(panel, row, conf["pending"] if isinstance(conf["pending"], str) else None)
                except ERRORS as exc:
                    update(panel, row["id"], pending=None, poll_error=str(exc))
            continue
        every = git_deploy.POLL_BACKUP if conf.get("hook_ok_at") else git_deploy.POLL
        if conf["auto"] and not conf.get("commit") and moment - (conf.get("checked_at") or 0) >= every:
            due.append(row)
    if due and not any(getattr(task, "stack_poll", False) for task in git_deploy._TASKS):
        git_deploy.background(_poll(panel, due)).stack_poll = True


async def _poll(panel: Any, rows: list[dict[str, Any]]) -> None:
    gate = asyncio.Semaphore(4)

    async def one(row: dict[str, Any]) -> None:
        async with gate:
            try:
                await check(panel, row)
            except ERRORS as exc:
                logger.info(f"git {row['name']}: {exc}")

    await asyncio.gather(*(one(row) for row in rows))
