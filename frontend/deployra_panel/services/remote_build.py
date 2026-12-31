"""Budowanie obrazu na innym węźle: mocny serwer buduje, a ten z aplikacją dostaje gotowy obraz.

Dotyczy aplikacji z Gita z własnym Dockerfile. Gdzie budować, mówi ustawienie aplikacji (`apps.build_on`), a bez niego
ustawienie jej węzła (`nodes.build_node_id`). Aplikacje kont z przydziałem zawsze budują się u siebie: ich kod jest obcy.
Gdy wybrany serwer nie odpowiada, wdrożenie kończy się błędem, bo budowanie po cichu na słabym węźle mogłoby go zatkać.
"""

from __future__ import annotations

from typing import Any

import httpx

from deployra_common.client import RemoteError
from deployra_common.jobs import Job, JobFailed
from deployra_common.schemas import AppSpec, Prebuilt

from ..i18n import t
from . import deploy, migrate, relay

SINCE = (6, 0, 0)
HERE = "here"  # `apps.build_on`: na miejscu, nawet gdy węzeł ma ustawione co innego
ARCH = {"x86_64": "amd64", "aarch64": "arm64"}


def _arch(node: dict[str, Any]) -> str:
    raw = str(((node.get("info") or {}).get("docker") or {}).get("Arch") or "")
    return ARCH.get(raw, raw)


def applies(spec: AppSpec) -> bool:
    return spec.source.kind == "git" and not spec.source.git_static_dir and not spec.network


def problem(node: dict[str, Any], builder: dict[str, Any]) -> str | None:
    """Czemu `builder` nie zbuduje obrazu dla `node` (None = zbuduje)."""
    for one in (node, builder):
        if not deploy.node_since(one, SINCE):
            return t("build.old_node", node=one["name"], version=".".join(map(str, SINCE)))
    if _arch(node) and _arch(builder) and _arch(node) != _arch(builder):
        return t("build.other_arch", builder=builder["name"], node=node["name"], theirs=_arch(builder), ours=_arch(node))
    return None


def choices(panel: Any, node_id: int | None = None) -> list[dict[str, Any]]:
    """Węzły do wyboru jako budujące, bez tego, na którym stoi aplikacja."""
    return [{"id": n["id"], "name": n["name"], "arch": _arch(n)}
            for n in panel.db.fetchall("SELECT id, name, info FROM nodes WHERE status = 'paired' ORDER BY name") if n["id"] != node_id]  # fmt: skip


def clean(panel: Any, value: Any, node: dict[str, Any] | None) -> str | None:
    """Pole formularza „Gdzie budować” → wartość do bazy. Zły wybór wychodzi na jaw od razu, a nie przy wdrożeniu."""
    value = str(value or "").strip()
    if value in ("", HERE):
        return value or None
    builder = panel.node(int(value)) if value.isdigit() else None
    if not builder:
        raise ValueError(t("build.no_node"))
    if node and builder["id"] == node["id"]:
        return HERE
    if node and (why := problem(node, builder)):
        raise ValueError(why)
    return value


def builder_for(panel: Any, app: dict[str, Any], spec: AppSpec, node: dict[str, Any]) -> dict[str, Any] | None:
    chosen = app.get("build_on")
    if not applies(spec) or chosen == HERE:
        return None
    builder_id = int(chosen) if chosen else node.get("build_node_id")
    return panel.node(builder_id) if builder_id and builder_id != node["id"] else None


async def prepare(panel: Any, job: Job, app: dict[str, Any], spec: AppSpec, node: dict[str, Any], copy: bool = False, fallback: bool = False) -> AppSpec:
    """Specyfikacja z gotowym obrazem albo ta sama, gdy aplikacja buduje się na `node`. `copy`: to kopia na zapasowym węźle,
    więc buduje ją ten sam serwer co oryginał. `fallback`: gdy budujący nie działa, buduj na miejscu, bo przełączenie na
    zapasowy węzeł ma się udać za wszelką cenę."""
    builder = builder_for(panel, app, spec, (panel.node(app["node_id"]) or node) if copy else node)
    if not copy and app.get("built_on") and app["built_on"] != (builder or {}).get("id"):
        await forget(panel, app)
    if not builder or builder["id"] == node["id"]:
        return spec
    try:
        return await _build(panel, job, app, spec, node, builder)
    except (JobFailed, RemoteError, httpx.HTTPError, LookupError) as exc:
        reason = getattr(exc, "detail", None) or str(exc) or type(exc).__name__
        if not fallback:
            raise JobFailed(t("build.failed", builder=builder["name"], error=reason)) from exc
        job.log(t("build.fallback", builder=builder["name"], error=reason))
        return spec


async def _build(panel: Any, job: Job, app: dict[str, Any], spec: AppSpec, node: dict[str, Any], builder: dict[str, Any]) -> AppSpec:
    if builder["status"] != "paired":
        raise JobFailed(t("msg.node_not_responding"))
    if why := problem(node, builder):
        raise JobFailed(why)
    source, target = panel.node_client(builder), panel.node_client(node)
    slug, commit = spec.slug, spec.source.git_commit
    if commit and not spec.refresh_image and (await target.get(f"/api/apps/{slug}/image/{commit}?ep={spec.endpoint}")).get("present"):
        return spec  # powrót do wersji, której obraz jest jeszcze na miejscu
    job.log(t("build.start", builder=builder["name"]))
    env = spec.build_env()  # hasła potrzebne dopiero działającej aplikacji nie jadą na serwer, który tylko buduje
    order = AppSpec(slug=slug, source=spec.source, container_port=spec.container_port, background=spec.background, env=env,
                    env_scopes=dict.fromkeys(env, "build"), refresh_image=spec.refresh_image)  # fmt: skip
    panel.db.update("apps", app["id"], built_on=builder["id"])
    made = (await relay.start_and_follow(source, f"/api/apps/{slug}/image", order.model_dump(mode="json"), job, "  "))["result"]
    carried = await migrate._carry(source, target, made["transfer"], panel.config.data_dir / "uploads", job)
    return spec.model_copy(update={"prebuilt": Prebuilt.model_validate({**made, "transfer": carried})})


async def forget(panel: Any, app: dict[str, Any]) -> None:
    """Na serwerze, który budował, nie zostają obrazy ani kopia repozytorium. Jeśli nie odpowiada, trudno."""
    builder = panel.node(app["built_on"]) if app.get("built_on") else None
    panel.db.update("apps", app["id"], built_on=None)
    if builder and builder["status"] == "paired" and builder["id"] != app["node_id"]:
        try:
            await panel.node_client(builder).delete(f"/api/apps/{app['slug']}/image")
        except (RemoteError, httpx.HTTPError):
            pass


def forget_node(panel: Any, node_id: int) -> None:
    """Węzeł znika z panelu: aplikacje, które na nim budowały, wracają do budowania u siebie."""
    panel.db.execute("UPDATE nodes SET build_node_id = NULL WHERE build_node_id = ?", [node_id])
    panel.db.execute("UPDATE apps SET build_on = NULL WHERE build_on = ?", [str(node_id)])
    panel.db.execute("UPDATE apps SET built_on = NULL WHERE built_on = ?", [node_id])
