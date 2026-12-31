"""Aktualizacje obrazów zwykłych stacków: ten sam sposób sprawdzania i te same tryby co przy aplikacjach (`app_updates`).

Nowy build tagu nakłada akcja `update` węzła, a nową wersję wpis w pliku compose. W stacku z repozytorium pliku nie zmieniamy, więc
o nowej wersji tylko mówimy. Gdy nowe kontenery nie wstaną, węzeł sam wraca do poprzednich, a taka aktualizacja nie próbuje się
sama drugi raz.
"""

from __future__ import annotations

import time
from typing import Any

import httpx
from loguru import logger

from deployra_common.client import RemoteError
from deployra_common.jobs import Job, JobFailed
from deployra_common.schemas import StackSpec

from ..i18n import t
from . import app_updates, relay, stack_check, stack_git, stack_rows

Key = tuple[int, str, str]  # węzeł, endpoint, nazwa


async def collect(panel: Any, node: dict[str, Any], data: dict[str, Any]) -> tuple[dict[Key, list[dict]], set[tuple[int, str]]]:
    """(kontenery stacków zarządzanych z panelu, sprawdzone endpointy). Cudzych stacków, w tym samej Deployry, nie ruszamy."""
    if not stack_check.supported(node):
        return {}, set()
    apps = {a["slug"] for a in panel.db.fetchall("SELECT slug FROM apps WHERE node_id = ?", [node["id"]])}
    found: dict[Key, list[dict]] = {}
    checked = set()
    for ep in data.get("endpoints") or []:
        if ep.get("error"):
            continue
        groups: dict[str, list[dict]] = {}
        for c in ep.get("containers") or []:
            if c.get("stack") and not c.get("app") and c["stack"] not in apps and c.get("digests") and app_updates.parse_ref(c.get("image") or ""):
                groups.setdefault(c["stack"], []).append(c)
        if groups:
            try:
                managed = {s["name"] for s in await panel.node_client(node).get(f"/api/stacks?ep={ep['id']}") if s.get("managed")}
            except (RemoteError, httpx.HTTPError):
                continue
            found.update({(node["id"], ep["id"], name): items for name, items in groups.items() if name in managed})
        checked.add((node["id"], ep["id"]))
    return found, checked


def store(panel: Any, updates: dict[Key, list[dict]], checked: set[tuple[int, str]]) -> list[tuple[dict, list[dict]]]:
    """Zapis dostępnych aktualizacji; zwraca te, o których jeszcze nie powiadomiliśmy."""
    moment, events = time.time(), []
    for key, items in updates.items():
        row, sig = stack_rows.ensure(panel, *key), app_updates.signature(items)
        panel.db.update("stacks", row["id"], items=items, checked_at=moment, notified=sig)
        if sig not in (row.get("notified"), row.get("ignored")):
            events.append((row, items))
    for row in panel.db.fetchall("SELECT * FROM stacks WHERE items IS NOT NULL"):
        if (row["node_id"], row["ep"]) in checked and (row["node_id"], row["ep"], row["name"]) not in updates:
            panel.db.update("stacks", row["id"], items=None, checked_at=moment, notified=None)
    return events


def available(row: dict[str, Any] | None) -> list[dict]:
    return [] if not row or app_updates.is_ignored(row) else row.get("items") or []


def _as_app(row: dict[str, Any]) -> dict[str, Any]:
    return {"kind": "git" if stack_git.has_repo(row) else "compose", "update_policy": row.get("update_policy")}


def plan(panel: Any, row: dict[str, Any], auto: bool = False) -> dict[str, str] | None:
    return app_updates.plan(panel, _as_app(row), available(row), app_updates.settings(panel), auto)


def notice(panel: Any, row: dict[str, Any] | None) -> dict[str, Any] | None:
    """Pasek na stronie stacka i strzałka na liście; None, gdy nie ma czego pokazać."""
    items = available(row)
    if not row or not items or app_updates.policy(panel, row) == "off":
        return None
    return {"lines": [app_updates.describe(i) for i in items], "auto": app_updates.policy(panel, row) == "auto", "can": plan(panel, row) is not None,
            "label": app_updates.short(items[0])}  # fmt: skip


def set_policy(panel: Any, stack_id: int, value: str) -> None:
    if value not in app_updates.POLICIES:
        raise ValueError(t("appupd.bad_settings"))
    panel.db.update("stacks", stack_id, update_policy=value or None)


async def notify(panel: Any, events: list[tuple[dict, list[dict]]]) -> None:
    from . import alerts
    from .notify import Message

    config = app_updates.settings(panel)
    for row, items in events:
        mode = app_updates.policy(panel, row, config)
        if mode == "off" or (mode == "auto" and app_updates._auto_covers(_as_app(row), items, config)):
            continue
        await alerts.event(panel, "app_update", Message(t("appupd.notify_title", name=row["name"]), "\n".join(app_updates.describe(i) for i in items), "info",
                                                        data={"app": row["name"], "images": [i["image"] for i in items]}))  # fmt: skip


# --- aktualizacja ---------------------------------------------------------------------------------------


async def apply(panel: Any, job: Job, row: dict[str, Any], changes: dict[str, str]) -> None:
    node = panel.node(row["node_id"])
    if not node:
        raise JobFailed(t("msg.pick_paired_node"))
    client = panel.node_client(node)
    if changes:
        stack = await client.get(stack_rows.api(row))
        text = app_updates.retag(stack["compose"], changes)
        if text == stack["compose"]:  # np. `image: nginx:${WERSJA}`
            raise JobFailed(t("appupd.tag_not_found", images=", ".join(changes)))
        for old, new in changes.items():
            job.log(t("appupd.log_tag", old=old, new=new))
        spec = StackSpec(compose=text, env=stack["env"], note=", ".join(changes.values())[:200], rollback=True)
        started = await client.put(stack_rows.api(row, "?pull=true"), json=spec.model_dump())
    else:
        started = await client.post(stack_rows.api(row, "/update"))
    await relay.follow_remote_job(client, started["job"]["id"], job)
    fresh = stack_rows.get(panel, row["id"])
    if fresh:
        left = [{**i, "build": False} for i in fresh.get("items") or [] if i.get("versions") and i["image"] not in changes]
        panel.db.update("stacks", row["id"], items=left or None)


def start(panel: Any, row: dict[str, Any], changes: dict[str, str]) -> Job:
    if stack_rows.busy(panel, row):
        raise ValueError(t("stackgit.busy"))
    job = panel.jobs.start("stack", t("appupd.one_job", name=row["name"]), lambda job: apply(panel, job, row, changes))
    panel.db.update("stacks", row["id"], last_job=job.id)
    return job


async def auto_update(panel: Any, job: Any = None) -> list[str]:
    """Stacki w trybie „auto”, po kolei w jednym zadaniu."""
    config, todo = app_updates.settings(panel), []
    for row in panel.db.fetchall("SELECT * FROM stacks WHERE items IS NOT NULL"):
        pinned = stack_git.has_repo(row) and stack_git.settings(row).get("commit")
        if app_updates.policy(panel, row, config) == "auto" and not pinned and not stack_rows.busy(panel, row):
            changes = plan(panel, row, auto=True)
            if changes is not None:
                todo.append((row, changes))
    if not todo:
        return []
    started = job or panel.jobs.start("stack", t("appupd.auto_stacks_job"), lambda run: _all(panel, run, todo))
    for row, _ in todo:  # od razu zajęte, żeby nikt nie ruszył ich drugi raz
        panel.db.update("stacks", row["id"], last_job=started.id)
    if job:
        return await _all(panel, job, todo)
    logger.info(f"Automatyczne aktualizacje stacków: {len(todo)} (zadanie {started.id})")
    return [row["name"] for row, _ in todo]


async def _all(panel: Any, job: Job, todo: list[tuple[dict, dict[str, str]]]) -> list[str]:
    from . import alerts
    from .notify import Message

    done = []
    for row, changes in todo:
        job.log(t("appupd.log_auto", name=row["name"]))
        try:
            await apply(panel, job, row, changes)
        except (JobFailed, LookupError, RemoteError, httpx.HTTPError) as exc:
            message = str(getattr(exc, "detail", None) or exc)
            job.log(f"✖ {row['name']}: {message}")
            if stack_rows.get(panel, row["id"]):  # ten sam obraz nie wstałby i za 12 godzin; wróci, gdy pojawi się nowszy
                panel.db.update("stacks", row["id"], ignored=app_updates.signature(row["items"]))
            await alerts.event(panel, "deploy_failed", Message(t("alerts.title.deploy_failed", name=row["name"]), message[:1500], "err"))
            continue
        done.append(row["name"])
        text = ", ".join(f"{old} → {new}" for old, new in changes.items()) or t("appupd.fresh_image")
        await alerts.event(panel, "app_update", Message(t("appupd.updated_title", name=row["name"]), text, "ok", data={"app": row["name"]}))
    return done
