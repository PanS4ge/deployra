"""Zamiana na aplikację Deployry: zwykłe kontenery i całe stacki postawione poza listą aplikacji."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import ValidationError

from deployra_common.client import RemoteError
from deployra_common.schemas import AppSpec, VolumeMount

from ..context import Panel, get_panel
from ..deps import current_user, node_or_404, require
from ..i18n import t
from ..permissions import Permission
from ..services import deploy, stack_git, stack_rows
from ..web import host_access_denied, redirect, render, toast
from .apps import _errors, _lines, host_problems, slugify
from .docker import _kv_lines, _p, ep_param

router = APIRouter(dependencies=[Depends(current_user)])
_STACK = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")  # jak w węźle
_SLUG = re.compile(r"^[a-z0-9]([a-z0-9-]{0,38}[a-z0-9])?$")


def _since() -> str:
    return ".".join(map(str, deploy.CONVERT_SINCE))


def _ready(node: dict[str, Any]) -> dict[str, Any]:
    if node["status"] != "paired":
        raise HTTPException(404, t("msg.pick_paired_node"))
    return node


def _page_vars(panel: Panel) -> dict[str, Any]:
    settings = panel.db.settings()
    return {"base_domain": settings.get("base_domain", ""), "has_cf": bool(settings.get("cloudflare_token")), "has_gateway": bool(panel.gateway())}


def _options(form: Any) -> dict[str, bool]:
    return {"https": bool(form.get("https")), "force_ssl": bool(form.get("force_ssl")), "dns": bool(form.get("dns"))}


def _domains(form: Any) -> list[str]:
    return [d.lower() for d in _lines(str(form.get("domains") or "").replace(",", "\n"))]


def _picked_port(form: Any, ports: list[dict[str, Any]]) -> dict[str, Any]:
    """Wybór z listy (`usługa:port` albo sam port), port wpisany ręcznie (`other`) albo `none` — nic nie wystawiamy."""
    value = str(form.get("port") or "")
    if value == "none":
        return {"background": True}
    if value == "other":
        typed = str(form.get("port_other") or "").strip()
        if not typed.isdigit() or not 0 < int(typed) < 65536:
            raise ValueError(t("convert.need_port"))
        return {"service": str(form.get("service_other") or "").strip() or None, "container_port": int(typed)}
    for port in ports:
        if value in (str(port["container"]), f"{port.get('service')}:{port['container']}"):
            public = port.get("public", True)
            return {"service": port.get("service"), "container_port": port["container"], "host_port": port.get("host") if public else None}
    raise ValueError(t("convert.need_port"))


def _start(request: Request, panel: Panel, user: dict, node: dict, name: str, spec: AppSpec, form: Any, title: str, notify: str, **run: Any):
    app_id = deploy.create_app_row(panel, name or spec.slug, node["id"], spec, _options(form))
    job = panel.jobs.start("deploy", title, lambda job: deploy.run(panel, job, app_id, takeover=True, **run))
    panel.db.update("apps", app_id, last_job=job.id)
    panel.notify(notify)
    return redirect(request, f"/apps/{app_id}?job={job.id}")


# --- kontener -----------------------------------------------------------------------------------------------------------


@router.get("/nodes/{node_id}/containers/{cid}/adopt")
async def adopt_page(request: Request, cid: str, node: dict = Depends(node_or_404), panel: Panel = Depends(get_panel),
                     user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT))):  # fmt: skip
    plan = await panel.node_client(_ready(node)).get(f"/api/containers/{cid}/adopt-plan")
    return render(request, "apps/adopt.html", title=t("adopt.title", name=plan["name"]), node=node, cid=cid, plan=plan, slug=slugify(plan["name"]),
                  can_skip=deploy.node_since(node, deploy.CONVERT_SINCE), **_page_vars(panel))  # fmt: skip


@router.post("/nodes/{node_id}/containers/{cid}/adopt")
async def adopt(request: Request, cid: str, node: dict = Depends(node_or_404), panel: Panel = Depends(get_panel),
                user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT))):  # fmt: skip
    form = await request.form()
    plan = await panel.node_client(_ready(node)).get(f"/api/containers/{cid}/adopt-plan")  # specyfikacja z węzła, nie z formularza
    if plan["problems"]:
        return toast(plan["problems"][0], "err", status=400)
    name = str(form.get("name") or plan["name"]).strip()[:60]
    slug = slugify(str(form.get("slug") or name))
    whole = form.get("mode") == "compose" and bool(plan.get("compose"))
    try:
        picked = _picked_port(form, plan["ports"])
        picked.pop("service", None)
        if whole:
            source = {"kind": "compose", "compose": plan["compose"], "expose_service": plan["service"]}
            extra: dict[str, Any] = {}
        else:
            source = {"kind": "image", "image": plan["image"], "command": plan["command"]}
            extra = {"env": plan["env"], "volumes": [VolumeMount(**v) for v in plan["volumes"]], "memory_mb": plan["memory_mb"], "cpus": plan["cpus"]}
        spec = AppSpec(slug=slug, source=source, domains=_domains(form), **picked, **extra)
        if denied := host_access_denied(user, host_problems(spec)):
            return denied
        return _start(request, panel, user, node, name, spec, form, t("adopt.job", name=plan["name"], slug=slug),
                      t("adopt.notify", user=user["email"], name=plan["name"], slug=slug), adopt_container=cid)  # fmt: skip
    except (ValidationError, ValueError) as exc:
        return toast(_errors(exc), "err", status=400)


# --- stack --------------------------------------------------------------------------------------------------------------


def _same_name(panel: Panel, name: str) -> bool:
    """Aplikacja może przejąć stack pod jego własną nazwą — wtedy compose podmienia kontenery w miejscu."""
    return bool(_SLUG.match(name)) and not panel.db.get("apps", name, key="slug")


async def _stack_plan(panel: Panel, node: dict, name: str, ep: str, in_place: bool) -> dict[str, Any]:
    if not _STACK.match(name):
        raise HTTPException(404, t("convert.no_stack"))
    if stack_git.has_repo(stack_rows.find(panel, node["id"], ep, name)):
        raise ValueError(t("stackgit.no_convert"))
    client = panel.node_client(node)
    if deploy.node_since(node, deploy.CONVERT_SINCE):
        return await client.get(_p(f"/api/stacks/{quote(name, safe='')}/plan?fresh={'false' if in_place else 'true'}", ep))
    try:  # starszy węzeł zna tylko stacki, których plik sam zapisał
        stored = await client.get(_p(f"/api/stacks/{quote(name, safe='')}", ep)) if in_place else None
    except RemoteError as exc:
        if exc.status != 404:
            raise
        stored = None
    if not stored:
        raise ValueError(t("convert.old_node", node=node["name"], version=_since()))
    ports = [{"service": c.get("service"), "container": p["container"], "host": p.get("host"), "public": bool(p.get("host"))}
             for c in await client.get(_p("/api/containers", ep)) if c.get("stack") == name
             for p in c.get("ports") or [] if p.get("proto", "tcp") == "tcp"]  # fmt: skip
    unique = {(p["service"], p["container"]): p for p in sorted(ports, key=lambda p: p["host"] or 0)}
    return {**stored, "ports": sorted(unique.values(), key=lambda p: p["host"] is None), "notes": [], "rebuilt": False, "system": False}


@router.get("/nodes/{node_id}/stacks/{name}/convert")
async def convert_page(request: Request, name: str, node: dict = Depends(node_or_404), ep: str = Depends(ep_param), panel: Panel = Depends(get_panel),
                       user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT))):  # fmt: skip
    in_place, problem, plan = _same_name(panel, name), None, None
    try:
        plan = await _stack_plan(panel, _ready(node), name, ep, in_place)
        if plan["system"]:
            problem = t("convert.system")
    except ValueError as exc:
        problem = str(exc)
    return render(request, "apps/convert_stack.html", title=t("convert.title", name=name), node=node, name=name, plan=plan, problem=problem,
                  in_place=in_place, slug=name if in_place else slugify(name), services=_services((plan or {}).get("compose") or ""),
                  can_skip=deploy.node_since(node, deploy.CONVERT_SINCE),
                  **_page_vars(panel))  # fmt: skip


def _services(text: str) -> list[str]:
    import yaml

    try:
        data = yaml.safe_load(text)
        return [str(name) for name in data["services"]]
    except (yaml.YAMLError, KeyError, TypeError):
        return []


@router.post("/nodes/{node_id}/stacks/{name}/convert")
async def convert(request: Request, name: str, node: dict = Depends(node_or_404), ep: str = Depends(ep_param), panel: Panel = Depends(get_panel),
                  user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT))):  # fmt: skip
    form = await request.form()
    in_place = _same_name(panel, name)
    try:
        plan = await _stack_plan(panel, _ready(node), name, ep, in_place)
        if plan["system"]:
            raise ValueError(t("convert.system"))
        text, env = plan["compose"], plan["env"]
        if plan["rebuilt"]:  # plik odtworzony z kontenerów można poprawić albo zastąpić oryginałem
            text = str(form.get("compose") or "").replace("\r\n", "\n").strip() + "\n" if form.get("compose") else text
            env = _kv_lines(str(form.get("env") or ""))
        slug = name if in_place else slugify(str(form.get("slug") or name))
        if slug == name and not in_place:
            raise ValueError(t("msg.app_exists", slug=slug))
        picked = _picked_port(form, plan["ports"])
        service = picked.pop("service", None)
        if service and service not in _services(text):
            raise ValueError(t("convert.no_service", name=service))
        spec = AppSpec(slug=slug, endpoint=ep, source={"kind": "compose", "compose": text, "expose_service": service}, env=env,
                       domains=_domains(form), **picked)  # fmt: skip
        if denied := host_access_denied(user, host_problems(spec)):
            return denied
        return _start(request, panel, user, node, str(form.get("name") or name).strip()[:60], spec, form, t("convert.job", name=name),
                      t("convert.notify", user=user["email"], name=name, slug=slug), adopt_stack=None if in_place else name)  # fmt: skip
    except (ValidationError, ValueError) as exc:
        return toast(_errors(exc), "err", status=400)
