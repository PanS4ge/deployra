"""Własna domena konta na węzeł: właściciel ustawia DNS u swojego dostawcy, a panel mówi mu, co wpisać, i pilnuje, czy już działa.

Strona idzie przez bramkę (reverse proxy), więc rekord A wskazuje bramkę, a nie węzeł, i nie zużywa portu. Gra łączy się
prosto z węzłem, więc jej rekord wskazuje węzeł. Gdy DNS zacznie prowadzić tam, gdzie trzeba, strona sama dostaje HTTPS.

Stan w `apps.dns_check`: {ok, ips, extra, cf, at, misses}; `apps.own_domain` — śledzona domena.
"""

from __future__ import annotations

import re
import time
from typing import Any

from loguru import logger

from ..i18n import t
from . import certs, dns, guest
from .site_doctor import gateway_ips, is_cloudflare, resolve

# końcówki, pod którymi każdy może mieć własną domenę — „firma.com.pl” to cała domena, a nie subdomena „com.pl”
_SECOND_LEVEL = {"com", "net", "org", "edu", "gov", "co", "info", "biz", "waw", "ac", "art", "shop"}
_SHARED = {"duckdns.org", "ddns.net", "no-ip.org", "eu.org", "mikr.us"}
_LOCAL = re.compile(r"(^|\.)(local|lan|home|internal|localhost|test|arpa)$")
FRESH = 12  # s — tyle czasu ostatni wynik wystarcza stronie, która odświeża się sama
WAITING, WORKING = 120, 3600  # s między sprawdzeniami: zanim domena ruszy i gdy już działa
MISSES = 3


def zone(domain: str) -> str:
    """Część, którą się kupuje: sklep.firma.com.pl → firma.com.pl."""
    parts = domain.split(".")
    for size in (2, 1):
        suffix = ".".join(parts[-size:])
        shared = suffix in _SHARED or (size == 2 and parts[-2] in _SECOND_LEVEL and len(parts[-1]) == 2)
        if len(parts) > size and (shared or size == 1):
            return ".".join(parts[-size - 1:])
    return domain


def _taken(panel: Any, app_id: int | None) -> set[str]:
    used = {str(panel.db.setting("panel_domain") or "").lower()}
    own_site = (panel.db.get("apps", app_id) or {}).get("site_id") if app_id else None
    for site in panel.db.fetchall("SELECT id, domains FROM sites"):
        if site["id"] != own_site:
            used |= {str(d).lower() for d in site["domains"] or []}
    for app in panel.db.fetchall("SELECT id, domains, own_domain, play_address FROM apps"):
        if app["id"] != app_id:
            used |= {str(d).lower() for d in app["domains"] or []} | {app["own_domain"], str(app["play_address"] or "").split(":")[0]}
    return {d for d in used | {r["domain"] for r in panel.db.fetchall("SELECT domain, site_id FROM dns_records") if r["site_id"] != -(app_id or 0) and r["site_id"] != own_site} if d}


def _admin_zones(panel: Any) -> set[str]:
    """Strefy administratora: cudze konto nie weźmie w nich nazwy sposobem „mam własną domenę” (zwłaszcza przy DNS-ie z gwiazdką)."""
    foreign = {a["site_id"] for a in panel.db.fetchall("SELECT site_id FROM apps WHERE own_domain IS NOT NULL") if a["site_id"]}
    names = {str(panel.db.setting(k) or "").lower() for k in ("base_domain", "panel_domain")}
    for site in panel.db.fetchall("SELECT id, domains FROM sites"):
        if site["id"] not in foreign:
            names |= {str(d).lower().removeprefix("*.") for d in site["domains"] or []}
    for cert in panel.db.fetchall("SELECT domains FROM certificates"):
        names |= {d[2:] for d in cert["domains"] or [] if d.startswith("*.")}
    return {zone(d) for d in names if "." in d}


def check_name(panel: Any, text: str, app_id: int | None = None) -> str:
    """Domena wpisana przez użytkownika (może wkleić cały adres strony) → sama nazwa albo ValueError z powodem."""
    domain = re.sub(r"^[a-z]+://", "", text.strip().lower()).split("/")[0].split(":")[0].rstrip(".")
    try:
        domain = domain.encode("idna").decode()
    except UnicodeError:
        pass
    if not guest.DOMAIN.match(domain) or _LOCAL.search(domain) or domain.rsplit(".", 1)[-1].isdigit():
        raise ValueError(t("own.bad", domain=domain or "—"))
    if zone(domain) in _admin_zones(panel):
        raise ValueError(t("own.admin_zone", zone=zone(domain)))
    if domain in _taken(panel, app_id):
        raise ValueError(t("guest.domain_taken", domain=domain))
    return domain


def is_game(app: dict[str, Any]) -> bool:
    return bool(app.get("play_address"))


async def target(panel: Any, app: dict[str, Any]) -> tuple[str | None, set[str]]:
    """(adres do wpisania w DNS, wszystkie adresy, które uznajemy za dobre)."""
    if is_game(app):
        ips = await resolve(guest.public_host(panel.node(app["node_id"]) or {}))
        return next(iter(sorted(ips, key=lambda ip: (":" in ip, ip))), None), ips
    expected = await gateway_ips(panel)
    try:
        return await dns.public_ip(panel), expected
    except (dns.DnsError, OSError, ValueError):
        return None, expected


def record(domain: str, ip: str | None) -> dict[str, str]:
    """Wiersz do panelu DNS: nazwa tak, jak ją wpisuje się u dostawcy (samo „sklep” albo „@”)."""
    name = domain.removesuffix(zone(domain)).rstrip(".") or "@"
    return {"type": "AAAA" if ip and ":" in ip else "A", "name": name, "full": domain, "value": ip or "?"}


async def view(panel: Any, app: dict[str, Any]) -> dict[str, Any]:
    ip, _ = await target(panel, app)
    domain, rows = app["own_domain"], []
    rows.append(record(domain, ip))
    port = str(app.get("play_address") or "").rpartition(":")[2]
    if is_game(app) and _minecraft(panel, app) and port not in ("", "25565"):  # bez SRV gracz musi dopisać port do adresu
        prefix = "" if rows[0]["name"] == "@" else f".{rows[0]['name']}"
        rows.append({"type": "SRV", "name": f"_minecraft._tcp{prefix}", "full": f"_minecraft._tcp.{domain}", "value": f"0 5 {port} {domain}", "optional": True})
    site = panel.db.get("sites", app["site_id"]) if app.get("site_id") else None
    cert = panel.db.get("certificates", site["cert_id"]) if site and site.get("cert_id") else None
    return {"domain": domain, "zone": zone(domain), "rows": rows, "ip": ip, "state": app.get("dns_check") or {}, "game": is_game(app),
            "https": bool(cert and cert["status"] in ("valid", "expiring")), "cert": cert,
            "direct": f"{ip}:{port}" if is_game(app) and ip and port else None}  # fmt: skip


def _minecraft(panel: Any, app: dict[str, Any]) -> bool:
    from . import deploy

    return deploy.load(panel, app)[0].container_port == 25565


async def check(panel: Any, app: dict[str, Any], fresh: float = 0) -> dict[str, Any]:
    """Dokąd prowadzi domena. Gdy zaczyna prowadzić do nas, strona od razu dostaje certyfikat."""
    before = app.get("dns_check") or {}
    if before and time.time() - float(before.get("at") or 0) < fresh:
        return before
    _, expected = await target(panel, app)
    ips = await resolve(app["own_domain"])
    cf = bool(ips) and all(is_cloudflare(ip) for ip in ips)
    ok = bool(ips) and (bool(ips & expected) or (not is_game(app) and (cf or not expected)))
    misses = 0 if ok else int(before.get("misses") or 0) + 1
    state = {"ok": ok, "ips": sorted(ips)[:6], "extra": sorted(ips - expected)[:4] if ok and expected and not cf else [], "cf": cf,
             "at": time.time(), "misses": misses, "was": bool(ok or (before.get("was") and misses < MISSES))}  # fmt: skip
    panel.db.update("apps", app["id"], dns_check=state)
    if ok and not before.get("was"):
        panel.notify(t("own.notify_ok", domain=app["own_domain"], name=app["name"]), "ok")
    elif before.get("was") and not state["was"]:
        panel.notify(t("own.notify_lost", domain=app["own_domain"], name=app["name"]), "warn")
    if ok:
        _secure(panel, panel.db.get("apps", app["id"]))
    return state


def _secure(panel: Any, app: dict[str, Any]) -> None:
    """HTTPS dla strony, która czekała na DNS. Nieudane wydanie ponawia już certs.auto_issue (z rosnącą przerwą)."""
    from . import deploy

    site = panel.db.get("sites", app["site_id"]) if app.get("site_id") else None
    cert = panel.db.get("certificates", site["cert_id"]) if site and site.get("cert_id") else None
    if cert and (site.get("ssl_forced") or cert["status"] != "valid"):  # gotowe albo ponawia to certs.auto_issue
        return
    if not site or is_game(app) or app["status"] == "deploying" or not panel.gateway_client():
        return
    running = panel.jobs.get(app.get("last_job") or "")
    if running and not running.done:
        return
    options = deploy.load(panel, app)[1]
    if not options.get("https") or (cert and not options.get("force_ssl", True)):  # administrator wyłączył HTTPS albo przekierowanie
        return
    job = panel.jobs.start("cert", t("jobs.title_cert", name=app["own_domain"]), lambda job: deploy.secure(panel, job, app["id"]))
    panel.db.update("apps", app["id"], last_job=job.id)


async def tick(panel: Any) -> None:
    """Co minutę (watch.tick): czekające domeny co 2 minuty, działające co godzinę."""
    for app in panel.db.fetchall("SELECT * FROM apps WHERE own_domain IS NOT NULL"):
        state = app.get("dns_check") or {}
        age = time.time() - float(state.get("at") or 0)
        if age < (WORKING if state.get("ok") else WAITING if int(state.get("misses") or 0) < 720 else WORKING):
            continue
        try:
            await check(panel, app)
        except Exception as exc:  # noqa: BLE001 — jedna domena nie zatrzymuje pozostałych
            logger.warning(f"własna domena {app['own_domain']}: {exc}")


async def change(panel: Any, app: dict[str, Any], quota: dict[str, Any], form: Any) -> Any:
    """Nowy adres działającej aplikacji: subdomena albo własna domena. Zwraca zadanie."""
    from . import deploy

    domain, own = guest.pick_address(panel, quota, form, app["id"])
    if not domain:
        raise ValueError(t("guest.needs_domain"))
    spec, options = deploy.load(panel, app)
    values: dict[str, Any] = {"own_domain": domain if own else None, "dns_check": None}
    if is_game(app):
        port = int(app["play_address"].rpartition(":")[2]) if app["play_address"].rpartition(":")[2].isdigit() else app["host_port"]
        if own and not guest.public_host(panel.node(app["node_id"]) or {}):
            raise ValueError(t("own.game_no_ip"))

        async def work(job: Any) -> None:
            await dns.remove_records(panel, -app["id"])
            panel.db.update("apps", app["id"], **values)
            await guest.set_play_address(panel, job, app["id"], port, domain, spec.container_port == 25565)
            await _first_check(panel, app["id"])

        job = panel.jobs.start("deploy", t("deploy.domains_job", slug=app["slug"]), work)
    else:
        if spec.internal or not spec.container_port and not deploy.static_kind(spec):
            raise ValueError(t("own.no_site"))
        spec.domains = [domain]
        options = {**options, "https": True, "force_ssl": True, "dns": bool(panel.db.setting("cloudflare_token")) and not own}
        panel.db.update("apps", app["id"], spec=deploy.store(panel, spec, options), domains=spec.domains, **values)
        only = None if deploy.static_kind(spec) or not app.get("host_port") else deploy.expose_only

        async def expose(job: Any) -> Any:
            return await (only or deploy.run)(panel, job, app["id"])

        job = panel.jobs.start("deploy", t("deploy.domains_job", slug=app["slug"]), expose)
    panel.db.update("apps", app["id"], last_job=job.id)
    return job


async def _first_check(panel: Any, app_id: int) -> None:
    app = panel.db.get("apps", app_id)
    if app and app.get("own_domain"):
        await check(panel, app)


async def ready(panel: Any, app: dict[str, Any]) -> bool:
    """Czy przy wdrożeniu prosić o certyfikat: Let's Encrypt i tak odmówi, dopóki DNS nie prowadzi do bramki."""
    return await certs.points_here(panel, app["own_domain"], await gateway_ips(panel))
