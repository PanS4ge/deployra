"""Pipeline aplikacji: węzeł → host proxy na bramce → DNS → certyfikat → test HTTP."""

from __future__ import annotations

import json
import secrets
from typing import Any

import httpx

from deployra_common.client import RemoteError
from deployra_common.errors import CodedError, code_of
from deployra_common.jobs import Job, JobFailed
from deployra_common.schemas import AppSpec

from ..db import now
from . import app_vpn, certs, dns, env_groups, proxy_state, relay
from ..i18n import t


def load(panel: Any, app: dict) -> tuple[AppSpec, dict]:
    blob = json.loads(panel.sealer.unseal(app["spec"]))
    return AppSpec.model_validate(blob["spec"]), blob.get("options", {})


def store(panel: Any, spec: AppSpec, options: dict) -> str:
    return panel.sealer.seal(json.dumps({"spec": spec.model_dump(mode="json"), "options": options}, ensure_ascii=False))


ISOLATED_SINCE, INTERNAL_SINCE, ENTRY_SINCE = (4, 0, 4), (4, 1, 0), (4, 2, 0)  # ENTRY: plik startowy (zaktualizować przy wydaniu)


CONVERT_SINCE = (5, 0, 0)  # zamiana stacków na aplikacje i aplikacje bez portu
GIT_RUNTIME_SINCE = (5, 2, 0)  # pliki aplikacji ze środowiskiem z repozytorium Git


def node_since(node: dict[str, Any], since: tuple[int, int, int]) -> bool:
    from deployra_common.updates import parse_version

    version = parse_version((node.get("info") or {}).get("version"))
    return bool(version and tuple(version[:3]) >= since)


def isolates(node: dict[str, Any]) -> bool:
    """Czy węzeł umie trzymać aplikację w sieci jednego konta (starszy włożyłby ją do wspólnej, obok cudzych baz)."""
    return node_since(node, ISOLATED_SINCE)


def strategy_columns(spec: AppSpec) -> dict:
    """Kopia ustawień sposobu wdrażania z specyfikacji (kolumny apps; węzeł dostaje je w specyfikacji)."""
    return {"zero_downtime": int(spec.zero_downtime), "health_path": spec.health_path}


def fill_app_vars(spec: AppSpec) -> None:
    """`${APP_DOMAIN}` / `${APP_URL}` z szablonów → pierwsza domena aplikacji (adres w konfiguracji Ghosta, n8n, Gitei…)."""
    domain = spec.domains[0] if spec.domains else "localhost"
    url = f"https://{domain}" if spec.domains else f"http://localhost:{spec.container_port or 80}"

    def fill(text: str) -> str:
        return text.replace("${APP_DOMAIN}", domain).replace("${APP_URL}", url) if "${APP_" in text else text

    for key, value in list(spec.env.items()):
        spec.env[key] = fill(value)
    if spec.source.compose:
        spec.source.compose = fill(spec.source.compose)


def create_app_row(panel: Any, name: str, node_id: int, spec: AppSpec, options: dict) -> int:
    if panel.db.get("apps", spec.slug, key="slug"):
        raise ValueError(t("msg.app_exists", slug=spec.slug))
    fill_app_vars(spec)
    app_id = panel.db.insert(
        "apps", slug=spec.slug, name=name or spec.slug, node_id=node_id, kind=spec.source.kind, spec=store(panel, spec, options),
        domains=spec.domains, status="new", webhook_secret=panel.sealer.seal(secrets.token_urlsafe(24)), created_at=now(),
        **strategy_columns(spec),
    )  # fmt: skip
    from . import uptime

    uptime.ensure_for(panel, "app", app_id, name or spec.slug, node_id)
    return app_id


def _upsert_site(panel: Any, app: dict, node: dict, host_port: int, options: dict, upstream_host: str | None = None) -> dict:
    if upstream_host:  # aplikacja w CT na Proxmoxie — bramka łączy się z IP kontenera LXC
        target = {"type": "address", "host": upstream_host, "port": host_port, "scheme": "http", "path": "", "via_node": node["id"]}
    else:
        target = {"type": "node", "node_id": node["id"], "port": host_port, "scheme": "http", "path": ""}
    site = panel.db.get("sites", app["site_id"]) if app.get("site_id") else None
    values = {"domains": app["domains"], "target": target, "websockets": 1, "dns": int(bool(options.get("dns"))), "trust_forwarded_proto": 1}
    if site:
        panel.db.update("sites", site["id"], **values)
        return panel.db.get("sites", site["id"])
    if origin := app.get("preview_of") or options.get("clone_of"):  # podgląd i klon nie mogą być bardziej dostępne niż strona, z której powstały
        main = panel.db.fetchone("SELECT s.* FROM sites s JOIN apps a ON a.site_id = s.id WHERE a.id = ?", [origin])
        values.update({k: main.get(k) for k in ("access_list_id", "guard")} if main else {})
    site_id = panel.db.insert("sites", kind="proxy", app_id=app["id"], source="app", created_at=now(), block_exploits=1, **values)
    panel.db.update("apps", app["id"], site_id=site_id)
    return panel.db.get("sites", site_id)


async def _push(panel: Any, job: Job) -> None:
    result = await proxy_state.push(panel)
    message, level = proxy_state.push_message(result)
    job.log(("✔ " if level == "ok" else "⚠ ") + message)
    if level == "err":
        raise JobFailed(t("msg.gateway_rejected"))


async def run(panel: Any, job: Job, app_id: int, adopt_container: str | None = None, refresh: bool = False, verify: bool = False,
              cleanup: bool = False, adopt_stack: str | None = None, takeover: bool = False) -> dict:
    """Wdrożenie aplikacji; z `adopt_container` węzeł zamiast stawiać od zera przejmuje istniejący kontener,
    z `refresh` pobiera od nowa obraz środowiska i bazowy obraz Dockerfile'a (naprawa podatności), z `verify` po starcie
    sprawdza HTTP (aplikacje z domeną; błąd → poprzednia wersja), z `cleanup` usuwa stary obraz i kopię przejętego kontenera.

    Aplikacja z obrazu, która wskazuje kontener postawiony poza Deployrą: przy naprawie/aktualizacji (`refresh`) i dla
    kontenerów ze stacka compose (tych nie da się przejąć) węzeł aktualizuje go w miejscu — ta sama nazwa, porty, sieci
    i wolumeny, nowy obraz. Przy zwykłym wdrożeniu kontener spoza stacka jest przejmowany (staje się `app-<slug>`)."""
    app = panel.db.get("apps", app_id)
    if not app:
        raise JobFailed(t("msg.no_app"))
    spec, options = load(panel, app)
    node = panel.node(app["node_id"])
    if not node:
        raise JobFailed(t("msg.app_node_missing"))
    spec = env_groups.effective(panel, app_id, spec)  # zmienne współdzielone wchodzą przy każdym wdrożeniu
    spec = spec.model_copy(update={"refresh_image": refresh, "verify": verify and bool(spec.domains), "cleanup": cleanup,
                                    "takeover": takeover})  # fmt: skip
    if spec.network and spec.source.kind in ("image", "runtime", "git") and not spec.source.git_static_dir and not isolates(node):
        raise JobFailed(t("guest.old_node", version="4.0.4"))
    if spec.internal and not node_since(node, INTERNAL_SINCE):  # starszy węzeł wystawiłby bazę na port
        raise JobFailed(t("guest.old_node", version="4.1.0"))
    if spec.internal and not spec.network and not node_since(node, GIT_RUNTIME_SINCE):  # j.w., gdy baza jest w zwykłej sieci
        raise JobFailed(t("guest.old_node", version=".".join(map(str, GIT_RUNTIME_SINCE))))
    if spec.source.entry and not node_since(node, ENTRY_SINCE):  # starszy węzeł uruchomiłby domyślny plik
        raise JobFailed(t("guest.old_node", version="4.2.0"))
    if spec.source.kind == "runtime" and spec.source.git_url and not node_since(node, GIT_RUNTIME_SINCE):  # starszy wdrożyłby pliki startowe
        raise JobFailed(t("guest.old_node", version=".".join(map(str, GIT_RUNTIME_SINCE))))
    if (spec.background or adopt_stack) and not node_since(node, CONVERT_SINCE):  # starszy węzeł wymaga portu
        raise JobFailed(t("guest.old_node", version=".".join(map(str, CONVERT_SINCE))))
    spec = app_vpn.effective(panel, node, spec, options)
    from . import git_deploy

    spec = git_deploy.with_token(panel, app, spec)
    from . import app_versions

    app_versions.check_node(node, spec, options)
    first, sealed = app["status"] == "new", app["spec"]
    panel.db.update("apps", app_id, status="deploying", last_job=job.id, last_error=None)
    inplace = None
    try:
        client = panel.node_client(node)
        job.log(t("deploy.start", slug=spec.slug, kind=spec.source.kind, node=node["name"]))
        if not adopt_container and spec.source.kind == "image" and spec.endpoint == "local":
            foreign = await foreign_container(client, app)
            if foreign and foreign["system"]:
                raise CodedError(t("deploy.system_container", name=foreign["name"]), code="DPL-SYSTEM", container=foreign["name"])
            if foreign and (refresh or foreign["stack"]):
                inplace = foreign
            elif foreign:  # aplikacja dopisana bez przejęcia — bez tego obok starego stanąłby drugi kontener bez jego wolumenów
                name, cid = foreign["name"], foreign["id"]
                job.log(t("deploy.taking_over", name=name, backup=f"{name}-pre-deployra"))
                base, _ = load(panel, app)
                merged = await from_container(client, base, cid, name)
                sealed = store(panel, merged, options)
                panel.db.update("apps", app_id, spec=sealed, host_port=merged.host_port)
                spec = env_groups.effective(panel, app_id, merged)
                # stary kontener znika dopiero, gdy nowy działa (i odpowiada, jeśli aplikacja ma domenę)
                spec = spec.model_copy(update={"refresh_image": refresh, "verify": bool(merged.domains), "cleanup": True})
                spec = app_vpn.effective(panel, node, spec, options)
                adopt_container = cid
        if first and not takeover and not adopt_container and not inplace:  # ochrona przed przepełnieniem — ponowne wdrożenie już nie pyta (świadoma decyzja)
            from . import resources

            problem = await resources.capacity_problem(panel, node, spec.memory_mb)
            if problem:
                raise JobFailed(problem + " " + t("res.retry_hint"))
        if spec.source.kind != "compose":  # podział RAM-u nauczył się już, ile ta aplikacja potrzebuje
            from . import ram_balance

            spec = spec.model_copy(update={"memory_mb": ram_balance.start_limit(panel, node, app, spec.memory_mb)})
        if inplace and spec.vpn:  # cudzy kontener zostaje przy swojej sieci — nie udajemy, że tunel działa
            raise JobFailed(t("vpn.foreign", name=inplace["name"]))
        if inplace:
            from urllib.parse import quote

            job.log(t("deploy.inplace", name=inplace["name"], image=spec.source.image))
            body = {"image": spec.source.image, "verify": spec.verify, "health_path": spec.health_path or "/", "cleanup": True}
            remote = await relay.start_and_follow(client, f"/api/containers/{quote(inplace['id'], safe='')}/update", body, job, "  ")
        elif adopt_container:
            body = {"container": adopt_container, "spec": spec.model_dump(mode="json")}
            remote = await relay.start_and_follow(client, f"/api/apps/{spec.slug}/adopt", body, job, "  ")
        elif adopt_stack:
            body = {"stack": adopt_stack, "spec": spec.model_dump(mode="json")}
            remote = await relay.start_and_follow(client, f"/api/apps/{spec.slug}/adopt-stack", body, job, "  ")
        else:
            from . import remote_build

            spec = await remote_build.prepare(panel, job, app, spec, node)
            remote = await relay.start_and_follow(client, "/api/apps/deploy", spec.model_dump(mode="json"), job, "  ")
        result = remote.get("result") or {}
        real = result.get("container_port")
        if real and spec.container_port and int(real) != spec.container_port:  # węzeł wziął port z działającego kontenera
            stored, _ = load(panel, app)
            panel.db.update("apps", app_id, spec=store(panel, stored.model_copy(update={"container_port": int(real)}), options))
        host_port, upstream_host = result.get("host_port"), result.get("upstream_host")
        previous_port = app.get("host_port")
        if inplace and not host_port:  # kontener bez opublikowanego portu (bot, worker) — bramka zostaje, jak była
            host_port = previous_port
        panel.db.update("apps", app_id, host_port=host_port)
        app = panel.db.get("apps", app_id)
        if upstream_host and node["transport"] == "tunnel" and not _routed(upstream_host, node.get("lan_subnets") or []):
            job.log(t("deploy.lxc_not_routed", ip=upstream_host))

        if result.get("handover"):  # wdrożenie bez przestojów: nowa wersja czeka na przełączenie bramki
            await _switch(panel, job, app, node, host_port, previous_port, options, upstream_host)
        else:
            await _expose(panel, job, app, node, host_port, options, upstream_host)
        panel.db.update("apps", app_id, status="running", last_deploy_at=now())
        from . import app_updates, standby

        app_updates.after_deploy(panel, app, refresh)
        standby.after_deploy(panel, app_id)
        git_deploy.after_deploy(panel, app_id, result.get("sha"))
        if not app.get("preview_of"):
            app_versions.record(panel, app_id, sealed, result, job.id)
        job.log(t("deploy.done"))
        panel.plugins.emit("app.deployed", app=panel.db.get("apps", app_id), job=job.id)
        return {"host_port": host_port}
    except (JobFailed, RemoteError, httpx.HTTPError, LookupError) as exc:
        await _failed(panel, job, app, exc, node=node, step="inplace" if inplace else "adopt" if adopt_container else "deploy")


def _matches_foreign_container(c: dict, slug: str, port: int | None, domains: list[str]) -> bool:
    c_name = (c.get("name") or "").lower()
    c_norm = c_name.replace("_", "-")
    slug_norm = slug.lower().replace("_", "-")
    if c_name == slug.lower() or c_norm == slug_norm:
        return True
    if port and any(p.get("host") == port for p in c.get("ports") or []):
        return True
    # tylko cała nazwa (z dopiskiem compose „-1”), nie fragment: aplikacja „web” nie może przejąć kontenera „filament-web”
    if c_norm in (f"{slug_norm}-1", slug.lower().replace("-", "_")):
        return True
    for d in domains:
        d_clean = d.lower()
        d_under = d_clean.replace(".", "_")
        d_dash = d_clean.replace(".", "-")
        if c_name in (d_under, d_dash, d_clean):
            return True
        if c_name.replace("_", ".") == d_clean:
            return True
    return False


async def foreign_container(client: Any, app: dict) -> dict | None:
    """Kontener aplikacji dopisanej bez przejęcia (ręcznie, skryptem, stackiem w Portainerze): nie działa `app-<slug>`,
    a port hosta aplikacji publikuje albo jej dokładną nazwę ma jeden kontener bez etykiety aplikacji Deployry.
    Nowej aplikacji z kreatora nie dotyczy — nie ruszamy cudzego kontenera tylko dlatego, że nazywa się tak samo.
    Zwraca {name, id, stack, system}; `system` — kontener samej Deployry (aktualizuje go aktualizator)."""
    if app.get("status") == "new":
        return None
    try:
        listed = await client.get("/api/containers")
    except (RemoteError, httpx.HTTPError):
        return None  # bez listy kontenerów zwykłe wdrożenie — sprawdzenie nie może go zablokować
    items = [c for c in listed if isinstance(c, dict) and c.get("name")] if isinstance(listed, list) else []
    slug, port, domains = app["slug"], app.get("host_port"), app.get("domains") or []
    owned = [c for c in items if c["name"] in (f"app-{slug}", f"app-{slug}-next") or c.get("app") == slug]
    if any(c.get("state") == "running" for c in owned):  # zatrzymana pozostałość po nieudanym wdrożeniu nie przesłania obcego
        return None
    found = [c for c in items if c not in owned and not c.get("app")
             and c.get("system") != "vpn" and _matches_foreign_container(c, slug, port, domains)]
    if not found:
        return None
    if len(found) > 1:
        exact = [c for c in found if (port and any(p.get("host") == port for p in c.get("ports") or [])) or c["name"] == slug]
        if len(exact) == 1:
            found = exact
        else:
            return None
    c = found[0]
    return {"name": c["name"], "id": c.get("id") or c["name"], "stack": c.get("stack"), "system": bool(c.get("system"))}


async def from_container(client: Any, spec: AppSpec, cid: str, name: str) -> AppSpec:
    """Specyfikacja uzupełniona tym, co naprawdę ma kontener (jak przy „Przejmij kontener”): obraz, polecenie, zmienne,
    wolumeny, limity i port hosta. Zmienne ustawione w panelu wygrywają."""
    from urllib.parse import quote

    from deployra_common.schemas import VolumeMount

    plan = await client.get(f"/api/containers/{quote(cid, safe='')}/adopt-plan")
    if plan.get("problems"):
        raise JobFailed(t("deploy.takeover_blocked", name=name, problem=plan["problems"][0]))
    ports = plan.get("ports") or []
    # prawdziwe mapowanie wygrywa z ustawieniami: najpierw port hosta aplikacji, potem port kontenera, potem pierwszy
    port = (next((p for p in ports if spec.host_port and p.get("host") == spec.host_port), None)
            or next((p for p in ports if p["container"] == spec.container_port), None) or (ports[0] if ports else {}))
    real_host_port = port.get("host") if (ports and spec.host_port and not any(p.get("host") == spec.host_port for p in ports)) else (spec.host_port or port.get("host"))
    real_container_port = port.get("container") or spec.container_port
    source = spec.source.model_copy(update={"image": plan.get("image") or spec.source.image,
                                            "command": plan.get("command") if plan.get("command") is not None else spec.source.command})  # fmt: skip
    return spec.model_copy(update={
        "source": source, "env": {**(plan.get("env") or {}), **spec.env},
        "volumes": spec.volumes or [VolumeMount(**v) for v in plan.get("volumes") or []],
        "memory_mb": spec.memory_mb or plan.get("memory_mb"), "cpus": spec.cpus or plan.get("cpus"),
        "host_port": real_host_port, "container_port": real_container_port,
    })  # fmt: skip


async def _failed(panel: Any, job: Job, app: dict, exc: Exception, node: dict | None = None, step: str = "") -> None:
    message = getattr(exc, "detail", None) or str(exc) or type(exc).__name__
    panel.db.update("apps", app["id"], status="error", last_error=message)
    panel.plugins.emit("app.failed", app=panel.db.get("apps", app["id"]), job=job.id, error=message)
    from . import alerts
    from .notify import Message

    await alerts.event(panel, "deploy_failed", Message(t("alerts.title.deploy_failed", name=app["name"]), message[:1500], "err"))
    # kod i kontekst do zgłoszenia (linia „⌁ DPL-…” pod błędem); kod z węzła przechodzi dalej
    context = {"app": f"{app['slug']}#{app['id']}", "kind": app.get("kind"), "node": (node or {}).get("name"), "step": step,
               **(getattr(exc, "context", None) or {})}  # fmt: skip
    raise CodedError(message, code=code_of(exc), **context) from exc


def static_kind(spec: AppSpec) -> bool:
    """Strony statyczne mają domeny w konfiguracji nginx na węźle — zmiana domen idzie przez węzeł (samo przeładowanie)."""
    return spec.source.kind == "static" or (spec.source.kind == "git" and bool(spec.source.git_static_dir))


async def expose_only(panel: Any, job: Job, app_id: int) -> dict:
    """Zmiana samych domen / HTTPS / DNS: bramka, DNS i certyfikat — kontener na węźle zostaje nietknięty."""
    app = panel.db.get("apps", app_id)
    if not app:
        raise JobFailed(t("msg.no_app"))
    _, options = load(panel, app)
    node = panel.node(app["node_id"])
    if not node:
        raise JobFailed(t("msg.app_node_missing"))
    site = panel.db.get("sites", app["site_id"]) if app.get("site_id") else None
    target = (site or {}).get("target") or {}
    upstream_host = target.get("host") if target.get("type") == "address" else None
    job.log(t("deploy.domains_only", slug=app["slug"]))
    try:
        await _expose(panel, job, app, node, app.get("host_port"), options, upstream_host)
    except (JobFailed, RemoteError, httpx.HTTPError, LookupError) as exc:
        await _failed(panel, job, app, exc)
    job.log(t("deploy.done"))
    return {"host_port": app.get("host_port")}


async def _switch(panel: Any, job: Job, app: dict, node: dict, host_port: int, previous_port: int | None, options: dict,
                   upstream_host: str | None) -> None:  # fmt: skip
    """Wdrożenie bez przestojów: bramka dostaje nowy port, dopiero potem węzeł gasi starą wersję.

    Do przełączenia każdy błąd cofa panel (port i cel bramki wracają do poprzednich) i prosi węzeł
    o usunięcie nowej wersji — stara działa dalej. Po przełączeniu nic się nie cofa: ruch idzie już do nowej.
    """
    slug, site_id = app["slug"], app.get("site_id")
    site_before = panel.db.get("sites", site_id) if site_id else None
    flipped = False

    async def commit() -> None:
        nonlocal flipped
        flipped = True
        job.log(t("deploy.handover_switch", port=host_port))
        await relay.start_and_follow(panel.node_client(node), f"/api/apps/{slug}/handover/commit", {}, job, "  ")

    try:
        await _expose(panel, job, app, node, host_port, options, upstream_host, on_switch=commit)
    except Exception:
        if not flipped:
            _restore(panel, app, previous_port, site_before)
            job.log(t("deploy.handover_kept", port=previous_port or "—"))
            try:
                await relay.start_and_follow(panel.node_client(node), f"/api/apps/{slug}/handover/abort", {}, job, "  ")
            except (RemoteError, httpx.HTTPError, JobFailed) as abort_exc:
                job.log(t("deploy.handover_abort_failed", error=abort_exc))
        raise


def _restore(panel: Any, app: dict, previous_port: int | None, site_before: dict | None) -> None:
    """Cofa to, co panel zmienił przed przełączeniem bramki: port aplikacji i wpis host proxy."""
    panel.db.update("apps", app["id"], host_port=previous_port)
    current = panel.db.get("apps", app["id"]).get("site_id")
    if site_before is None:  # host proxy powstał w tym wdrożeniu
        if current:
            panel.db.update("apps", app["id"], site_id=None)
            panel.db.delete("sites", current)
    elif current:
        panel.db.update("sites", site_before["id"], **{k: v for k, v in site_before.items() if k != "id"})


async def _expose(panel: Any, job: Job, app: dict, node: dict, host_port: int | None, options: dict,
                  upstream_host: str | None = None, on_switch: Any = None) -> None:  # fmt: skip
    """Host proxy na bramce, DNS, certyfikat i test HTTP dla domen aplikacji.

    `on_switch` (wdrożenie bez przestojów) wołane raz, gdy bramka już kieruje na nowy port.
    """
    if not app["domains"] or not host_port:
        if app.get("site_id"):  # domeny usunięte → host proxy i jego rekordy DNS też
            job.log(t("deploy.unexposing"))
            await dns.remove_records(panel, app["site_id"])
            panel.db.update("apps", app["id"], site_id=None)
            panel.db.delete("sites", app["site_id"])
            await _push(panel, job)
        if on_switch:
            await on_switch()
        return
    job.log(t("deploy.exposing", domains=", ".join(app["domains"])))
    site = _upsert_site(panel, app, node, host_port, options, upstream_host)
    if not options.get("https") and site.get("cert_id"):
        panel.db.update("sites", site["id"], cert_id=None, ssl_forced=0)
        panel.db.update("apps", app["id"], cert_id=None)
    await _push(panel, job)
    if on_switch:
        await on_switch()

    try:
        if options.get("dns"):
            for line in await dns.ensure_records(panel, site):
                job.log(f"  DNS: {line}")
        else:
            await dns.remove_records(panel, site["id"])
    except (dns.DnsError, httpx.HTTPError) as exc:
        job.log(t("deploy.dns_failed", error=exc))

    if options.get("https"):
        if app.get("own_domain") in app["domains"]:
            await _own_https(panel, job, app, site, options)
        else:
            await _https(panel, job, app, site, options)

    await _check(panel, job, node, host_port, app["domains"][0], upstream_host)


async def _https(panel: Any, job: Job, app: dict, site: dict, options: dict) -> None:
    cert = certs.find_covering(panel, app["domains"])
    if cert:
        job.log(t("deploy.cert_reuse", id=cert["id"], domains=", ".join(cert["domains"])))
    else:
        cert_id = certs.create(panel, app["domains"])
        await certs.issue(panel, job, cert_id)
        cert = panel.db.get("certificates", cert_id)
    panel.db.update("sites", site["id"], cert_id=cert["id"], ssl_forced=int(bool(options.get("force_ssl", True))))
    panel.db.update("apps", app["id"], cert_id=cert["id"])
    await _push(panel, job)


async def _own_https(panel: Any, job: Job, app: dict, site: dict, options: dict) -> None:
    """Domena, której DNS ustawia ktoś inny: bez gotowego DNS-u strona działa po HTTP, a certyfikat wyda own_domain.check."""
    from . import own_domain

    old = panel.db.get("certificates", site["cert_id"]) if site.get("cert_id") else None
    if old and not certs.covers_all(old["domains"], app["domains"]):  # certyfikat poprzedniej domeny
        old = None
    if not certs.find_covering(panel, app["domains"]) and not await own_domain.ready(panel, app):
        panel.db.update("sites", site["id"], cert_id=None, ssl_forced=0)
        panel.db.update("apps", app["id"], cert_id=None)
        await _push(panel, job)
        job.log(t("own.set_dns", domain=app["own_domain"]))
        return
    if not certs.find_covering(panel, app["domains"]):
        cert_id = old["id"] if old else certs.create(panel, app["domains"])
        panel.db.update("sites", site["id"], cert_id=cert_id, ssl_forced=0)  # nieudane wydanie ponowi certs.auto_issue
        try:
            await certs.issue(panel, job, cert_id)
        except JobFailed as exc:  # aplikacja działa, tylko jeszcze bez HTTPS
            job.log(f"⚠ {exc}")
            return
    await _https(panel, job, app, panel.db.get("sites", site["id"]), options)


async def secure(panel: Any, job: Job, app_id: int) -> None:
    """HTTPS dla działającej strony, której właściciel właśnie skończył ustawiać DNS."""
    app = panel.db.get("apps", app_id)
    site = panel.db.get("sites", app["site_id"]) if app and app.get("site_id") else None
    if site and app.get("own_domain") in app["domains"]:
        await _own_https(panel, job, app, site, load(panel, app)[1])


def _routed(ip: str, subnets: list[str]) -> bool:
    import ipaddress

    try:
        address = ipaddress.ip_address(ip)
        return any(address in ipaddress.ip_network(s, strict=False) for s in subnets)
    except ValueError:
        return False


async def _check(panel: Any, job: Job, node: dict, port: int, domain: str, host: str | None = None) -> None:
    host = host or panel.node_upstream_host(node)
    client = panel.gateway_client()
    if not client or not host:
        return
    try:
        result = await client.post("/api/check", json={"url": f"http://{host}:{port}/", "host": domain})
    except (RemoteError, httpx.HTTPError) as exc:
        job.log(t("deploy.check_failed", error=exc))
        return
    if result.get("status"):
        job.log(t("deploy.check_ok", status=result["status"], ms=result.get("ms")))
    else:
        job.log(t("deploy.check_down", error=result.get("error")))


async def remove(panel: Any, job: Job, app_id: int, delete_data: bool) -> None:
    app = panel.db.get("apps", app_id)
    if not app:
        raise JobFailed(t("msg.no_app"))
    from . import git_deploy, remote_build, standby

    await git_deploy.forget(panel, job, app)
    if app.get("built_on"):
        await remote_build.forget(panel, app)
    await standby.forget(panel, job, app)
    node = panel.node(app["node_id"])
    if node and node["status"] == "paired":
        try:
            await relay.start_and_follow(
                panel.node_client(node), f"/api/apps/{app['slug']}/remove", {"delete_data": delete_data}, job, "  "
            )
        except (RemoteError, httpx.HTTPError) as exc:
            job.log(t("deploy.node_error_removing", error=exc))
    if app.get("site_id"):
        await dns.remove_records(panel, app["site_id"])
        panel.db.delete("sites", app["site_id"])
        await _push(panel, job)
    await dns.remove_records(panel, -app_id)  # rekordy gry (bez hosta proxy) — zapisane pod ujemnym numerem aplikacji
    await app_vpn.forget_app(panel, load(panel, app)[1])
    panel.db.delete("apps", app_id)
    panel.db.execute("DELETE FROM app_config_files WHERE app_id = ?", [app_id])
    panel.db.execute("DELETE FROM volume_backups WHERE app_id = ?", [app_id])  # sam harmonogram; pliki kopii zostają w magazynie
    from . import access, app_versions, databases, projects

    access.forget_app(panel, app_id)
    projects.forget(panel, projects.APP, app_id)
    env_groups.forget_app(panel, app_id)
    app_versions.forget(panel, app_id)
    databases.forget_app(panel, app_id, app["slug"], delete_data)
    job.log(t("deploy.removed", slug=app["slug"]))
    panel.plugins.emit("app.removed", app=app)
