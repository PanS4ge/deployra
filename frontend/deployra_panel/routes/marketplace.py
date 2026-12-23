"""Hangar, czyli katalog aplikacji — instalacja 1 kliknięciem z wolumenami i automatycznym proxy SSL."""

from __future__ import annotations

import re

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import ValidationError

from deployra_common import envfile
from deployra_common.schemas import AppSource, AppSpec, VolumeMount

from ..context import Panel, get_panel
from ..deps import current_user, require
from ..i18n import t
from ..permissions import Permission
from ..plugins import read_fields
from ..services import clone, clone_compose, deploy, guest, node_join, own_domain, resources, selfhst
from ..web import redirect, render, toast

router = APIRouter(dependencies=[Depends(current_user)])

CATEGORIES = [
    ("security", "marketplace.category_security", "shield-lock"),
    ("productivity", "marketplace.category_productivity", "briefcase"),
    ("monitoring", "marketplace.category_monitoring", "activity"),
    ("analytics", "marketplace.category_analytics", "bar-chart"),
    ("database", "marketplace.category_database", "database"),
    ("cms", "marketplace.category_cms", "journal-richtext"),
    ("media", "marketplace.category_media", "film"),
    ("games", "marketplace.category_games", "controller"),
]


def slugify(text: str) -> str:
    table = str.maketrans("ąćęłńóśźż", "acelnoszz")
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower().translate(table)).strip("-")
    return slug[:40].strip("-") or "app"


def _lines(text: str) -> list[str]:
    return [line.strip() for line in (text or "").splitlines() if line.strip() and not line.strip().startswith("#")]


def _volumes(text: str) -> list[VolumeMount]:
    out = []
    for line in _lines(text):
        source, sep, target = line.rpartition(":")
        ro = False
        if target in ("ro", "rw") and ":" in source:
            ro, (source, _, target) = target == "ro", source.rpartition(":")
        if not sep:
            raise ValueError(t("msg.bad_volume", line=line))
        out.append(VolumeMount(source=source, target=target, read_only=ro))
    return out


@router.get("/apps/marketplace")
@router.get("/marketplace")
def marketplace_list(request: Request, category: str = "all", q: str = "", panel: Panel = Depends(get_panel)):
    """Podstawy (bazy danych i szablony z pluginów) oraz wyszukiwarka projektów z selfh.st."""
    templates = panel.plugins.app_templates()
    known = {key: (key, label, icon) for key, label, icon in CATEGORIES}
    categories = [known.get(c, (c, "", "box")) for c in sorted({tpl["category"] for tpl in templates})]
    return render(request, "apps/marketplace.html", title=t("marketplace.title"), q=q, current_category=category, categories=categories,
                  templates=[tpl for tpl in templates if category in ("all", tpl["category"])])  # fmt: skip


@router.get("/apps/marketplace/selfhst")
async def selfhst_search(request: Request, q: str = "", panel: Panel = Depends(get_panel)):
    items = await selfhst.apps(panel)
    return render(request, "apps/_selfhst.html", found=selfhst.search(items, q[:80]), total=len(items), link=selfhst.link)


@router.get("/apps/marketplace/selfhst/{ref}/icon")
async def selfhst_icon(ref: str, panel: Panel = Depends(get_panel)):
    app = next((a for a in await selfhst.apps(panel) if a["ref"] == ref), None)
    data = await selfhst.icon(panel, app["icon"]) if app and app["icon"] else None
    if not data:
        return Response(status_code=404, headers={"Cache-Control": "private, max-age=3600"})
    return Response(content=data, media_type="image/webp", headers={"Cache-Control": "private, max-age=604800", "X-Content-Type-Options": "nosniff"})


@router.get("/apps/marketplace/{template_key:path}/install")
@router.get("/marketplace/{template_key:path}/install")
def marketplace_install_view(
    request: Request,
    template_key: str,
    panel: Panel = Depends(get_panel),
    user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT)),
):
    prefill = panel.plugins.app_template(template_key)
    if not prefill:
        raise HTTPException(404, t("msg.no_template"))

    nodes = panel.db.fetchall("SELECT * FROM nodes WHERE status = 'paired' ORDER BY name")
    settings = panel.db.settings()
    env, scopes = envfile.parse(prefill.get("env") or "")
    shown = {f["key"] for f in prefill["fields"]}  # te zmienne mają własne pola

    return render(
        request,
        "apps/marketplace_install.html",
        title=t("marketplace.configure_install", name=prefill["name"]),
        template=prefill,
        template_key=template_key,
        category=next((t(label) for key, label, _ in CATEGORIES if key == prefill["category"]), prefill["category"]),
        nodes=nodes,
        picks=resources.suggest(nodes, prefill.get("memory_mb")),
        base_domain=settings.get("base_domain", ""),
        has_gateway=bool(panel.gateway()),
        env=envfile.dump({k: v for k, v in env.items() if k not in shown}, scopes),
        game=_is_game(prefill),
        ports=clone_compose.shown_ports(prefill["source"]["compose"]) if _is_game(prefill) else [],
    )


def _is_game(template: dict) -> bool:
    return template["category"] == "games" and template["kind"] == "compose"


async def _install_game(panel: Panel, template: dict, name: str, slug: str, node: dict, env: dict[str, str], scopes: dict[str, str],
                        domain: str) -> tuple[int, AppSpec, dict, int, list[int]]:  # fmt: skip
    """Gra nie przejdzie przez reverse proxy: dostaje swoje porty na węźle, a zajęte zamienia na wolne (TCP i UDP razem)."""
    if domain and (not guest.DOMAIN.match(domain) or domain in own_domain._taken(panel, None)):
        raise ValueError(t("guest.bad_domain", domain=domain))
    source, wanted = template["source"], template["container_port"]
    async with guest.LOCK:  # sprawdzenie portów i zapis aplikacji muszą iść razem
        text, service, host_port, play = guest.build(source["compose"], {}, wanted, source.get("expose_service") or None, await clone.busy_ports(panel, node), True,
                                                     node_join.free_for_apps(node))  # fmt: skip
        options = {"https": False, "force_ssl": False, "dns": False}
        spec = AppSpec(slug=slug, source=AppSource(kind="compose", compose=text, expose_service=service), container_port=wanted, host_port=host_port, env=env,
                       env_scopes=scopes, memory_mb=template.get("memory_mb"), zero_downtime=False)  # fmt: skip
        app_id = deploy.create_app_row(panel, name, node["id"], spec, options)
    fresh = (clone_compose.host_ports(text, {}) | {host_port}) - clone_compose.host_ports(source["compose"], {})
    return app_id, spec, options, play, sorted(fresh)


async def _start_game(panel: Panel, job, app_id: int, play: int, domain: str, moved: list[int], minecraft: bool) -> dict:
    if moved:
        job.log(t("marketplace.ports_moved", ports=", ".join(map(str, moved))))
    await guest.set_play_address(panel, job, app_id, play, domain or None, minecraft)
    return await deploy.run(panel, job, app_id)


@router.post("/apps/marketplace/{template_key:path}/install")
@router.post("/marketplace/{template_key:path}/install")
async def marketplace_install_submit(
    request: Request,
    template_key: str,
    panel: Panel = Depends(get_panel),
    user: dict = Depends(require(Permission.ALLOW_DEPLOYMENT)),
):
    prefill = panel.plugins.app_template(template_key)
    if not prefill:
        return toast(t("msg.no_template"), "err", status=404)

    form = await request.form()
    name = str(form.get("name") or prefill["name"]).strip()[:60]
    base_slug = slugify(str(form.get("slug") or name))

    # Generowanie unikalnego sluga w razie duplikatu
    slug = base_slug
    counter = 1
    while panel.db.get("apps", slug, key="slug"):
        counter += 1
        slug = f"{base_slug}-{counter}"

    node_id = int(form.get("node_id") or 0)
    node = panel.node(node_id)
    if not node or node["status"] != "paired":
        return toast(t("msg.pick_paired_node"), "err", status=400)

    # Przygotowanie domen dla Proxy Host i SSL
    domains_raw = str(form.get("domains") or "").strip()
    domains = [d.lower() for d in _lines(domains_raw.replace(",", "\n"))]

    force_ssl = bool(form.get("force_ssl", True))
    options = {
        "https": bool(domains),
        "force_ssl": force_ssl,
        "dns": bool(form.get("dns")),
    }

    # Zmienne środowiskowe z formularza lub z szablonu
    env_text = str(form.get("env") or prefill.get("env", ""))
    try:
        env, scopes = envfile.parse(env_text)
    except ValueError:
        env, scopes = {}, {}
    try:
        env.update(read_fields(prefill, form))
    except ValueError as exc:
        return toast(str(exc), "err", status=400)

    # Wolumeny
    volumes_text = str(form.get("volumes") or prefill.get("volumes", ""))
    try:
        volumes = _volumes(volumes_text)
    except ValueError as exc:
        return toast(str(exc), "err", status=400)

    # Źródło (obraz lub compose)
    src_data = prefill["source"]
    if src_data.get("kind") == "compose":
        source = AppSource(
            kind="compose",
            compose=src_data.get("compose", ""),
            expose_service=src_data.get("expose_service") or None,
        )
    else:
        source = AppSource(
            kind="image",
            image=src_data.get("image", ""),
        )

    play, moved = 0, []
    try:
        if _is_game(prefill):
            app_id, spec, options, play, moved = await _install_game(panel, prefill, name, slug, node, env, scopes, domains[0] if domains else "")
        else:
            spec = AppSpec(
                slug=slug,
                source=source,
                container_port=prefill.get("container_port"),
                env=env,
                env_scopes=scopes,
                volumes=volumes,
                memory_mb=prefill.get("memory_mb"),
                domains=domains,
                zero_downtime=False,
            )
            app_id = deploy.create_app_row(panel, name, node["id"], spec, options)
    except (ValidationError, ValueError) as exc:
        err_msg = str(exc)
        if isinstance(exc, ValidationError):
            err_msg = "\n".join(f"{e['msg']}" for e in exc.errors())
        return toast(err_msg, "err", status=400)

    # Specjalna obsługa Minecraft Paper (auto-pair code)
    if spec.env.get("DEPLOYRA_PAIR_CODE") == "auto":
        from .minecraft import panel_url
        from ..services import minecraft

        _, code = minecraft.create(panel, name or slug, app_id)
        spec.env.update(DEPLOYRA_PAIR_CODE=code, DEPLOYRA_PANEL_URL=panel_url(request, panel))
        panel.db.update("apps", app_id, spec=deploy.store(panel, spec, options))

    minecraft_port = prefill.get("container_port") == 25565
    job = panel.jobs.start("deploy", f"Deploy {slug}", lambda j: _start_game(panel, j, app_id, play, domains[0] if domains else "", moved, minecraft_port) if play
                           else deploy.run(panel, j, app_id))  # fmt: skip
    panel.db.update("apps", app_id, last_job=job.id)
    panel.notify(t("msg.notify_deploying", user=user["email"], slug=slug, node=node["name"]))

    return redirect(request, f"/apps/{app_id}?job={job.id}")
