"""Udostępnianie plików linkiem: plik leży na wybranym węźle, a pobiera się go spod domeny kierowanej na bramkę.

Droga pobierania: domena → bramka → panel (`/_dl/<token>`, bez logowania) → węzeł. Panel pilnuje hasła, limitu pobrań i terminu,
a węzeł zna tylko identyfikator pliku i nie wystawia żadnego portu.

Domeną linku może być:
- adres panelu (`domain` puste),
- host proxy, który już jest: bramka dostaje dla niego dodatkową lokalizację `/_dl/`, reszta strony działa jak dotąd,
- nowa domena tylko na pliki: osobny host kierowany na `/_dl/` panelu, więc panelu pod nią nie widać.

Pobranie liczy się raz, przy starcie. Przeglądarka dostaje wtedy podpisaną przepustkę (ciasteczko), z którą może wznowić przerwane
pobieranie. Dlatego po wyczerpaniu limitu albo po terminie plik czeka jeszcze `PASS_TTL` od ostatniego pobrania i dopiero znika.
"""

from __future__ import annotations

import hmac
import re
import secrets
import time
from typing import Any
from urllib.parse import quote, urlsplit

import httpx
from loguru import logger

from deployra_common.client import RemoteError
from deployra_common.schemas import ProxyLocation, Upstream, check_domain

from ..db import now
from ..i18n import t
from . import forward_auth

PREFIX = "/_dl/"
CHUNK = 8 * 1024 * 1024  # kawałek wysyłany z przeglądarki; mieści się w limitach bramki i Cloudflare
PASS_TTL = 3 * 3600
STALE_UPLOAD = 3600  # przerwane wysyłanie: tyle bez nowego kawałka i plik znika
MAX_DAYS = 3650
MIN_PASSWORD = 4
NODE_VERSION = "5.2.3"  # od tej wersji węzeł umie trzymać pliki


# --- domeny ----------------------------------------------------------------------------------------


def panel_upstream(panel: Any) -> Upstream | None:
    """Panel widziany z bramki: tak samo jak dla strony logowania na hostach aplikacji."""
    auth = forward_auth.panel_auth(panel)
    base = urlsplit(auth.base) if auth and auth.base else None
    return Upstream(scheme="http", host=base.hostname, port=base.port) if base and base.hostname and base.port else None


def only_files(site: dict[str, Any]) -> bool:
    """Host założony tylko na pliki."""
    target = site.get("target") or {}
    return target.get("type") == "address" and target.get("path") == PREFIX


def used_domains(panel: Any) -> set[str]:
    return {r["domain"] for r in panel.db.fetchall("SELECT DISTINCT domain FROM file_links WHERE domain IS NOT NULL AND ready = 1")}


def add_location(site: dict[str, Any], locations: list[ProxyLocation], domains: set[str], upstream: Upstream | None) -> None:
    """Dokłada `/_dl/` do hosta, na którego domenie jest jakiś link (składanie stanu bramki)."""
    if upstream and not only_files(site) and domains & set(site.get("domains") or []) and not any(loc.path == PREFIX for loc in locations):
        locations.append(ProxyLocation(path=PREFIX, upstream=upstream))


def _panel_domain(panel: Any) -> str:
    return str(panel.db.setting("panel_domain") or "").strip().lower()


def domains(panel: Any) -> list[str]:
    """Domeny do wyboru: włączone hosty administratora. Host z listą dostępu pytałby pobierającego o cudze logowanie, więc odpada."""
    from .own_domain import foreign_sites

    foreign, found = foreign_sites(panel), []
    for site in panel.db.fetchall("SELECT * FROM sites WHERE kind = 'proxy' AND enabled = 1 AND archived = 0 ORDER BY id"):
        if site.get("access_list_id") or site.get("maintenance") or site["id"] in foreign:
            continue
        found += [(not only_files(site), d) for d in site["domains"] if not d.startswith("*.") and d != _panel_domain(panel)]
    return [d for _, d in sorted(found)]


def _site(panel: Any, domain: str) -> dict[str, Any] | None:
    return next((s for s in panel.db.fetchall("SELECT * FROM sites WHERE kind = 'proxy'") if domain in (s.get("domains") or [])), None)


def pick_domain(panel: Any, choice: str, new: str) -> tuple[str | None, bool]:
    """(domena albo None dla adresu panelu, czy trzeba założyć dla niej host)."""
    if choice != "new":
        if choice and choice not in domains(panel):
            raise ValueError(t("share.err.domain", domain=choice))
        return choice or None, False
    domain = check_domain(re.sub(r"^[a-z]+://", "", new.strip().lower()).split("/")[0])
    if domain.startswith("*."):
        raise ValueError(t("share.err.wildcard"))
    if domain == _panel_domain(panel):
        return None, False
    if domain in domains(panel):
        return domain, False
    if taken := next((s for s in panel.db.all("sites") if domain in (s.get("domains") or [])), None):
        raise ValueError(t("msg.domain_taken", domain=domain, id=taken["id"]))
    if not panel.gateway_client() or not panel_upstream(panel):
        raise ValueError(t("share.err.no_gateway"))
    return domain, True


async def _create_site(panel: Any, domain: str) -> tuple[int, int | None]:
    """Host tylko na pliki. Zwraca (id hosta, id certyfikatu do wystawienia)."""
    from . import certs

    upstream = panel_upstream(panel)
    if not upstream:
        raise ValueError(t("share.err.no_gateway"))
    covering = certs.find_covering(panel, [domain])
    ready = covering and not covering.get("staging")
    cert_id = covering["id"] if ready else certs.create(panel, [domain])
    site_id = panel.db.insert(
        "sites", kind="proxy", domains=[domain], target={"type": "address", "scheme": "http", "host": upstream.host, "port": upstream.port, "path": PREFIX},
        locations=[], cert_id=cert_id, ssl_forced=1, http2=1, http3=0, hsts=0, hsts_subdomains=0, block_exploits=1, websockets=0, caching=0,
        trust_forwarded_proto=0, enabled=1, dns=int(bool(panel.db.setting("cloudflare_token"))), max_body_mb=1, advanced="", created_at=now(),
    )  # fmt: skip
    return site_id, None if ready else cert_id


# --- linki -----------------------------------------------------------------------------------------


def clean_name(name: str) -> str:
    """Sama nazwa pliku, bez ścieżki i znaków sterujących (trafia do nagłówka i na dysk pobierającego)."""
    name = re.sub(r"[\x00-\x1f\x7f\u200e\u200f\u202a-\u202e\u2066-\u2069]", "", str(name or "").replace("\\", "/").split("/")[-1]).strip(" .")
    return name[-180:] or "plik"


def parse(form: Any) -> dict[str, Any]:
    """Limit, termin i hasło z formularza."""
    limit, hours, password = (str(form.get(k) or "").strip() for k in ("max_downloads", "hours", "password"))
    if limit and not (limit.isdigit() and 1 <= int(limit) <= 1_000_000):
        raise ValueError(t("share.err.limit"))
    if hours and not (hours.isdigit() and 1 <= int(hours) <= MAX_DAYS * 24):
        raise ValueError(t("share.err.time"))
    if password and not MIN_PASSWORD <= len(password) <= 128:
        raise ValueError(t("share.err.password", min=MIN_PASSWORD))
    return {"max_downloads": int(limit) if limit else None, "hours": int(hours) if hours else None, "password": password or None}


def url(panel: Any, link: dict[str, Any], panel_url: str) -> str:
    """Adres dla pobierającego; `panel_url` to adres, pod którym administrator ma otwarty panel (gdy nie ma domeny panelu)."""
    domain = link.get("domain")
    site = _site(panel, domain) if domain else None
    if not site or not site["enabled"] or site.get("archived"):  # także gdy host zniknął albo jest wyłączony: pod adresem panelu działa każdy link
        domain = _panel_domain(panel)
        return f"https://{domain}{PREFIX}{link['token']}" if domain else f"{panel_url.rstrip('/')}{PREFIX}{link['token']}"
    secure = site.get("cert_id") or site.get("ingress") == "cloudflare"
    return f"{'https' if secure else 'http'}://{domain}{'/' if only_files(site) else PREFIX}{link['token']}"


def curl(address: str, password: bool) -> str:
    """Komenda do pobrania w terminalu. Zamiast hasła jest słowo do podmiany, bo hasło podaje się osobno."""
    secret = f'--data-urlencode "password={t("share.curl_secret")}" ' if password else ""
    return f'curl -fLOJ {secret}"{address}"'


def state(link: dict[str, Any]) -> str:
    if link.get("closed"):
        return "closed"
    if not link.get("ready"):
        return "uploading"
    if link.get("expires_at") and link["expires_at"] <= time.time():
        return "expired"
    if link.get("max_downloads") and link["downloads"] >= link["max_downloads"]:
        return "used"
    return "active"


def listing(panel: Any, panel_url: str) -> list[dict[str, Any]]:
    nodes = {n["id"]: n["name"] for n in panel.db.fetchall("SELECT id, name FROM nodes")}
    rows = panel.db.fetchall("SELECT * FROM file_links ORDER BY id DESC")
    return [{**r, "state": state(r), "node": nodes.get(r["node_id"], "?"), "url": (address := url(panel, r, panel_url)),
             "curl": curl(address, bool(r["password"])), "password": panel.sealer.unseal(r["password"]), "gone_at": gone_at(r)} for r in rows]  # fmt: skip


def gone_at(link: dict[str, Any]) -> float:
    """Kiedy wolno skasować plik, którego nie da się już pobrać: przerwane pobieranie może się jeszcze wznowić."""
    return float(link.get("last_at") or 0) + PASS_TTL if link.get("downloads") else 0.0


async def _node_call(panel: Any, node: dict[str, Any], method: str, path: str, **kwargs: Any) -> Any:
    try:
        return (await panel.node_client(node).request(method, path, **kwargs)).json()
    except RemoteError as exc:
        if exc.status == 404 and path == "/api/shares":  # starszy węzeł nie zna tej trasy
            raise ValueError(t("share.err.old_node", node=node["name"], version=NODE_VERSION)) from None
        raise ValueError(exc.detail) from None


async def start(panel: Any, user: dict[str, Any], form: Any) -> dict[str, Any]:
    """Sprawdza ustawienia i zakłada pusty plik na węźle; treść dochodzi przez `write`."""
    options = parse(form)
    size = str(form.get("size") or "")
    if not size.isdigit() or not int(size):
        raise ValueError(t("share.err.empty"))
    node = panel.node(int(form["node_id"])) if str(form.get("node_id") or "").isdigit() else None
    if not node or node["status"] != "paired":
        raise ValueError(t("msg.pick_node"))
    domain, fresh = pick_domain(panel, str(form.get("domain") or ""), str(form.get("new_domain") or ""))
    made = await _node_call(panel, node, "POST", "/api/shares", json={"size": int(size)})
    link_id = panel.db.insert(
        "file_links", token=secrets.token_urlsafe(16), name=clean_name(form.get("name")), size=float(size), node_id=node["id"], file_id=made["id"],
        domain=domain, new_domain=int(fresh), password=panel.sealer.seal(options["password"]), max_downloads=options["max_downloads"], downloads=0,
        hours=options["hours"], expires_at=None, last_at=time.time(), ready=0, closed=0, user_id=user["id"], created_at=now(),
    )  # fmt: skip
    return panel.db.get("file_links", link_id)


async def write(panel: Any, link: dict[str, Any], offset: int, data: bytes) -> int:
    if link["ready"] or link["closed"]:
        raise ValueError(t("share.err.finished"))
    if len(data) > CHUNK or offset + len(data) > link["size"]:
        raise ValueError(t("share.err.changed"))
    node = panel.node(link["node_id"])
    if not node:
        raise ValueError(t("msg.no_node"))
    done = await _node_call(panel, node, "POST", f"/api/shares/{link['file_id']}?offset={int(offset)}", content=data, timeout=120)
    panel.db.update("file_links", link["id"], last_at=time.time(), uploaded=float(done["size"]))
    return int(done["size"])


async def finish(panel: Any, link: dict[str, Any]) -> tuple[str, str]:
    """Cały plik jest na węźle: link zaczyna działać. Zwraca komunikat i jego poziom."""
    from . import certs, dns, proxy_state

    if link["ready"] or link["closed"]:
        raise ValueError(t("share.err.finished"))
    if link.get("uploaded") != link["size"]:
        raise ValueError(t("share.err.changed"))
    site_id = cert_id = None
    if link["new_domain"] and not _site(panel, link["domain"]):  # druga karta mogła już założyć ten sam host
        site_id, cert_id = await _create_site(panel, link["domain"])
    panel.db.update("file_links", link["id"], ready=1, last_at=time.time(), expires_at=time.time() + link["hours"] * 3600 if link["hours"] else None)
    message, level = t("share.created"), "ok"
    if link["domain"]:
        result = await proxy_state.push(panel)
        if result.get("status") == "rejected":  # nginx nie przyjął: wracamy do stanu sprzed linku
            panel.db.update("file_links", link["id"], ready=0)
            if site_id:
                panel.db.delete("sites", site_id)
            if cert_id:
                panel.db.delete("certificates", cert_id)
            await proxy_state.push(panel)
            await close(panel, link)
            raise ValueError(t("msg.nginx_rejected", error=result.get("message")))
        pushed = proxy_state.push_message(result)
        if pushed[1] != "ok":
            message, level = f"{message}\n{pushed[0]}", pushed[1]
    if site_id:
        try:
            await dns.ensure_records(panel, panel.db.get("sites", site_id))
        except (dns.DnsError, httpx.HTTPError) as exc:
            message, level = f"{message}\nDNS: {exc}", "warn"
    if cert_id:
        panel.jobs.start("cert", t("jobs.title_cert", name=link["domain"]), lambda job: certs.issue(panel, job, cert_id))
        message = f"{message} {t('share.cert_soon', domain=link['domain'])}"
    return message, level


async def close(panel: Any, link: dict[str, Any]) -> bool:
    """Wyłącza link i kasuje plik. Gdy węzeł milczy, wiersz zostaje, a kasowanie ponawia `tick`."""
    panel.db.update("file_links", link["id"], closed=1)
    node = panel.node(link["node_id"])
    if node and node["status"] == "paired":
        try:
            await panel.node_client(node).delete(f"/api/shares/{link['file_id']}", timeout=httpx.Timeout(20, connect=5))
        except (RemoteError, httpx.HTTPError) as exc:
            logger.info(f"plik linku #{link['id']} na {node['name']}: {type(exc).__name__}: {exc}")
            return False
    panel.db.delete("file_links", link["id"])
    return True


def _over(link: dict[str, Any]) -> bool:
    kind = state(link)
    if kind == "uploading":
        return float(link["last_at"] or 0) < time.time() - STALE_UPLOAD
    return kind == "closed" or (kind != "active" and gone_at(link) < time.time())


async def _close_all(panel: Any, links: list[dict[str, Any]]) -> None:
    silent: set[int] = set()  # węzeł, który nie odpowiedział, nie dostaje następnych próśb, żeby nie wstrzymać pętli
    for link in links:
        if link["node_id"] not in silent and not await close(panel, link):
            silent.add(link["node_id"])


async def tick(panel: Any) -> None:
    """Co minutę (watch.tick): kasuje pliki linków, które się skończyły, porzucone wysyłania i linki usuniętych węzłów."""
    nodes = {n["id"] for n in panel.db.fetchall("SELECT id FROM nodes")}
    await _close_all(panel, [link for link in panel.db.all("file_links") if _over(link) or link["node_id"] not in nodes])


async def leave_node(panel: Any, node: dict[str, Any]) -> None:
    """Węzeł jest usuwany z panelu: udostępnione pliki znikają z niego, póki jeszcze odpowiada."""
    await _close_all(panel, panel.db.fetchall("SELECT * FROM file_links WHERE node_id = ?", [node["id"]]))


# --- pobieranie (bez logowania) ----------------------------------------------------------------------


def by_token(panel: Any, token: str) -> dict[str, Any] | None:
    link = panel.db.get("file_links", token, key="token") if 0 < len(token) <= 64 else None
    return link if link and link["ready"] and not link["closed"] else None


def check_password(panel: Any, link: dict[str, Any], typed: str) -> bool:
    secret = panel.sealer.unseal(link["password"])
    return secret is None or hmac.compare_digest(secret.encode(), typed.strip().encode())


def take(panel: Any, link: dict[str, Any]) -> bool:
    """Zużywa jedno pobranie. Warunek jest w samym zapytaniu, więc dwie osoby naraz nie wezmą ostatniego."""
    at = time.time()
    return bool(panel.db.execute(
        "UPDATE file_links SET downloads = downloads + 1, last_at = ? WHERE id = ? AND closed = 0 AND ready = 1"
        " AND (max_downloads IS NULL OR downloads < max_downloads) AND (expires_at IS NULL OR expires_at > ?)", [at, link["id"], at]))  # fmt: skip


def cookie_name(link: dict[str, Any]) -> str:
    return f"dpl_dl_{link['id']}"


def make_pass(panel: Any, link: dict[str, Any]) -> str:
    return forward_auth._pack(panel, "file", {"l": link["token"], "e": time.time() + PASS_TTL})


def has_pass(panel: Any, link: dict[str, Any], value: str | None) -> bool:
    data = forward_auth._unpack(panel, "file", value)
    return bool(data and data.get("l") == link["token"])


def disposition(name: str) -> str:
    plain = re.sub(r'[^A-Za-z0-9._ ()-]', "_", name)
    return f"attachment; filename=\"{plain}\"; filename*=UTF-8''{quote(name, safe='')}"
