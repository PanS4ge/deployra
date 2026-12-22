"""Podatności: lista paczek ze znanymi CVE, skan na żądanie, ignorowanie, naprawa przez wdrożenie ze świeżym obrazem."""

from __future__ import annotations

import time
from typing import Any
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, Form, Request

from deployra_common.client import RemoteError
from deployra_common.errors import diag_line
from deployra_common.jobs import Job, JobFailed

from ..context import Panel, get_panel
from ..deps import current_user, require
from ..i18n import t
from ..permissions import Permission
from ..services import app_updates, checkup, deploy, relay, vulns
from ..web import redirect, refresh, render, toast

router = APIRouter(dependencies=[Depends(current_user)])
FIXABLE = ("image", "compose", "git", "runtime")


def _finding(panel: Panel, finding_id: int) -> dict:
    row = panel.db.get("vuln_findings", finding_id)
    if not row:
        raise LookupError(t("vuln.not_found"))
    return row


@router.get("/security")
def page(request: Request, job: str = "", show: str = "open", panel: Panel = Depends(get_panel)):
    show = show if show in ("open", "ignored", "muted", "resolved") else "open"
    rows = vulns.listing(panel, show)
    apps = {a["id"]: a for a in panel.db.fetchall("SELECT id, name, slug, kind, node_id, icon, domains FROM apps")}
    nodes = {n["id"]: n for n in panel.db.fetchall("SELECT id, name FROM nodes")}
    live = panel.jobs.get(job) if job else None
    return render(
        request, "security.html", title=t("vuln.title"), groups=vulns.group(rows, apps), counts=vulns.counts(vulns.listing(panel)),
        tabs={state: len(vulns.listing(panel, state)) for state in ("ignored", "muted", "resolved")}, show=show, apps=apps, nodes=nodes,
        status=vulns.status(panel), config=vulns.settings(panel), running=vulns.running(panel), job=live, fixable=FIXABLE,
        intervals=vulns.INTERVALS, severities=vulns.SEVERITIES[:4],
    )  # fmt: skip


@router.get("/security/checkup")
async def checkup_page(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_SETTINGS))):
    local = request.url.hostname in ("localhost", "127.0.0.1", "::1")
    result = await checkup.run(panel, https=local or request.url.scheme == "https")
    return render(request, "security_checkup.html", title=t("checkup.title"), result=result)


@router.post("/security/scan")
async def scan(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT))):
    if vulns.running(panel):
        return toast(t("vuln.already_running"), "warn", status=409)
    job = panel.jobs.start("security", t("vuln.job_title"), lambda job: vulns.scan(panel, job))
    return redirect(request, f"/security?job={job.id}")


@router.get("/settings/security")
def settings_page(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_SETTINGS))):
    return render(request, "settings/security.html", title=t("settings.tab_security"), tab="security", config=vulns.settings(panel),
                  muted=vulns.muted(panel), packages=sorted({(r["ecosystem"], r["package"]) for r in vulns.listing(panel)}),
                  status=vulns.status(panel), intervals=vulns.INTERVALS, severities=vulns.SEVERITIES[:4])  # fmt: skip


@router.post("/security/settings")
def save_settings(enabled: str = Form(""), interval_hours: int = Form(6), alert_severity: str = Form("high"), banner: str = Form(""),
                  panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_SETTINGS))):  # fmt: skip
    vulns.save_settings(panel, bool(enabled), interval_hours, alert_severity, bool(banner))
    return toast(t("msg.settings_saved"))


@router.post("/security/mute")
def mute(key: str = Form(...), label: str = Form(""), panel: Panel = Depends(get_panel),
         user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT_MODIFICATIONS))):  # fmt: skip
    label = label.strip() or key.rsplit(":", 1)[-1]
    vulns.mute(panel, key.strip(), label)
    return refresh(t("vuln.muted_msg", name=label))


@router.post("/security/unmute")
def unmute(key: str = Form(...), panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT_MODIFICATIONS))):
    vulns.unmute(panel, key)
    return refresh(t("vuln.unmuted_msg"))


@router.post("/security/snooze")
def snooze(panel: Panel = Depends(get_panel)):
    panel.db.set_setting("vuln_banner_snooze", time.time() + 24 * 3600)
    return toast(t("vuln.snoozed"))


def _ignore(panel: Panel, row: dict) -> None:
    panel.db.update("vuln_findings", row["id"], status="ignored", ignored_ids=[e["id"] for e in row.get("vulns") or []])
    vulns.silence(panel, row["id"])


def _picked(form: Any) -> list[int]:
    """Zaznaczone grupy (aplikacja albo kontener) — każda to lista ID pozycji, np. "3,7,9"."""
    return [int(part) for value in form.getlist("ids") for part in str(value).split(",") if part.strip().isdigit()]


@router.post("/security/ignore-many")
async def ignore_many(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT_MODIFICATIONS))):
    rows = [r for r in (panel.db.get("vuln_findings", i) for i in _picked(await request.form())) if r and r["status"] == "open"]
    for row in rows:
        _ignore(panel, row)
    return refresh(t("vuln.ignored_many", count=len(rows)))


@router.post("/security/{finding_id}/ignore")
def ignore(finding_id: int, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT_MODIFICATIONS))):
    row = _finding(panel, finding_id)
    _ignore(panel, row)
    return refresh(t("vuln.ignored_msg", package=row["package"]))


@router.post("/security/{finding_id}/restore")
def restore(finding_id: int, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT_MODIFICATIONS))):
    row = _finding(panel, finding_id)
    if row["status"] == "ignored":
        panel.db.update("vuln_findings", row["id"], status="open", ignored_ids=[])
    return refresh()


def _busy(panel: Panel, app: dict) -> bool:
    current = panel.jobs.get(app.get("last_job") or "")
    return app["status"] == "deploying" and bool(current) and not current.done


def _image_changes(panel: Panel, app: dict) -> dict[str, str]:
    """Obrazy z poprawką znalezione przy skanie (poprawka dopiero w nowszej gałęzi): {obecny obraz: nowy}."""
    rows = [r for r in vulns.listing(panel, "open", app["id"]) if r.get("suggest")]
    if app["kind"] == "image":
        current = deploy.load(panel, app)[0].source.image or ""
        return {current: _highest(r["suggest"] for r in rows)} if rows and current else {}
    if app["kind"] == "compose":
        return {image: _highest(r["suggest"] for r in rows if r["image"] == image) for image in {r["image"] for r in rows if r.get("image")}}
    return {}


def _highest(images: Any) -> str:
    return sorted(set(images), key=lambda image: vulns.vkey(image.rsplit(":", 1)[-1]))[-1]


def _container_target(row: dict) -> bool:
    """Zwykły kontener (spoza aplikacji), który węzeł umie podmienić w miejscu na nowszym obrazie."""
    plain = not row["app_id"] and row.get("owner") != "deployra" and row["endpoint"] == "local" and bool(row["container"])
    return plain and not vulns.local_image(row.get("image"))


async def _fix_container(panel: Panel, job: Job, row: dict) -> None:
    """Ten sam kontener (nazwa, porty, wolumeny, sieci) na świeżym albo nowszym obrazie; nie wstanie — wraca stary."""
    node = panel.node(row["node_id"])
    if not node:
        raise JobFailed(t("msg.app_node_missing"))
    suggested = [r["suggest"] for r in vulns.listing(panel) if r.get("suggest") and vulns.target_key(r) == vulns.target_key(row)]
    image = _highest(suggested) if suggested else row["image"]
    if image != row["image"]:
        job.log(t("vuln.switching_image", old=row["image"], new=image))
    path = f"/api/containers/{quote(row['container'], safe='')}/update"
    await relay.start_and_follow(panel.node_client(node), path, {"image": image, "cleanup": True}, job, "  ")


def _fix_job(panel: Panel, apps: list[dict], containers: list[dict] | None = None):
    """Aplikacje po kolei: wdrożenie ze świeżo pobranym obrazem (środowisko „z plików” budowane od nowa), potem zwykłe
    kontenery (podmiana w miejscu), na końcu jeden ponowny skan. Nieudana pozycja nie zatrzymuje reszty. Co zostało
    w tej samej wersji, dostaje znacznik — panel mówi wtedy wprost, że poprawki jeszcze nie ma."""
    containers = containers or []
    total = len(apps) + len(containers)

    async def work(job: Job) -> dict:
        done, failed = [], []
        keys = {f"app:{a['id']}" for a in apps} | {vulns.target_key(c) for c in containers}
        before = [r for r in vulns.listing(panel) if vulns.target_key(r) in keys]
        for index, app in enumerate(apps, 1):
            if total > 1:
                job.log(t("vuln.fix_step", index=index, count=total, name=app["name"]))
            changes = _image_changes(panel, app)
            for old, new in changes.items():
                job.log(t("vuln.switching_image", old=old, new=new))
            app_updates.apply_versions(panel, panel.db.get("apps", app["id"]), changes)
            try:
                await deploy.run(panel, job, app["id"], refresh=True, verify=bool(changes), cleanup=True)
                done.append(app["name"])
            except (JobFailed, LookupError) as exc:
                if changes:  # nowa wersja nie wstała albo nie odpowiada — w ustawieniach aplikacji wraca stary obraz
                    app_updates.apply_versions(panel, panel.db.get("apps", app["id"]), {new: old for old, new in changes.items()})
                    job.log(t("vuln.switch_reverted", image=", ".join(changes)))
                failed.append(app["name"])
                if total == 1:
                    raise
                job.log(f"✖ {app['name']}: {exc}")
                job.log(diag_line(exc, panel.jobs.origin, job.kind))
        for index, row in enumerate(containers, len(apps) + 1):
            if total > 1:
                job.log(t("vuln.fix_step", index=index, count=total, name=row["label"]))
            try:
                await _fix_container(panel, job, row)
                done.append(row["label"])
            except (JobFailed, LookupError, RemoteError, httpx.HTTPError) as exc:
                failed.append(row["label"])
                if total == 1:
                    raise
                job.log(f"✖ {row['label']}: {exc}")
                job.log(diag_line(exc, panel.jobs.origin, job.kind))
        job.log(t("vuln.rescan"))
        scanned = False
        try:
            await vulns.scan(panel, job)  # błąd OSV skan zapisuje w logu sam
            scanned = True
        except LookupError as exc:  # skan już trwa — wdrożenia i tak się udały
            job.log(str(exc))
        except JobFailed:
            pass
        for app in apps:  # świeży obraz nie pomógł — poprawka jest dopiero w nowszej gałęzi (np. PHP 8.0 → 8.2)
            for row in vulns.listing(panel, "open", app["id"]):
                if vulns.stuck(row):
                    job.log("⚠ " + t("vuln.needs_branch", name=app["name"], package=row["package"], version=row["version"], fixed=row["fixed"]))
        if scanned:
            left = vulns.attempted(panel, [r for r in before if r["label"] not in failed])
            job.log(t("vuln.fix_summary", fixed=len(before) - len(left), left=len(left)))
            for row in left[:20]:
                job.log(f"  • {row['label']}: {row['package']} {row['version']} — " + t("vuln.still_there"))
        if failed:
            raise JobFailed(t("vuln.fix_partial", failed=", ".join(failed), done=len(done)))
        return {"fixed": done}

    return work


@router.post("/security/fix-many")
async def fix_many(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT))):
    """Zaznaczone aplikacje i zwykłe kontenery naprawiane po kolei w jednym zadaniu."""
    apps: dict[int, dict] = {}
    containers: dict[str, dict] = {}
    for finding_id in _picked(await request.form()):
        row = panel.db.get("vuln_findings", finding_id)
        app = panel.db.get("apps", row["app_id"]) if row and row["app_id"] and row.get("owner") != "deployra" else None
        if app and app["kind"] in FIXABLE and not _busy(panel, app):
            apps.setdefault(app["id"], app)
        elif row and _container_target(row):
            containers.setdefault(vulns.target_key(row), row)
    if not apps and not containers:
        return toast(t("vuln.cant_fix"), "warn", status=400)
    job = panel.jobs.start("deploy", t("vuln.fix_many_job", count=len(apps) + len(containers)),
                           _fix_job(panel, list(apps.values()), list(containers.values())))  # fmt: skip
    return redirect(request, f"/security?job={job.id}")


@router.post("/security/{finding_id}/fix")
async def fix(request: Request, finding_id: int, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT))):
    """Wdrożenie aplikacji ze świeżo pobranym obrazem (środowisko „z plików” budowane od nowa), potem ponowny skan."""
    row = _finding(panel, finding_id)
    if row.get("owner") == "deployra":  # obraz Deployry łata nowe wydanie, nie zmiana obrazu aplikacji
        return toast(t("vuln.deployra_own"), "warn", status=400)
    app = panel.db.get("apps", row["app_id"]) if row["app_id"] else None
    if _container_target(row):
        job = panel.jobs.start("deploy", t("vuln.fix_job", name=row["label"]), _fix_job(panel, [], [row]))
        return redirect(request, f"/security?job={job.id}")
    if not app or app["kind"] not in FIXABLE:
        return toast(t("vuln.cant_fix"), "warn", status=400)
    if _busy(panel, app):
        return toast(t("msg.deploy_running"), "warn", status=409)
    job = panel.jobs.start("deploy", t("vuln.fix_job", name=app["name"]), _fix_job(panel, [app]))
    return redirect(request, f"/apps/{app['id']}?job={job.id}")
