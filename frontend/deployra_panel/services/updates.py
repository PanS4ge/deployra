"""Wbudowany aktualizator: sprawdzanie wydań, wersje komponentów i aktualizacja w tle.

Panel co kilka godzin pyta źródło wydań (GitHub Releases `owner/repo` albo własny
JSON). Gdy jest nowsza wersja, pokazuje baner „Dostępna aktualizacja” z wyborem:
aktualizuj / później / pomiń tę wersję. „Aktualizuj” uruchamia zadanie, które
po kolei zleca aktualizację węzłom, bramkom i na końcu samemu panelowi. Węzeł podmienia się sam;
panel i bramkę podmienia węzeł Deployry z tego samego hosta Dockera (bez kontenera-aktualizatora i bez
docker.sock w panelu), a starsze instalacje używają jeszcze sidecara `deployra-updater`. Zadanie czeka,
aż każdy komponent wstanie w nowej wersji. Panel podmienia się ostatni — po restarcie kończy zadanie
powiadomieniem.
"""

from __future__ import annotations

import asyncio
import re
import time
from urllib.parse import urlparse
from typing import Any

import httpx
from loguru import logger
from markupsafe import Markup, escape

from deployra_common import i18n as i18n_core
from deployra_common.client import RemoteError
from deployra_common.jobs import Job, JobFailed
from deployra_common.updates import is_newer, normalize, parse_version, same_version

from .. import __version__
from ..i18n import t

CHECK_INTERVAL = 6 * 3600
TICK = 600
FIRST_CHECK = 90
POLL = 4.0
REMOTE_TIMEOUT = 25 * 60  # budowanie ze źródeł na słabym serwerze potrafi trwać
IMAGE_TIMEOUT = 12 * 60  # gotowy obraz pobiera się krócej, a za tym węzłem czeka panel
DONE_GRACE = 120  # tyle czekamy po „zaktualizowano”, aż komponent zgłosi nową wersję
SNOOZE = 24 * 3600
PEER_SINCE = "1.3.0"  # od tej wersji węzeł umie podmienić panel i bramkę z tego samego hosta
LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")
# węzeł bez własnego aktualizatora, który może podmienić panel kontenerem aktualizatora (nie: wyłączony, bez Dockera, ze źródeł)
HELPER_REASONS = ("no_container", "not_backend", "no_updater")
REPO = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
GITHUB = "https://api.github.com/repos/"


# --- źródło wydań ------------------------------------------------------------------------------


def source(panel: Any) -> str:
    return str(panel.db.setting("update_repo") or panel.config.update_repo or "").strip()


def validate_source(value: str) -> str:
    value = value.strip().removeprefix("https://github.com/").removesuffix(".git").strip("/")
    if value and not (REPO.match(value) or value.startswith(("https://", "http://"))):
        raise ValueError(t("upd.bad_source"))
    return value


async def fetch_latest(src: str, transport: httpx.AsyncBaseTransport | None = None, beta: bool = False) -> dict[str, Any]:
    """Najnowsze wydanie: `{version, name, notes, url, published_at, is_beta}`."""
    headers = {"Accept": "application/vnd.github+json", "User-Agent": f"Deployra/{__version__}"}
    async with httpx.AsyncClient(timeout=15, follow_redirects=True, headers=headers, transport=transport) as client:
        if not REPO.match(src):
            response = await client.get(src)
            response.raise_for_status()
            data = response.json()
            if isinstance(data, list):
                releases = [r for r in data if parse_version(r.get("version") or r.get("tag_name"))]
                if not beta:
                    releases = [r for r in releases if (p := parse_version(r.get("version") or r.get("tag_name"))) and p[3] == 1]
                if not releases:
                    raise ValueError(t("upd.no_releases_private", source=src))
                best = max(releases, key=lambda r: parse_version(r.get("version") or r.get("tag_name")))
                raw = best.get("version") or best.get("tag_name")
                return _release(raw, best.get("name"), best.get("notes") or best.get("body"),
                                best.get("url") or best.get("html_url"), best.get("published_at") or best.get("date"))
            raw = data.get("version") or data.get("tag_name")
            return _release(raw, data.get("name"), data.get("notes") or data.get("body"), data.get("url") or data.get("html_url"),
                            data.get("published_at") or data.get("date"))  # fmt: skip
        if beta:
            response = await client.get(f"{GITHUB}{src}/releases", params={"per_page": 20})
            if response.status_code == 200:
                releases = [r for r in response.json() if not r.get("draft") and parse_version(r.get("tag_name"))]
                if releases:
                    best = max(releases, key=lambda r: parse_version(r.get("tag_name")))
                    return _release(best.get("tag_name"), best.get("name"), best.get("body"), best.get("html_url"), best.get("published_at"))
            elif response.status_code != 404:
                response.raise_for_status()
        else:
            response = await client.get(f"{GITHUB}{src}/releases/latest")
            if response.status_code == 200:
                data = response.json()
                return _release(data.get("tag_name"), data.get("name"), data.get("body"), data.get("html_url"), data.get("published_at"))
            elif response.status_code != 404:
                response.raise_for_status()

        # repozytorium bez wydań → najwyższy tag vX.Y.Z; prywatne repozytorium → tagi publicznego obrazu w GHCR
        tags = await client.get(f"{GITHUB}{src}/tags", params={"per_page": 100})
        if tags.status_code == 200:
            if beta:
                names = [tag.get("name") for tag in tags.json() if parse_version(tag.get("name"))]
            else:
                names = [tag.get("name") for tag in tags.json() if (p := parse_version(tag.get("name"))) and p[3] == 1]
            if names:
                best = max(names, key=parse_version)
                return _release(best, None, "", f"https://github.com/{src}/releases/tag/{best}", None)
        best = await _registry_latest(client, f"ghcr.io/{src.split('/')[0].lower()}/deployra-panel", beta=beta)
        if not best:
            raise ValueError(t("upd.no_releases_private", source=src))
        return _release(best, None, "", "", None)


async def _registry_latest(client: httpx.AsyncClient, image: str, beta: bool = False) -> str | None:
    """Najwyższy tag X.Y.Z publicznego obrazu (anonimowy token rejestru, jak przy `docker pull`)."""
    host, _, path = image.partition("/")
    token = await client.get(f"https://{host}/token", params={"scope": f"repository:{path}:pull"})
    if token.status_code != 200:
        return None
    listing = await client.get(f"https://{host}/v2/{path}/tags/list", params={"n": 1000},
                               headers={"Authorization": f"Bearer {token.json().get('token', '')}"})  # fmt: skip
    if listing.status_code != 200:
        return None
    names = [tag for tag in listing.json().get("tags") or [] if (p := parse_version(tag)) and (beta or p[3] == 1)]
    return max(names, key=parse_version) if names else None


def _release(raw: Any, name: Any, notes: Any, url: Any, published: Any) -> dict[str, Any]:
    pv = parse_version(raw)
    if pv is None:
        raise ValueError(t("upd.bad_release_version", version=repr(str(raw)[:40])))
    version = normalize(raw)
    link = str(url or "")
    is_beta = pv[3] == 0
    return {
        "version": version,
        "name": str(name or f"Deployra {version}")[:120],
        "notes": str(notes or "")[:20000],
        "url": link if link.startswith(("https://", "http://")) else "",
        "published_at": published,
        "is_beta": is_beta,
    }


def _error_text(exc: Exception, src: str) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        if code in (403, 429):
            return t("upd.rate_limited")
        if code == 404:
            return t("upd.not_found", source=src)
        return t("upd.http_status", source=src, code=code)
    if isinstance(exc, httpx.TimeoutException):
        return t("upd.timeout")
    if isinstance(exc, httpx.HTTPError):
        return t("upd.offline")
    return str(exc)


async def check(panel: Any, transport: httpx.AsyncBaseTransport | None = None) -> dict[str, Any]:
    src = source(panel)
    beta = bool(panel.db.setting("update_beta", False))
    previous = panel.db.setting("update_latest") or {}
    result: dict[str, Any] = {"checked_at": time.time(), "source": src, "error": None}
    if not src:
        result["error"] = t("upd.no_source")
    else:
        try:
            result.update(await fetch_latest(src, transport, beta=beta))
        except (httpx.HTTPError, ValueError) as exc:
            result["error"] = _error_text(exc, src)
            if previous.get("source") == src:  # zostawiamy ostatnią znaną wersję — baner nie znika przez chwilowy błąd
                result.update({k: previous[k] for k in ("version", "name", "notes", "url", "published_at", "is_beta") if k in previous})
    panel.db.set_setting("update_latest", result)
    version = result.get("version")
    if version and is_newer(version, __version__) and panel.db.setting("update_notified") != version:
        from . import alerts
        from .notify import Message

        await alerts.event(panel, "update_available", Message(t("alerts.title.update_available", name=version),
                                                              t("upd.notify_available", version=version, current=__version__), "info"))  # fmt: skip
        panel.db.set_setting("update_notified", version)
        panel.plugins.emit("update.available", version=version, current=__version__, release=result)
    return result


# --- baner i stan --------------------------------------------------------------------------


def latest(panel: Any) -> dict[str, Any]:
    return panel.db.setting("update_latest") or {}


def pending(panel: Any) -> dict[str, Any] | None:
    value = panel.db.setting("update_pending")
    if value and time.time() - float(value.get("started") or 0) < 2 * 3600:
        return value
    return None


def target_version(panel: Any) -> str:
    """Do jakiej wersji podciągamy komponenty: najnowsze wydanie albo (gdy go nie znamy) wersja panelu."""
    version = latest(panel).get("version")
    return version if version and is_newer(version, __version__) else __version__


def offer(panel: Any) -> dict[str, Any] | None:
    """Dane do banera albo None (brak aktualizacji, odłożona, pominięta)."""
    running = pending(panel)
    if running:
        return {"pending": running}
    info = latest(panel)
    version = info.get("version")
    if not version or not is_newer(version, __version__):
        return None
    if panel.db.setting("update_skip") == version or float(panel.db.setting("update_snooze") or 0) > time.time():
        return None
    return {**info, "current": __version__, "pending": None}


def notes_html(text: str) -> Markup:
    """Minimalny, bezpieczny podgląd notatek wydania (nagłówki, listy, reszta jako tekst)."""
    out: list[str] = []
    in_list = False
    for raw in (text or "").splitlines():
        line = raw.rstrip()
        bullet = re.match(r"^\s*[-*]\s+(.*)$", line)
        if in_list and not bullet:
            out.append("</ul>")
            in_list = False
        if bullet:
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{escape(bullet.group(1))}</li>")
        elif line.startswith("#"):
            out.append(f"<h4>{escape(line.lstrip('#').strip())}</h4>")
        elif line.strip():
            out.append(f"<p>{escape(line)}</p>")
    if in_list:
        out.append("</ul>")
    return Markup("".join(out))


def describe(info: dict[str, Any]) -> str:
    """Opis stanu aktualizatora w języku użytkownika (krok z paczki + szczegóły ze skryptu)."""
    step = info.get("step")
    if not step:
        return str(info.get("message") or "")
    text = t("updater." + step, version=info.get("target") or "")
    detail = info.get("message") or ""
    return f"{text} — {detail}" if info.get("state") == "error" and detail else text


# --- komponenty ----------------------------------------------------------------------------


async def components(panel: Any, log_lines: int = 0) -> list[dict[str, Any]]:
    """Panel, bramki i sparowane węzły z wersją i stanem aktualizatora (własnego albo przez węzeł obok)."""
    items: list[dict[str, Any]] = [
        {"key": "panel", "name": t("upd.comp_panel"), "icon": "window-stack", "online": True, "version": __version__,
         "update": panel.updates.info(log_lines), "client": None, "address": panel.db.setting("panel_domain") or None},
    ]  # fmt: skip
    remote: list[tuple[str, str, str, Any, str | None]] = []
    hub = panel.gateway()
    gateways = [g for g in panel.gateways() if g.get("secret")]
    for gw in gateways:
        if hub and gw["id"] == hub["id"]:
            key, name, icon = "gateway", t("upd.comp_gateway"), "diagram-3"
        elif gw.get("role") == "edge":
            key, name, icon = "edge", t("upd.comp_edge"), "signpost-split"
        else:
            key, name, icon = f"gw-{gw['id']}", t("upd.comp_gateway"), "diagram-3"
        if len(gateways) > 1 and gw.get("public_host"):
            name = f"{name} · {gw['public_host']}"
        remote.append((key, name, icon, panel.client_for_gateway(gw), gw.get("public_host")))
    for node in panel.db.all("nodes"):
        if node["status"] == "paired" and node.get("secret"):
            address = node.get("tunnel_ip") if node["transport"] == "tunnel" else urlparse(node.get("api_url") or "").hostname
            remote.append((f"node-{node['id']}", node["name"], "hdd-network", panel.node_client(node), address))

    async def fetch(key: str, name: str, icon: str, client: Any, address: str | None) -> dict[str, Any]:
        item = {"key": key, "name": name, "icon": icon, "online": False, "version": None, "update": None, "client": client, "error": None,
                "address": address, "peers": []}  # fmt: skip
        try:
            data = await asyncio.wait_for(client.get("/api/update", params={"log": log_lines} if log_lines else None), 8)
            item.update(online=True, version=data.get("version"), update={k: v for k, v in data.items() if k not in ("service", "version")})
        except RemoteError as exc:
            item["error"] = exc.detail
            return item
        except (httpx.HTTPError, asyncio.TimeoutError):
            item["error"] = t("upd.not_responding")
            return item
        if key.startswith("node-") and not is_newer(PEER_SINCE, item["version"] or "0.0.0"):
            try:
                item["peers"] = (await asyncio.wait_for(client.get("/api/update/peers"), 8)).get("peers") or []
            except (RemoteError, httpx.HTTPError, asyncio.TimeoutError):
                pass
        if key.startswith("node-"):
            try:  # wejście i strony statyczne (nginx) — węzły od 3.2.3
                item["services"] = (await asyncio.wait_for(client.get("/api/update/system"), 8)).get("services") or []
            except (RemoteError, httpx.HTTPError, asyncio.TimeoutError):
                item["services"] = []
        return item

    items += await asyncio.gather(*(fetch(*args) for args in remote))
    _link_peers(items)  # przed pomocnikiem — panel i bramkę podmienia tylko węzeł z własnym aktualizatorem
    items = _node_extras(items)
    for item in items:
        update = item.get("update") or {}
        if item["key"].startswith("node-") and item["online"] and not update.get("available") and update.get("reason", "no_updater") in HELPER_REASONS:
            item["update"] = {**update, "available": True, "mode": "helper"}
    target = target_version(panel)
    for item in items:
        item["behind"] = bool(item["version"] and not item.get("service") and is_newer(target, item["version"]))
    return items


SERVICE_ICONS = {"ingress": "door-open", "static": "file-earmark-richtext"}


def _image_version(image: str | None) -> str | None:
    """`ghcr.io/pans4ge/deployra-wg:1.2.4` → `1.2.4` (tag obrazu jako wersja bramki, której panel nie może zapytać)."""
    tag = (image or "").rsplit("/", 1)[-1].partition(":")[2]
    return normalize(tag) if parse_version(tag) else None


def _node_extras(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Pod każdym węzłem: bramki z jego hosta, których panel nie zna albo nie dosięga (np. sparowane po adresie z cudzej sieci
    WireGuard), i usługi węzła na obrazach nginx (wejście, strony statyczne) — wszystko do zaktualizowania przez ten węzeł."""
    claimed = {(i.get("via") or {}).get("container") for i in items}
    # bramka z własnym aktualizatorem nie ma `via`, ale to wciąż ten sam kontener, który widzi węzeł obok — bez tego byłaby na liście
    # dwa razy, a druga aktualizacja szukałaby kontenera podmienionego przez pierwszą
    known = [i for i in items if not i["key"].startswith("node-") and i["online"] and not i.get("via")]
    claimed |= {(i.get("update") or {}).get("container") for i in known}
    nameless = {i["address"] for i in known if i["key"] != "panel" and i.get("address") and not (i.get("update") or {}).get("container")}
    out: list[dict[str, Any]] = []
    for item in items:
        out.append(item)
        if not (item["key"].startswith("node-") and item["online"]):
            continue
        node_id = item["key"].removeprefix("node-")
        for peer in item.get("peers") or []:
            if peer.get("component") != "gateway" or peer["id"] in claimed:
                continue
            if item["address"] in nameless:  # bramka nie podała swojego kontenera — poznajemy ją po adresie maszyny
                nameless.discard(item["address"])
                continue
            update = {"available": True, "mode": "node"}
            if peer.get("state") in ("queued", "running", "error", "done"):
                update.update(state=peer["state"], target=peer.get("target"), step=peer.get("step"), message=peer.get("message", ""),
                              updated=peer.get("updated"))  # fmt: skip
            out.append({"key": f"peer-{node_id}-{peer['name']}", "name": t("upd.comp_gateway_on", node=item["name"], container=peer["name"]),
                        "icon": "diagram-3", "online": True, "version": _image_version(peer.get("image")), "update": update, "client": None,
                        "error": None, "address": item["address"], "peers": [], "sub": True,
                        "via": {"key": item["key"], "name": item["name"], "client": item["client"], "component": "gateway",
                                "container": peer["id"], "peer": peer["name"]}})  # fmt: skip
        for service in item.get("services") or []:
            running = service.get("state") == "running"
            port = f":{service['port']}" if service.get("port") else ""
            out.append({"key": f"svc-{node_id}-{service['kind']}", "name": t(f"upd.comp_{service['kind']}", node=item["name"]),
                        "icon": SERVICE_ICONS.get(service["kind"], "box"), "online": True, "version": service["image"], "client": None,
                        "error": None, "address": f"{item['address'] or ''}{port}" or None, "peers": [], "sub": True,
                        "service": {"kind": service["kind"], "node_id": int(node_id), "client": item["client"], "node": item["name"]},
                        "update": {"available": True, "mode": "refresh", "state": None if running else "error",
                                   "message": "" if running else str(service.get("state"))},
                        "newer_local": service.get("newer_local")})  # fmt: skip
    return out


def _link_peers(items: list[dict[str, Any]]) -> None:
    """Panel i bramki bez własnego aktualizatora → węzeł na tym samym hoście, który podmieni ich kontener.

    Dokładnie: po ID kontenera (komponent podaje własne, węzeł 1.3.0+ listuje sąsiadów). Gdy węzeł jest starszy,
    zgadujemy po adresie (bramka i węzeł pod tym samym IP, panel obok węzła lokalnego) — węzeł zostanie wtedy
    najpierw zaktualizowany, a kontener znaleziony po aktualizacji."""
    nodes = [i for i in items if i["key"].startswith("node-") and i["online"]]
    for item in items:
        if item["key"].startswith("node-") or not item["online"] or (item["update"] or {}).get("available"):
            continue
        component = "panel" if item["key"] == "panel" else "gateway"
        own = (item["update"] or {}).get("container")
        via, peer = None, None
        for node in nodes:
            peer = next((p for p in node["peers"] if own and p["id"] == own), None)
            if peer:
                via = node
                break
        if not via:
            for node in nodes:
                local = node["address"] in LOCAL_HOSTS
                if (component == "panel" and local) or (component == "gateway" and item["address"] and item["address"] == node["address"]):
                    via = node
                    peer = next((p for p in node["peers"] if p["component"] == component), None) if len(node["peers"]) else None
                    break
        if not via or not ((via["update"] or {}).get("available") or peer):
            continue
        item["via"] = {"key": via["key"], "name": via["name"], "client": via["client"], "component": component,
                       "container": peer["id"] if peer else None, "peer": peer["name"] if peer else None}  # fmt: skip
        update = dict(item["update"] or {})
        update.update(available=True, mode="node")
        if peer and peer.get("state") in ("queued", "running", "error", "done"):
            update.update(state=peer["state"], target=peer.get("target"), step=peer.get("step"), message=peer.get("message", ""))
        item["update"] = update


# --- aktualizacja ------------------------------------------------------------------------------


def start(panel: Any, target: str | None = None, only: set[str] | None = None, auto: bool = False) -> Job:
    if any(job.kind == "update" and not job.done for job in panel.jobs.list()):
        raise LookupError(t("upd.already_running"))
    version = normalize(target or target_version(panel))
    if only:  # świadomie wybrany komponent: „zostaje w starej wersji” przestaje obowiązywać
        release(panel, only)
    title = t("upd.job_title_auto" if auto else "upd.job_title", version=version)
    return panel.jobs.start("update", title, lambda job: run(panel, job, version, only))


async def run(panel: Any, job: Job, target: str, only: set[str] | None = None) -> dict[str, Any]:
    from . import resources

    items = [c for c in await components(panel) if only is None or c["key"] in only]
    todo, services, later = [], [], []  # later — do ponowienia: nie odpowiadają, mają zacięty Docker albo się nie udało
    stuck = {f"node-{n}" for n in list(resources.LATEST) if resources.health(n)["stuck"]}
    for item in items:
        if item.get("service"):
            if f"node-{item['service']['node_id']}" not in stuck:
                services.append(item)
        elif only is None and held(panel, item["key"], target):
            job.log(t("upd.held", name=item["name"], version=item["version"] or "?"))
        elif not item["online"]:
            job.log(t("upd.skip_offline", name=item["name"], error=item.get("error") or "offline"))
            later.append(item)
        elif not is_newer(target, item["version"]):
            job.log(t("upd.already_at", name=item["name"], version=item["version"]))
        elif not (item["update"] or {}).get("available"):
            job.log(t("upd.no_updater", name=item["name"]))
        elif stuck & {item["key"], (item.get("via") or {}).get("key")}:  # bez Dockera nie ma jak podmienić kontenera
            job.log(t("upd.skip_stuck", name=item["name"]))
            later.append(item)
        else:
            todo.append(item)
    if not todo and not services:
        job.log(t("upd.nothing"))
        _remember(panel, job, target, items, later)
        return {"updated": []}

    # najpierw węzły (równolegle) — także te, które potem podmienią panel albo bramkę — potem bramki, na końcu panel
    nodes = [c for c in todo if c["key"].startswith("node-")]
    results: dict[str, bool] = {}
    if nodes:
        done = await asyncio.gather(*((_helper if (c["update"] or {}).get("mode") == "helper" else _remote)(job, c, target) for c in nodes))
        results.update({c["key"]: ok for c, ok in zip(nodes, done)})
    for item in services:  # nginx wejścia i stron statycznych: świeży obraz tylko, gdy węzeł żyje (po swojej aktualizacji)
        results[item["key"]] = await _refresh_service(panel, job, item)
    for item in (c for c in todo if c["key"] in ("edge", "gateway") or c["key"].startswith(("gw-", "peer-"))):
        results[item["key"]] = await (_peer(panel, job, item, target) if item.get("via") else _remote(job, item, target))
    later += [c for c in todo if results.get(c["key"]) is False]
    _remember(panel, job, target, items, later)
    me = next((c for c in todo if c["key"] == "panel"), None)
    if me and (me.get("via") or {}).get("key") in {c["key"] for c in later}:  # ten węzeł miał podmienić panel
        job.log(t("upd.panel_stays", node=me["via"]["name"]))
        results["panel"] = False
    elif me:  # kłopot jednego węzła nie wstrzymuje panelu: nowszy panel obsługuje starsze węzły
        if later:
            job.log(t("upd.panel_goes_on", names=_names(later)))
        results["panel"] = await (_peer(panel, job, me, target) if me.get("via") else _self(panel, job, target))
    failed = [c for c in [*todo, *services] if results.get(c["key"]) is False]
    if failed:
        raise JobFailed(t("upd.failed", names=_names(failed)))
    return {"updated": [c["name"] for c in [*todo, *services] if c["key"] in results]}


def _names(items: list[dict[str, Any]]) -> str:
    return ", ".join(i["name"] for i in items)


def _remember(panel: Any, job: Job, target: str, tried: list[dict[str, Any]], later: list[dict[str, Any]]) -> None:
    """Lista „do ponowienia”: nowe nieudane + starsze, których ta aktualizacja nie dotyczyła. Panel ma własny stan."""
    keys = {i["key"] for i in tried}
    old = [r for r in (panel.db.setting("update_retry") or {}).get("items") or [] if r["key"] not in keys]
    new = [{"key": i["key"], "name": i["name"]} for i in later if i["key"] != "panel"]
    panel.db.set_setting("update_retry", {"target": target, "job_id": job.id, "items": old + new} if old or new else None)


def retry_list(panel: Any, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Komponenty do ponowienia, które nadal są w starej wersji; nadrobione i usunięte z panelu wypadają z listy."""
    stored = panel.db.setting("update_retry") or {}
    wanted = {r["key"] for r in stored.get("items") or []}
    if not wanted:
        return []
    target = target_version(panel)
    left = [i for i in items if i["key"] in wanted and (not i.get("version") or is_newer(target, i["version"]))]
    if len(left) != len(wanted):
        rows = [{"key": i["key"], "name": i["name"]} for i in left]
        panel.db.set_setting("update_retry", {**stored, "items": rows} if rows else None)
    return left


# --- po nieudanej aktualizacji: polecenie na SSH albo zostanie w obecnej wersji ---


def held(panel: Any, key: str, target: str) -> bool:
    """Administrator zostawił ten węzeł w starej wersji. Dotyczy jednego wydania — następne zostanie zaproponowane."""
    return same_version((panel.db.setting("update_hold") or {}).get(key), target)


def hold(panel: Any, key: str) -> str:
    """Zostawia węzeł z listy „do ponowienia” w obecnej wersji. Zwraca jego nazwę."""
    stored = panel.db.setting("update_retry") or {}
    row = next((r for r in stored.get("items") or [] if r["key"] == key and key.startswith("node-")), None)
    if not row:
        raise LookupError(t("upd.not_waiting"))
    panel.db.set_setting("update_hold", {**(panel.db.setting("update_hold") or {}), key: target_version(panel)})
    rows = [r for r in stored["items"] if r["key"] != key]
    panel.db.set_setting("update_retry", {**stored, "items": rows} if rows else None)
    return row["name"]


def release(panel: Any, keys: set[str]) -> None:
    stored = panel.db.setting("update_hold") or {}
    if keys & stored.keys():
        panel.db.set_setting("update_hold", {k: v for k, v in stored.items() if k not in keys} or None)


def ssh_command(panel: Any, item: dict[str, Any], target: str) -> str | None:
    """Ta sama podmiana kontenera co z panelu, ale uruchomiona ręcznie na serwerze. Obraz pobiera się osobno, więc przerwane
    pobieranie można powtórzyć, a pomocnik działa w tle — zerwane SSH nie zostawi serwera bez węzła."""
    from .sync import DEFAULT_IMAGES

    images = (panel.db.setting("image_prefix") or DEFAULT_IMAGES).strip().rstrip("-")
    mode = (item.get("update") or {}).get("mode")
    if not item["key"].startswith("node-") or mode in ("native", "source") or not re.fullmatch(r"[A-Za-z0-9._:-]+(/[A-Za-z0-9._-]+)+", images):
        return None
    version = normalize(target)
    image = f"{images}-backend:{version}"
    return "\n".join((
        f"sudo docker pull {image} && \\",
        "{ sudo docker rm deployra-backend-update 2>/dev/null; \\",
        "sudo docker run -d --rm --name deployra-backend-update --network none --label deployra.system=updater \\",
        f"  --volumes-from deployra-backend {image} \\",
        f"  python -m deployra_backend.services.self_update deployra-backend {version} && \\",
        "sudo docker logs -f deployra-backend-update; }",
    ))


async def _refresh_service(panel: Any, job: Job, item: dict[str, Any]) -> bool:
    """Wejście / strony statyczne: węzeł pobiera obraz nginx na nowo; gdy się zmienił, kontener powstaje od nowa."""
    service, name = item["service"], item["name"]
    try:
        result = await service["client"].post(f"/api/update/system/{service['kind']}", timeout=300)
    except RemoteError as exc:
        job.log(f"✖ {name}: {exc.detail}")
        return False
    except httpx.HTTPError:
        job.log(f"✖ {name}: {t('upd.not_responding')}")
        return False
    if not result.get("changed"):
        job.log(t("upd.service_current", name=name, image=result.get("image") or item["version"]))
        return True
    if result.get("needs_config"):
        from .node_ingress import sync_node

        try:
            await sync_node(panel, panel.node(service["node_id"]))
        except Exception as exc:  # noqa: BLE001
            job.log(f"✖ {name}: {exc}")
            return False
    job.log(t("upd.service_refreshed", name=name, image=result.get("image") or item["version"]))
    return True


async def _remote(job: Job, item: dict[str, Any], target: str) -> bool:
    name, client = item["name"], item["client"]
    try:
        info = await client.post("/api/update", json={"version": target})
    except RemoteError as exc:
        job.log(f"✖ {name}: {exc.detail}")
        return False
    except httpx.HTTPError:
        job.log(f"✖ {name}: {t('upd.not_responding')}")
        return False
    job.log(f"{name}: {item['version']} → {target} ({t('updates.mode.' + str(info.get('mode')))})")
    return await _await_version(job, item, target)


async def _await_version(job: Job, item: dict[str, Any], target: str, stuck: Any = None) -> bool:
    """Czeka, aż komponent zgłosi nową wersję (po drodze restart i postęp z pliku stanu aktualizatora). `stuck` —
    dodatkowe sprawdzenie (np. czy aktualizator już się zakończył), które przerywa czekanie z powodem."""
    name, client = item["name"], item["client"]
    limit = REMOTE_TIMEOUT if (item.get("update") or {}).get("mode") in ("source", "native") else IMAGE_TIMEOUT
    deadline = time.monotonic() + limit
    last, offline, done_at = None, False, None
    returned, gone = False, 0  # wrócił po przerwie; ile razy z rzędu nie było już aktualizatora
    while time.monotonic() < deadline:
        await asyncio.sleep(POLL)
        try:
            data = await asyncio.wait_for(client.get("/api/update"), 10)
        except (RemoteError, httpx.HTTPError, asyncio.TimeoutError):
            if not offline:
                job.log(t("upd.restarting", name=name))
                offline = True
            continue
        returned, offline = returned or offline, False
        if same_version(data.get("version"), target):
            job.log(t("upd.running_version", name=name, version=target))
            return True
        message = describe(data)
        if message and message != last:
            job.log(f"{name}: {message}")
            last = message
        reason = await stuck() if stuck else None
        if reason:
            job.log(f"✖ {name}: {reason}")
            return False
        if not same_version(data.get("target"), target):
            continue
        if returned and not stuck and data.get("state") == "running" and data.get("mode") == "image" and data.get("step") != "launching":
            gone = gone + 1 if await _updater_gone(client) else 0
            if gone >= 2:  # za drugim razem: aktualizator mógł właśnie skończyć i zapisać wynik
                job.log(f"✖ {name}: {t('updater.interrupted')}")
                return False
        if data.get("state") == "error":
            await _log_tail(job, name, client)
            return False
        if data.get("state") == "done":
            done_at = done_at or time.monotonic()
            if time.monotonic() - done_at > DONE_GRACE:
                job.log(t("upd.still_old", name=name, version=data.get("version"), target=target))
                return False
    job.log(t("upd.wait_timeout", name=name, minutes=limit // 60))
    return False


async def _updater_gone(client: Any) -> bool:
    """Węzeł wrócił w starej wersji, a kontenera aktualizatora już nie ma. Nowsze węzły same zgłaszają przerwanie."""
    try:
        containers = await asyncio.wait_for(client.get("/api/containers"), 10)
    except (RemoteError, httpx.HTTPError, asyncio.TimeoutError):
        return False
    if not isinstance(containers, list) or not backend_container(containers):  # niepełna lista albo to nie węzeł
        return False
    return not any(c.get("system") == "updater" and c.get("state") not in ("created", "exited", "dead") for c in containers)


def helper_spec(containers: list[dict], info: dict, target: str) -> dict[str, Any]:
    """Kontener aktualizatora dla węzła bez własnego: nowy obraz backendu z `self_update` — pobiera wersję, podmienia
    kontener węzła z tą samą konfiguracją i wraca do starego, gdy nowy nie wstanie. Nowy obraz, więc działa też na
    starych węzłach (nie potrzebuje ich kodu); stare wolumeny i docker.sock — jak w kontenerze węzła."""
    from deployra_common.updates import normalize as norm

    image = (info.get("Config") or {}).get("Image") or ""
    repo = image.split("@", 1)[0].rsplit(":", 1)[0] if ":" in image.rsplit("/", 1)[-1] else image.split("@", 1)[0]
    if "/" not in repo:
        raise LookupError(t("upd.helper_local_image", image=image))
    env = dict(item.split("=", 1) for item in (info.get("Config") or {}).get("Env") or [] if "=" in item)
    data_dir = env.get("DEPLOYRA_DATA", "/var/lib/deployra")
    mounts = {m.get("Destination"): m for m in info.get("Mounts") or []}
    data = mounts.get(data_dir)
    sock = next((mounts[s] for s in ("/var/run/docker.sock", "/run/docker.sock") if s in mounts), None)
    if not data or not sock:
        raise LookupError(t("upd.helper_no_mounts", path=data_dir))
    name = (info.get("Name") or "deployra-backend").lstrip("/")
    version = norm(target)
    return {
        "name": f"{name}-update", "image": f"{repo}:{version}", "restart": "no", "network": "none", "pull": True,
        "command": ["python", "-m", "deployra_backend.services.self_update", info["Id"], version],
        "env": {"DEPLOYRA_DATA": data_dir, "DEPLOYRA_LANG": env.get("DEPLOYRA_LANG", "")},
        "volumes": [{"source": data.get("Name") or data["Source"], "target": data_dir}, {"source": sock["Source"], "target": sock["Destination"]}],
        "labels": {"deployra.updater": "panel"},
    }


def backend_container(containers: list[dict]) -> dict | None:
    """Kontener węzła Deployry na hoście: etykieta deployra.system=backend albo obraz …/deployra-backend (dokładnie jeden)."""
    found = [c for c in containers if c.get("system") == "backend"] or [
        c for c in containers if str(c.get("image") or "").split("@")[0].rsplit(":", 1)[0].endswith("deployra-backend") and c.get("state") == "running"
    ]
    return found[0] if len(found) == 1 else None


async def _helper(job: Job, item: dict[str, Any], target: str) -> bool:
    """Węzeł bez własnego aktualizatora: panel stawia na nim kontener aktualizatora (przez API kontenerów węzła)."""
    from . import relay

    name, client = item["name"], item["client"]
    try:
        containers = await client.get("/api/containers")
        backend = backend_container(containers)
        if not backend:
            raise LookupError(t("upd.helper_no_backend"))
        spec = helper_spec(containers, await client.get(f"/api/containers/{backend['id']}"), target)
        try:  # pozostałość po poprzedniej próbie
            await client.delete(f"/api/containers/{spec['name']}", params={"force": "true"})
        except RemoteError:
            pass
        job.log(t("upd.helper_start", name=name, image=spec["image"]))
        await relay.start_and_follow(client, "/api/containers", spec, job, "  ")
    except (RemoteError, httpx.HTTPError, LookupError, JobFailed) as exc:
        job.log(f"✖ {name}: {getattr(exc, 'detail', None) or exc}")
        return False
    exited: dict[str, float] = {}

    async def stuck() -> str | None:
        """Aktualizator skończył, a węzeł dalej w starej wersji: błąd (log aktualizatora) albo wycofanie zmian."""
        try:
            state = ((await client.get(f"/api/containers/{spec['name']}")).get("State") or {})
        except (RemoteError, httpx.HTTPError):
            return None
        if state.get("Status") != "exited":
            return None
        exited.setdefault("at", time.monotonic())
        if state.get("ExitCode") == 0 and time.monotonic() - exited["at"] < DONE_GRACE:
            return None  # skończył dobrze — nowy węzeł jeszcze wstaje
        try:
            lines = (await client.get(f"/api/containers/{spec['name']}/logs", params={"tail": 15})).get("lines") or []
        except (RemoteError, httpx.HTTPError):
            lines = []
        for line in lines:
            job.log(f"    {line}")
        return t("upd.helper_failed", code=state.get("ExitCode"))

    ok = await _await_version(job, item, target, stuck)
    if ok:
        try:  # aktualizator skończył — sprzątamy po nim
            await client.delete(f"/api/containers/{spec['name']}", params={"force": "true"})
        except (RemoteError, httpx.HTTPError):
            pass
    return ok


async def _peer(panel: Any, job: Job, item: dict[str, Any], target: str) -> bool:
    """Panel albo bramka bez własnego aktualizatora: kontener podmienia węzeł z tego samego hosta."""
    via, name = item["via"], item["name"]
    client = via["client"]
    container, peer_name = via.get("container"), via.get("peer")
    if not container:  # węzeł był starszy — po jego aktualizacji szukamy kontenera jeszcze raz
        try:
            peers = (await asyncio.wait_for(client.get("/api/update/peers"), 10)).get("peers") or []
        except (RemoteError, httpx.HTTPError, asyncio.TimeoutError):
            peers = []
        own = (item["update"] or {}).get("container")
        found = [p for p in peers if p["id"] == own] or [p for p in peers if p["component"] == via["component"]]
        if len(found) != 1:
            job.log(t("upd.no_updater", name=name))
            return False
        container, peer_name = found[0]["id"], found[0]["name"]
    if item["key"] == "panel":
        panel.db.set_setting("update_pending", {"target": target, "job_id": job.id, "started": time.time(), "via": via["name"]})
        from . import watchdog

        await watchdog.before_restart(panel)
    try:
        await client.post("/api/update/peer", json={"container": container, "version": target})
    except (RemoteError, httpx.HTTPError) as exc:
        job.log(f"✖ {name}: {getattr(exc, 'detail', None) or t('upd.not_responding')}")
        if item["key"] == "panel":
            panel.db.set_setting("update_pending", None)
        return False
    job.log(t("upd.via_node", name=name, node=via["name"], current=item["version"], version=target))
    deadline = time.monotonic() + REMOTE_TIMEOUT
    last, done_at = None, None
    while time.monotonic() < deadline:
        await asyncio.sleep(POLL)
        if item.get("client"):  # bramka: liczy się wersja, którą sama zgłasza
            try:
                data = await asyncio.wait_for(item["client"].get("/api/update"), 10)
                if same_version(data.get("version"), target):
                    job.log(t("upd.running_version", name=name, version=target))
                    return True
            except (RemoteError, httpx.HTTPError, asyncio.TimeoutError):
                pass
        try:
            peers = (await asyncio.wait_for(client.get("/api/update/peers", params={"log": peer_name}), 10)).get("peers") or []
        except (RemoteError, httpx.HTTPError, asyncio.TimeoutError):
            continue
        peer = next((p for p in peers if p["name"] == peer_name), None)
        if not peer or not same_version(peer.get("target"), target):
            continue
        message = describe(peer)
        if message and message != last:
            job.log(f"{name}: {message}")
            last = message
        if peer.get("state") == "error":
            for line in (peer.get("log") or [])[-15:]:
                job.log(f"    {line}")
            if item["key"] == "panel":
                panel.db.set_setting("update_pending", None)
            return False
        if peer.get("state") == "done" and not item.get("client") and item["key"] != "panel":
            job.log(t("upd.running_version", name=name, version=target))  # bramki nie da się zapytać — wierzymy węzłowi, że podmienił
            return True
        if peer.get("state") == "done":
            done_at = done_at or time.monotonic()
            if item["key"] == "panel" or time.monotonic() - done_at > DONE_GRACE:
                if item["key"] == "panel":  # stary panel nadal żyje, choć węzeł zgłosił koniec — obraz się nie zmienił
                    job.log(t("upd.panel_not_replaced", version=__version__))
                    panel.db.set_setting("update_pending", None)
                else:
                    job.log(t("upd.still_old", name=name, version=item["version"], target=target))
                return False
    job.log(t("upd.wait_timeout", name=name, minutes=REMOTE_TIMEOUT // 60))
    return False


async def _log_tail(job: Job, name: str, client: Any) -> None:
    try:
        data = await client.get("/api/update", params={"log": 15})
    except (RemoteError, httpx.HTTPError):
        data = {}
    job.log(f"✖ {name}: {describe(data) or t('upd.update_failed')}")
    for line in data.get("log") or []:
        job.log(f"    {line}")


async def _self(panel: Any, job: Job, target: str) -> bool:
    agent = panel.updates
    panel.db.set_setting("update_pending", {"target": target, "job_id": job.id, "started": time.time()})
    from . import watchdog

    await watchdog.before_restart(panel)
    try:
        agent.request(target)
    except (LookupError, ValueError) as exc:
        panel.db.set_setting("update_pending", None)
        job.log(f"✖ Panel: {exc}")
        return False
    job.log(t("upd.panel_requested", current=__version__, version=target))
    deadline = time.monotonic() + REMOTE_TIMEOUT
    last = None
    while time.monotonic() < deadline:
        await asyncio.sleep(POLL)
        info = agent.info()
        message = describe(info)
        if message and message != last:
            job.log(f"Panel: {message}")
            last = message
        if info["state"] == "error":
            for line in agent.info(15).get("log") or []:
                job.log(f"    {line}")
            panel.db.set_setting("update_pending", None)
            return False
        if info["state"] == "done":
            # kontener już podmieniony, a my nadal żyjemy? to znaczy, że obraz się nie zmienił
            await asyncio.sleep(DONE_GRACE)
            job.log(t("upd.panel_not_replaced", version=__version__))
            panel.db.set_setting("update_pending", None)
            return False
    job.log(t("upd.wait_timeout", name="Panel", minutes=REMOTE_TIMEOUT // 60))
    panel.db.set_setting("update_pending", None)
    return False


def finish_pending(panel: Any) -> None:
    """Po starcie panelu: czy aktualizacja, w trakcie której się zrestartował, się udała."""
    value = panel.db.setting("update_pending")
    if not value:
        return
    target = value.get("target")
    job_id = value.get("job_id")
    job = panel.jobs.get(job_id) if job_id else None

    if same_version(__version__, target) or is_newer(__version__, target):
        retry = panel.db.setting("update_retry") or {}
        names = ", ".join(r["name"] for r in retry.get("items") or []) if retry.get("job_id") == job_id else ""
        panel.notify(t("upd.notify_partial", version=__version__, names=names) if names else t("upd.notify_done", version=__version__),
                     "warn" if names else "ok")  # fmt: skip
        if job:
            if names:
                job.log(t("upd.retry_note", names=names))
            job.status = "ok"
            job.finished = time.time()
            job.error = None
            job.log(f"✔ Panel: {t('upd.notify_done', version=__version__)}")
            if hasattr(panel.jobs, "save_job"):
                panel.jobs.save_job(job)
        panel.db.set_setting("update_pending", None)
        return
    info = panel.updates.info()
    if info["state"] == "error":
        err_msg = describe(info) or "Błąd aktualizacji"
        panel.notify(t("upd.notify_failed", version=target, error=err_msg), "err")
        if job:
            job.status = "error"
            job.error = err_msg
            job.finished = time.time()
            job.log(f"✖ Panel: {err_msg}")
            if hasattr(panel.jobs, "save_job"):
                panel.jobs.save_job(job)
    elif value.get("via"):  # węzeł podmienił panel, ale wstała stara wersja = pomocnik się wycofał
        err_msg = t("upd.rolled_back_via", node=value["via"])
        panel.notify(t("upd.notify_failed", version=target, error=err_msg), "err")
        if job:
            job.status, job.error, job.finished = "error", err_msg, time.time()
            job.log(f"✖ Panel: {err_msg}")
            if hasattr(panel.jobs, "save_job"):
                panel.jobs.save_job(job)
    elif time.time() - float(value.get("started") or 0) > 3600:
        panel.notify(t("upd.notify_unfinished", version=target), "err")
        if job:
            job.status = "error"
            job.error = "Przekroczono limit czasu aktualizacji"
            job.finished = time.time()
            if hasattr(panel.jobs, "save_job"):
                panel.jobs.save_job(job)
    else:
        return  # aktualizacja jeszcze trwa (np. buduje się obraz)
    panel.db.set_setting("update_pending", None)


async def loop(panel: Any) -> None:
    """Co TICK sprawdza, czy minął interwał; przy nowej wersji i włączonym auto-update — aktualizuje."""
    await asyncio.sleep(FIRST_CHECK)
    while True:
        i18n_core.current.set(panel.default_language or i18n_core.DEFAULT)
        try:
            if panel.db.setting("update_check", True) and source(panel):
                last = float(latest(panel).get("checked_at") or 0)
                if time.time() - last > CHECK_INTERVAL:
                    info = await check(panel)
                    version = info.get("version")
                    is_beta = info.get("is_beta", False)
                    auto_allowed = panel.db.setting("update_auto", False)
                    beta_opt_in = bool(panel.db.setting("update_beta", False))
                    if (version and not info.get("error") and is_newer(version, __version__) and auto_allowed
                            and (not is_beta or beta_opt_in)
                            and panel.db.setting("update_skip") != version and not pending(panel)):  # fmt: skip
                        logger.info(f"Automatyczna aktualizacja do {version}")
                        start(panel, version, auto=True)
        except Exception as exc:  # noqa: BLE001 — pętla nie może paść
            logger.error(f"Sprawdzanie aktualizacji: {exc}")
        await asyncio.sleep(TICK)
