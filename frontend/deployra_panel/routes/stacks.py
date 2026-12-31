"""Stacki docker-compose na węźle: lista, strona stacka (usługi, plik, logi, historia) i podgląd pliku na żywo."""

from __future__ import annotations

import asyncio
import difflib
import re
from datetime import datetime
from typing import Any
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import Response
from pydantic import ValidationError

from deployra_common import hostaccess
from deployra_common.client import RemoteError
from deployra_common.jobs import Job
from deployra_common.schemas import StackSpec

from ..context import Panel, get_panel
from ..deps import current_user, node_or_404, require, require_any
from ..i18n import t
from ..permissions import Permission, has
from ..services import app_updates, deploy, relay, stack_check, stack_files, stack_git, stack_rows, stack_updates, volume_backups
from ..web import dt, host_access_denied, redirect, render, toast
from .docker import _client, _errors, _kv_lines, _p, app_slugs, ep_param, relay_job

router = APIRouter(dependencies=[Depends(current_user)])

NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")  # jak w węźle
SAMPLE = 'services:\n  web:\n    image: nginx:alpine\n    restart: unless-stopped\n    ports:\n      - "20080:80"\n'
VERBS = ("up", "update", "restart", "stop", "start", "down", "pull")
OLD_VERBS = ("restart", "stop", "start", "down", "pull")  # starszy węzeł, tylko cały stack
LOG_TAILS = (100, 300, 1000)
MAX_LOG_LINES = 2000
_see = require_any(Permission.ALLOW_DEPLOYMENT, Permission.ALLOW_MODIFY_DOCKERS)  # compose i .env = hasła


def _app_id(panel: Panel, node: dict, name: str, ep: str) -> int | None:
    """Aplikacja compose o tej nazwie: jej stackiem zarządza strona aplikacji (tu zapis zgubiłby jej port i domenę)."""
    app = panel.db.fetchone("SELECT * FROM apps WHERE node_id = ? AND slug = ?", [node["id"], name])
    return app["id"] if app and app["kind"] == "compose" and deploy.load(panel, app)[0].endpoint == ep else None


def stack_name(name: str, node: dict = Depends(node_or_404), ep: str = Depends(ep_param), panel: Panel = Depends(get_panel)) -> str:
    if not NAME.match(name):
        raise HTTPException(404, t("convert.no_stack"))
    if _app_id(panel, node, name, ep):
        raise HTTPException(409, t("stacks.is_app", name=name))
    return name


def _env_text(env: dict[str, str], hide_profiles: bool) -> str:
    return "".join(f"{k}={v}\n" for k, v in env.items() if not (hide_profiles and k == stack_check.PROFILES_VAR))


def _form_env(text: str, profiles: list[str]) -> dict[str, str]:
    """Zmienne z pola .env i profile z przełączników; profil wpisany w .env ręcznie ma pierwszeństwo."""
    env = _kv_lines(text)
    if profiles and not env.get(stack_check.PROFILES_VAR):
        env[stack_check.PROFILES_VAR] = ",".join(profiles)
    return env


def _file_form(node: dict, stack: dict[str, Any], **extra: Any) -> dict[str, Any]:
    """Wszystko, czego potrzebuje formularz pliku (nowy stack i zakładka „Plik”)."""
    ready = stack_check.supported(node)
    chosen = stack_check.split_profiles(stack["env"].get(stack_check.PROFILES_VAR)) if ready else []
    saved = extra.get("saved")
    env = {k: v for k, v in stack["env"].items() if not (ready and k == stack_check.PROFILES_VAR)}
    return {"stack": stack, "env_text": _env_text(stack["env"], ready), "report": stack_check.look(stack["compose"], env, chosen, saved), "ready": ready,
            "since": stack_check.since_text(), "files_since": None if stack_files.supported(node) else stack_files.since_text(), **extra}  # fmt: skip


@router.get("/nodes/{node_id}/stacks")
async def stacks(request: Request, node: dict = Depends(node_or_404), ep: str = Depends(ep_param), panel: Panel = Depends(get_panel)):
    items = await _client(panel, node).get(_p("/api/stacks", ep))
    known = stack_rows.of_node(panel, node["id"], ep)
    waiting = [row for name, row in known.items() if stack_git.has_repo(row) and name not in {s["name"] for s in items}]  # pierwsze wdrożenie się nie udało
    return render(request, "nodes/stacks.html", title=f"{node['name']} · {t('stacks.crumb')}", node=node, tab="stacks", items=items, known=known, waiting=waiting,
                  updates={name: found for name, row in known.items() if (found := stack_updates.notice(panel, row))},
                  apps=app_slugs(panel, node["id"]), ready=stack_check.supported(node), since=stack_check.since_text())  # fmt: skip


@router.get("/nodes/{node_id}/stacks/new")
async def stack_new(request: Request, copy: str = "", source: str = "", edit: str = "", node: dict = Depends(node_or_404), ep: str = Depends(ep_param), panel: Panel = Depends(get_panel),
                    user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT))):  # fmt: skip
    """`copy` — nazwa stacka, z którego bierzemy plik i zmienne (bez danych). `source=git` — z repozytorium, `edit` — zmiana repozytorium stacka."""
    like = stack_rows.find(panel, node["id"], ep, edit or copy) if NAME.match(edit or copy) else None
    if source == "git" or stack_git.has_repo(like):
        return await _git_form(request, panel, node, ep, like if stack_git.has_repo(like) else None, bool(edit))
    stack = {"name": "", "compose": SAMPLE, "env": {}}
    if copy and NAME.match(copy):
        source = await _client(panel, node).get(_p(f"/api/stacks/{copy}", ep))
        stack = {**source, "name": f"{copy[:58]}-2"}
    return render(request, "nodes/stack_new.html", title=t("stacks.new"), node=node, tab="stacks", copied=copy if stack["name"] else "",
                  **_file_form(node, stack, new=True, saved=None))  # fmt: skip


async def _git_form(request: Request, panel: Panel, node: dict, ep: str, like: dict[str, Any] | None, edit: bool) -> Response:
    stored: dict[str, Any] = {"compose": "", "env": {}}
    if like:
        try:
            stored = await _client(panel, node).get(stack_rows.api(like))
        except RemoteError as exc:  # pierwsze wdrożenie się nie udało, więc węzeł jeszcze go nie zna
            if exc.status != 404:
                raise
        if edit:
            stored["env"] = stack_git.draft_env(panel, like) or stored["env"]
    name = (like["name"] if edit else f"{like['name'][:58]}-2") if like else ""
    form = _file_form(node, {"name": name, "compose": stored["compose"], "env": stored["env"]}, new=True, saved=None)
    return render(request, "nodes/stack_git_new.html", title=name if edit else t("stacks.new"), node=node, tab="stacks", like=like, edit=edit and bool(like),
                  conf=stack_git.settings(like) if like else {}, own=stack_git.own_secret(panel, like),
                  git_since=None if stack_git.supported(node) else stack_git.since_text(), **form)  # fmt: skip


@router.post("/nodes/{node_id}/stacks/check")
def stack_preview(request: Request, compose: str = Form(""), env: str = Form(""), profiles: list[str] = Form([]), saved_compose: str = Form(""),
                  saved_env: str = Form(""), node: dict = Depends(node_or_404), user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT))):  # fmt: skip
    """Podgląd pliku przy pisaniu; węzła nie pytamy."""
    bad_env = None
    try:
        values = _kv_lines(env)
    except ValueError as exc:
        values, bad_env = {}, str(exc)
    saved = None
    if saved_compose:
        try:
            saved = {"compose": saved_compose.replace("\r\n", "\n"), "env": _kv_lines(saved_env)}
        except ValueError:
            pass
    report = stack_check.look(compose.replace("\r\n", "\n"), values, profiles, saved)
    if bad_env:
        report["problems"].insert(0, bad_env)
    return render(request, "nodes/_stack_check.html", node=node, report=report, ready=stack_check.supported(node), since=stack_check.since_text())


@router.post("/nodes/{node_id}/stacks/save")
async def stack_save(request: Request, name: str = Form(...), compose: str = Form(...), env: str = Form(""), pull: str = Form(""),
                     profiles: list[str] = Form([]), note: str = Form(""), rollback: str = Form(""),
                     node: dict = Depends(node_or_404), ep: str = Depends(ep_param), panel: Panel = Depends(get_panel),
                     user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT))):  # fmt: skip
    name = name.strip().lower()
    if _app_id(panel, node, name, ep):
        return toast(t("stacks.is_app", name=name), "err", status=409)
    row = stack_rows.find(panel, node["id"], ep, name)
    if stack_git.has_repo(row):  # plik jest w repozytorium, tutaj zmieniają się tylko zmienne
        try:
            return _deploy_git(request, panel, user, row, _form_env(env, profiles), note=note.strip(), pull=bool(pull))
        except ValueError as exc:
            return toast(str(exc), "err", status=400)
    try:
        spec = StackSpec(compose=compose.replace("\r\n", "\n"), env=_form_env(env, profiles), note=note.strip()[:200], rollback=bool(rollback))
    except (ValidationError, ValueError) as exc:
        return toast(_errors(exc) if isinstance(exc, ValidationError) else str(exc), "err", status=400)
    return await _deploy(request, panel, node, ep, user, name, spec, bool(pull), stack_files.chosen(await request.form()))


async def _deploy(request: Request, panel: Panel, node: dict, ep: str, user: dict, name: str, spec: StackSpec, pull: bool = False,
                  files: list[Any] | None = None) -> Response:  # fmt: skip
    if denied := host_access_denied(user, hostaccess.compose_problems(spec.compose, spec.env)):
        return denied
    report = stack_check.look(spec.compose, spec.env)
    if report["error"]:
        return toast(report["error"], "err", status=400)
    if taken := await _port_clash(panel, node, name, stack_check.host_ports(report)):
        return taken
    try:  # pliki przed wdrożeniem: `build: .` i `./conf` muszą już leżeć na węźle
        await stack_files.send(panel, node, name, files or [], spec.compose, ep)
    except ValueError as exc:
        return toast(str(exc), "err", status=400)
    except RemoteError as exc:
        return toast(str(exc.detail), "err", status=400)
    job = relay_job(panel, node, t("jobs.title_stack", name=name, node=node["name"]), "PUT", _p(f"/api/stacks/{name}?pull={'true' if pull else 'false'}", ep),
                    spec.model_dump())  # fmt: skip
    return redirect(request, f"/jobs/{job.id}")


def strict_for(user: dict, row: dict[str, Any]) -> bool:
    """Osoba bez dostępu do hosta nie wdroży ręcznie pliku, który go wymaga, choćby stack miał na to zgodę administratora."""
    return bool(row["strict"]) or not has(user, Permission.ALLOW_DOCKER_HOST)


def _deploy_git(request: Request, panel: Panel, user: dict, row: dict[str, Any], env: dict[str, str], *, note: str, pull: bool = False, back_to: str | None = None) -> Response:
    """Stack z repozytorium: ten sam commit z nowymi zmiennymi albo powrót do commita z historii."""
    if stack_rows.busy(panel, row):
        return toast(t("stackgit.busy"), "err", status=409)
    commit = back_to or stack_git.settings(row).get("sha")
    job = stack_git.start(panel, row, env=env, commit=commit, pin=bool(back_to), note=note, pull=pull, strict=strict_for(user, row))
    return redirect(request, f"/jobs/{job.id}")


async def _port_clash(panel: Panel, node: dict, name: str, wanted: list[int]) -> Response | None:
    taken = await port_clash(panel, node, name, wanted)
    return toast(taken, "err", status=409) if taken else None


async def port_clash(panel: Panel, node: dict, name: str, wanted: list[int]) -> str | None:
    """Port hosta zajęty przez kogoś spoza tego stacka → komunikat; węzeł, który nie odpowiada, nie blokuje zapisu."""
    if not wanted:
        return None
    try:
        occupied = (await _client(panel, node).get("/api/ports")).get("ports", [])
    except (RemoteError, httpx.HTTPError):
        return None
    for port in wanted:
        for used in occupied:
            owner = used.get("owner") or ""
            if used.get("port") == port and owner != name and not owner.startswith((f"{name}_", f"{name}-")):
                return t("msg.port_collision_compose", port=port, owner=owner or "system")
    return None


# --- strona stacka ------------------------------------------------------------------------


@router.get("/nodes/{node_id}/stacks/{name}")
async def stack_page(request: Request, name: str, node: dict = Depends(node_or_404), ep: str = Depends(ep_param), panel: Panel = Depends(get_panel),
                     user: dict = Depends(_see)):  # fmt: skip
    if not NAME.match(name):
        raise HTTPException(404, t("convert.no_stack"))
    if app_id := _app_id(panel, node, name, ep):
        return redirect(request, f"/apps/{app_id}")
    row = stack_rows.find(panel, node["id"], ep, name)
    from_git = stack_git.has_repo(row)
    try:
        stack = await _client(panel, node).get(_p(f"/api/stacks/{name}", ep))
    except RemoteError as exc:
        if exc.status != 404 or not from_git or not has(user, Permission.ALLOW_DEPLOYMENT):
            raise
        return redirect(request, f"/nodes/{node['id']}/stacks/new?edit={name}&ep={ep}")
    saved = {"compose": stack["compose"], "env": stack["env"]}
    return render(request, "nodes/stack.html", title=name, node=node, tab="stacks", log_tails=LOG_TAILS, row=row,
                  news=stack_updates.notice(panel, row), policy=(row or {}).get("update_policy") or "", default_mode=app_updates.settings(panel)["mode"],
                  backups=ep == "local" and deploy.node_since(node, volume_backups.SINCE),
                  git=stack_git.settings(row) if from_git else None,
                  stack_dir_files={"files": [], "more": False} if from_git else await stack_files.listing(panel, node, name, ep), **_file_form(node, stack, new=False, saved=saved))  # fmt: skip


@router.get("/nodes/{node_id}/stacks/{name}/services")
async def stack_services(request: Request, name: str = Depends(stack_name), node: dict = Depends(node_or_404), ep: str = Depends(ep_param),
                         panel: Panel = Depends(get_panel), user: dict = Depends(_see)):  # fmt: skip
    """Usługi z pliku razem z tym, co naprawdę działa na węźle."""
    client = _client(panel, node)
    stack, containers = await asyncio.gather(client.get(_p(f"/api/stacks/{name}", ep)), client.get(_p("/api/containers", ep)))
    report = stack_check.look(stack["compose"], stack["env"])
    mine: dict[str, list[dict]] = {}
    for c in containers or []:
        if c.get("stack") == name:
            mine.setdefault(c.get("service") or c["name"], []).append(c)
    rows = [{**s, "containers": mine.pop(s["name"], [])} for s in report["services"]]
    rows += [{"name": left, "image": found[0].get("image"), "profiles": [], "on": True, "ports": [], "needs": [], "containers": found, "stray": True}
             for left, found in mine.items()]  # fmt: skip
    up = sum(1 for r in rows if any(c.get("state") == "running" for c in r["containers"]))
    return render(request, "nodes/_stack_services.html", node=node, name=name, rows=rows, up=up, expected=sum(1 for r in rows if r["on"]), error=report["error"],
                  ready=stack_check.supported(node))  # fmt: skip


@router.get("/nodes/{node_id}/stacks/{name}/logs")
async def stack_logs(request: Request, tail: int = 300, q: str = "", name: str = Depends(stack_name),
                     node: dict = Depends(node_or_404), ep: str = Depends(ep_param), panel: Panel = Depends(get_panel),
                     user: dict = Depends(require(Permission.ALLOW_SEEKING_CONTAINER))):  # fmt: skip
    """Logi wszystkich usług w jednym oknie, ułożone według czasu."""
    tail = tail if tail in LOG_TAILS else 300
    names, lines = await collect_logs(_client(panel, node), name, ep, tail, request.query_params.getlist("service"))
    if needle := q.strip().lower():
        lines = [line for line in lines if needle in line[2].lower()]
    return render(request, "nodes/_stack_logs.html", lines=[(_ts(stamp), service, text) for stamp, service, text in lines[-MAX_LOG_LINES:]],
                  color={n: i % 6 for i, n in enumerate(names)}, q=q.strip())  # fmt: skip


async def collect_logs(client: Any, name: str, ep: str, tail: int, picked: list[str]) -> tuple[list[str], list[tuple[str, str, str]]]:
    """Nazwy usług i linie (czas, usługa, tekst) ułożone według czasu."""
    containers = [c for c in await client.get(_p("/api/containers", ep)) or [] if c.get("stack") == name]
    names = sorted({c.get("service") or c["name"] for c in containers})
    chosen = [c for c in containers if not picked or (c.get("service") or c["name"]) in picked]

    async def one(c: dict) -> list[tuple[str, str, str]]:
        try:
            got = await client.get(_p(f"/api/containers/{c['id']}/logs?tail={tail}&timestamps=true", ep))
        except (RemoteError, httpx.HTTPError) as exc:
            return [("", c.get("service") or c["name"], f"⚠ {exc}")]
        return _stamped(got.get("lines") or [], c.get("service") or c["name"])

    lines = [line for part in await asyncio.gather(*(one(c) for c in chosen)) for line in part]
    lines.sort(key=lambda line: line[0])
    return names, lines


_STAMP = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z) ?(.*)$", re.DOTALL)


def _stamped(lines: list[str], service: str) -> list[tuple[str, str, str]]:
    """Linie z czasem Dockera; linia bez czasu (dalszy ciąg poprzedniej) trzyma się tej nad nią."""
    out, last = [], ""
    for line in lines:
        found = _STAMP.match(line)
        if found:
            last, line = found[1], found[2]
        out.append((last, service, line))
    return out


def _ts(stamp: str) -> float | None:
    try:
        return datetime.fromisoformat(stamp[:19] + "+00:00").timestamp()
    except ValueError:
        return None


# --- historia -----------------------------------------------------------------------------


def _need_new_node(node: dict) -> None:
    if not stack_check.supported(node):
        raise HTTPException(409, t("stacks.old_node", node=node["name"], version=stack_check.since_text()))


@router.get("/nodes/{node_id}/stacks/{name}/history")
async def stack_history(request: Request, name: str = Depends(stack_name), node: dict = Depends(node_or_404), ep: str = Depends(ep_param),
                        panel: Panel = Depends(get_panel), user: dict = Depends(_see)):  # fmt: skip
    _need_new_node(node)
    items = await _client(panel, node).get(_p(f"/api/stacks/{name}/history", ep))
    return render(request, "nodes/_stack_history.html", node=node, name=name, items=items)


async def _version(panel: Panel, node: dict, name: str, version: str, ep: str) -> dict[str, Any]:
    _need_new_node(node)
    return await _client(panel, node).get(_p(f"/api/stacks/{name}/history/{quote(version, safe='')}", ep))


def _diff(old: str, new: str) -> list[tuple[str, str]]:
    """(rodzaj, linia); rodzaj: `add`, `del`, `at` (miejsce w pliku) albo pusty."""
    kinds = {"+": "add", "-": "del", "@": "at"}
    lines = list(difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="", n=2))[2:]
    return [(kinds.get(line[:1], ""), line) for line in lines]


@router.get("/nodes/{node_id}/stacks/{name}/history/{version}")
async def stack_version(request: Request, version: str, name: str = Depends(stack_name), node: dict = Depends(node_or_404), ep: str = Depends(ep_param),
                        panel: Panel = Depends(get_panel), user: dict = Depends(_see)):  # fmt: skip
    """Co zmieniłoby przywrócenie tej wersji. Ze zmiennych pokazujemy same nazwy."""
    then, now = await asyncio.gather(_version(panel, node, name, version, ep), _client(panel, node).get(_p(f"/api/stacks/{name}", ep)))
    before, after = now["env"], then["env"]
    env = {"add": sorted(after.keys() - before.keys()), "del": sorted(before.keys() - after.keys()),
           "edit": sorted(k for k in after.keys() & before.keys() if after[k] != before[k])}  # fmt: skip
    return render(request, "nodes/_stack_diff.html", lines=_diff(now["compose"], then["compose"]), env=env, same=not any(env.values()) and now["compose"] == then["compose"])


@router.post("/nodes/{node_id}/stacks/{name}/history/{version}/restore")
async def stack_restore(request: Request, version: str, name: str = Depends(stack_name), node: dict = Depends(node_or_404), ep: str = Depends(ep_param),
                        panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT))):  # fmt: skip
    then = await _version(panel, node, name, version, ep)
    row = stack_rows.find(panel, node["id"], ep, name)
    if stack_git.has_repo(row):
        if not then.get("sha"):
            return toast(t("stackgit.no_commit"), "err", status=409)
        return _deploy_git(request, panel, user, row, then["env"], note=t("stacks.restored_note", date=dt(then["at"])), back_to=then["sha"])
    spec = StackSpec(compose=then["compose"], env=then["env"], note=t("stacks.restored_note", date=dt(then["at"])), rollback=True)
    return await _deploy(request, panel, node, ep, user, name, spec)


# --- przyciski ----------------------------------------------------------------------------


@router.post("/nodes/{node_id}/stacks/{name}/{verb}")
async def stack_action(request: Request, verb: str, service: str = "", volumes: bool = False, name: str = Depends(stack_name), node: dict = Depends(node_or_404),
                       ep: str = Depends(ep_param), panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT))):  # fmt: skip
    if verb == "remove":
        if not has(user, Permission.ALLOW_DEPLOYMENT_DELETE) or (volumes and not has(user, Permission.ALLOW_DELETING_VOLUMES)):
            return toast(t("msg.no_perm_delete"), "err", status=403)
        return redirect(request, f"/jobs/{remove_stack(panel, node, name, ep, volumes).id}")
    if verb not in VERBS or (service and verb == "down"):
        raise HTTPException(404, t("convert.no_stack"))
    if service or verb not in OLD_VERBS:  # starszy węzeł pominąłby `service` i np. zrestartował cały stack
        _need_new_node(node)
    row = stack_rows.find(panel, node["id"], ep, name)
    if verb == "update" and not service and row and row.get("items"):  # po takiej aktualizacji znika też strzałka
        return redirect(request, f"/jobs/{stack_updates.start(panel, row, {}).id}")
    title = t("jobs.title_stack_action", name=f"{name} / {service}" if service else name, action=t(f"stacks.do_{verb}"))
    path = f"/api/stacks/{name}/{verb}" + (f"?service={quote(service, safe='')}" if service else "")
    job = relay_job(panel, node, title, "POST", _p(path, ep))
    return redirect(request, f"/jobs/{job.id}")


def remove_stack(panel: Panel, node: dict, name: str, ep: str, volumes: bool) -> Job:
    row, path = stack_rows.find(panel, node["id"], ep, name), _p(f"/api/stacks/{name}?volumes={'true' if volumes else 'false'}", ep)
    return _remove(panel, node, row, path) if row else relay_job(panel, node, t("jobs.title_stack_remove", name=name), "DELETE", path)


def _remove(panel: Panel, node: dict, row: dict[str, Any], path: str) -> Job:
    """Razem ze stackiem znikają jego ustawienia w panelu i webhook w repozytorium."""

    async def work(job: Job) -> Any:
        client = _client(panel, node)
        try:
            done = await relay.follow_remote_job(client, (await client.delete(path))["job"]["id"], job)
        except RemoteError as exc:
            if exc.status != 404:
                raise
            done = None  # nigdy się nie wdrożył
        if stack_git.has_repo(row):
            await stack_git.disconnect(panel, row)
        stack_rows.forget(panel, row)
        return done

    return panel.jobs.start("node", t("jobs.title_stack_remove", name=row["name"]), work)
