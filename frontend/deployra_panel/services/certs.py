"""Certyfikaty: rekord w panelu, wystawienie na bramce (lego), synchronizacja dat ważności."""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any

from deployra_common.jobs import Job, JobFailed
from deployra_common.schemas import CertRequest

from ..db import now
from . import relay
from ..i18n import t


def create(panel: Any, domains: list[str], challenge: str | None = None, name: str | None = None) -> int:
    if challenge is None:
        challenge = "dns-cloudflare" if any(d.startswith("*.") for d in domains) else "http"
    return panel.db.insert(
        "certificates", name=name or domains[0], domains=domains, challenge=challenge, status="new", created_at=now()
    )


def covers(cert_domains: list[str], domain: str) -> bool:
    """Czy lista domen certyfikatu obejmuje podaną domenę (dokładnie lub przez pojedynczy wildcard)."""
    domain = domain.strip().lower()
    for name in cert_domains or []:
        name = name.strip().lower()
        if name == domain:
            return True
        if name.startswith("*.") and domain.endswith(name[1:]) and domain.count(".") == name.count("."):
            return True
    return False


def covers_all(cert_domains: list[str], domains: list[str]) -> bool:
    return bool(domains) and all(covers(cert_domains, d) for d in domains)


def is_staging_info(info: dict[str, Any] | None) -> bool:
    if not info:
        return False
    return bool(info.get("staging")) or "(STAGING)" in str(info.get("issuer") or "").upper()


def find_covering(panel: Any, domains: list[str]) -> dict | None:
    """Istniejący zaufany certyfikat obejmujący wszystkie domeny (także przez wildcard)."""
    staging_mode = bool(panel.db.setting("acme_staging", False))
    for cert in panel.db.fetchall("SELECT * FROM certificates WHERE status IN ('valid', 'expiring') ORDER BY id"):
        if cert.get("self_signed"):
            continue
        if cert.get("staging") and not staging_mode:
            continue
        if covers_all(cert["domains"], domains):
            return cert
    return None


def attach_matching_sites(panel: Any, cert_id: int, cert_domains: list[str], *, include_unlinked: bool = True) -> list[int]:
    """Podpina ważny certyfikat do hostów proxy tej domeny z niedziałającym (lub opcjonalnie pustym) certyfikatem."""
    certs_by_id = {c["id"]: c for c in panel.db.all("certificates")}
    linked: list[int] = []
    for site in panel.db.all("sites"):
        if site.get("ingress") == "cloudflare":
            continue
        site_domains = site.get("domains") or []
        if not covers_all(cert_domains, site_domains):
            continue
        cur_id = site.get("cert_id")
        cur_cert = certs_by_id.get(cur_id) if cur_id else None
        broken_cert = cur_id is not None and (cur_cert is None or cur_cert.get("status") in ("error", "missing", "new"))
        needs_cert = broken_cert or (include_unlinked and cur_id is None)
        if not needs_cert:
            continue
        panel.db.update("sites", site["id"], cert_id=cert_id)
        if site.get("app_id"):
            app = panel.db.get("apps", site["app_id"])
            if app and (not app.get("cert_id") or app.get("cert_id") == cur_id):
                panel.db.update("apps", app["id"], cert_id=cert_id)
        linked.append(site["id"])
    return linked


def request_for(panel: Any, cert: dict) -> CertRequest:
    email = (panel.db.setting("acme_email") or "").strip()
    if not email or len(email) < 3 or "@" not in email:
        raise ValueError(t("certs.no_email"))
    token = None
    if cert["challenge"] == "dns-cloudflare":
        raw = panel.db.setting("cloudflare_token")
        token = panel.sealer.unseal(raw) if raw else None
        if not token:
            raise ValueError(t("msg.no_cf_token"))
    return CertRequest(
        id=cert["id"], domains=cert["domains"], challenge=cert["challenge"], email=email, cloudflare_token=token,
        staging=bool(panel.db.setting("acme_staging", False)),
    )  # fmt: skip


async def issue(panel: Any, job: Job, cert_id: int) -> dict:
    cert = panel.db.get("certificates", cert_id)
    if not cert:
        raise JobFailed(t("msg.no_cert"))
    if cert["challenge"] == "custom":
        raise JobFailed(t("certs.msg.custom_no_reissue"))
    client = panel.gateway_client()
    if not client:
        raise JobFailed(t("msg.no_gateway_certs"))
    try:
        request = request_for(panel, cert)
    except ValueError as exc:
        raise JobFailed(t("certs.msg.issue_failed", error=exc)) from exc
    panel.db.update("certificates", cert_id, status="issuing", error=None, last_job=job.id)
    job.log(t("certs.msg.issuing", domains=", ".join(cert["domains"]), challenge=cert["challenge"]))
    try:
        snapshot = await relay.start_and_follow(client, "/api/certs/issue", request.model_dump(mode="json"), job, "  ")
    except JobFailed as exc:
        panel.db.update("certificates", cert_id, status="error", error=str(exc))
        from . import watch

        await watch.cert_failed(panel, cert, str(exc))
        raise
    info = snapshot.get("result") or {}
    staging = is_staging_info(info) or request.staging
    panel.db.update(
        "certificates",
        cert_id,
        status="valid",
        expires_at=info.get("not_after"),
        issuer=info.get("issuer"),
        staging=int(bool(staging)),
        self_signed=int(bool(info.get("self_signed"))),
        error=None,
    )
    if not staging and not info.get("self_signed"):
        attach_matching_sites(panel, cert_id, info.get("domains") or cert["domains"])
    from . import proxy_state

    await proxy_state.push(panel)
    return info


async def sync_from_gateway(panel: Any) -> None:
    """Aktualizuje daty ważności i wystawcę na podstawie plików na bramce; automatycznie naprawia i podpina osierocone certyfikaty."""
    client = panel.gateway_client()
    if not client:
        return
    live = {c["id"]: c for c in await client.get("/api/certs")}
    initial_autolink = not panel.db.setting("certs_autolink_v1", False)
    linked_any = False
    for cert in panel.db.all("certificates"):
        info = live.get(cert["id"])
        if not info:
            if cert["status"] in ("valid", "expiring"):
                panel.db.update("certificates", cert["id"], status="missing")
            continue
        status = "expired" if info["days_left"] < 0 else ("expiring" if info["days_left"] < 14 else "valid")
        staging = is_staging_info(info)
        self_signed = bool(info.get("self_signed"))
        prev_status = cert.get("status")
        panel.db.update(
            "certificates",
            cert["id"],
            status=status,
            expires_at=info["not_after"],
            issuer=info.get("issuer"),
            staging=int(staging),
            self_signed=int(self_signed),
            error=None if status == "valid" else cert.get("error"),
        )
        if status in ("valid", "expiring") and not staging and not self_signed:
            became_valid = prev_status not in ("valid", "expiring")
            if attach_matching_sites(panel, cert["id"], info.get("domains") or cert["domains"], include_unlinked=initial_autolink or became_valid):
                linked_any = True
    if initial_autolink:
        panel.db.set_setting("certs_autolink_v1", True)
    if linked_any:
        from . import proxy_state

        await proxy_state.push(panel)


AUTO_LIMIT = 5  # tyle nieudanych prób z rzędu (ok. 8 dni) i dajemy spokój — ręczne „Wystaw” działa zawsze
AUTO_RETRY = 6 * 3600  # s między próbami dla tej samej domeny (limity Let's Encrypt: 5 nieudanych na godzinę)
_LOCAL = re.compile(r"(^|\.)(local|lan|home|internal|localhost|test)$|^[0-9.]+$|^\[?[0-9a-f:]+\]?$")


def _public(domains: list[str]) -> bool:
    return bool(domains) and all("." in d and not d.startswith("*") and not _LOCAL.search(d.lower()) for d in domains)


async def _resolves(domain: str) -> bool:
    try:
        return bool(await asyncio.get_running_loop().getaddrinfo(domain, 80))
    except OSError:
        return False


async def points_here(panel: Any, domain: str, expected: set[str]) -> bool:
    """Czy Let's Encrypt, pytając o tę domenę, trafi do naszej bramki: DNS wskazuje jej adres (albo Cloudflare, które
    przekazuje ruch dalej). Nie znamy własnego adresu — wystarczy, że domena istnieje."""
    from .site_doctor import is_cloudflare, resolve

    if not expected:
        return await _resolves(domain)
    ips = await resolve(domain)
    return bool(ips) and (bool(ips & expected) or all(is_cloudflare(ip) for ip in ips))


def _in_use(panel: Any, cert: dict) -> bool:
    """Certyfikat, którego nie używa żaden włączony host, nie jest wart ponawiania."""
    return any(s.get("cert_id") == cert["id"] and s.get("enabled") and not s.get("archived") for s in panel.db.all("sites"))


async def auto_issue(panel: Any) -> list[str]:
    """Samonaprawa HTTPS: domena bez certyfikatu dostaje pasujący istniejący albo nowy z Let's Encrypt, a certyfikat,
    którego wydanie padło, jest ponawiany. Tylko domeny, które wskazują na naszą bramkę; po każdej nieudanej próbie
    odstęp rośnie dwukrotnie (6 h, 12 h, 24 h…), a po AUTO_LIMIT Deployra czeka na ręczne „Wystaw”. Zwraca opisy zmian."""
    if not panel.gateway_client():
        return []
    from .site_doctor import gateway_ips

    tried = dict(panel.db.setting("cert_auto_tried") or {})
    fails = {k: int(v) for k, v in (panel.db.setting("cert_auto_fails") or {}).items()}
    expected = await gateway_ips(panel)
    now_ts, done, todo = time.time(), [], []
    attached = False
    for site in panel.db.all("sites"):
        domains = [str(d).strip().lower() for d in site.get("domains") or []]
        if site.get("cert_id") or not site.get("enabled") or site.get("archived") or not _public(domains):
            continue
        if (site.get("ingress") or "public") != "public":
            continue
        covering = find_covering(panel, domains)
        if covering and covering.get("status") in ("valid", "expiring"):
            panel.db.update("sites", site["id"], cert_id=covering["id"])
            attached = True
            done.append(t("certs.auto_attached", domains=", ".join(domains), cert=covering["id"]))
            continue
        key = f"site-{site['id']}"
        if now_ts - float(tried.get(key) or 0) < AUTO_RETRY:
            continue
        tried[key] = now_ts
        if not all([await points_here(panel, d, expected) for d in domains]):
            continue  # domena nie istnieje albo prowadzi gdzie indziej — Let's Encrypt i tak by odmówił
        cert_id = covering["id"] if covering else create(panel, domains)
        panel.db.update("sites", site["id"], cert_id=cert_id)
        todo.append((cert_id, ", ".join(domains)))
    for cert in panel.db.all("certificates"):
        key = f"cert-{cert['id']}"
        if cert.get("status") != "error":
            fails.pop(key, None)
            continue
        failed = fails.get(key, 0)
        if cert.get("challenge") == "custom" or failed >= AUTO_LIMIT or now_ts - float(tried.get(key) or 0) < AUTO_RETRY * 2**failed:
            continue
        if any(cert["id"] == c for c, _ in todo) or not _in_use(panel, cert):
            continue
        tried[key] = now_ts
        if cert.get("challenge") == "http" and not all([await points_here(panel, d, expected) for d in cert.get("domains") or []]):
            continue
        todo.append((cert["id"], ", ".join(cert.get("domains") or [])))
    for cert_id, _ in todo:
        tried[f"cert-{cert_id}"] = now_ts  # świeżo utworzony certyfikat hosta nie jest próbowany drugi raz w następnej godzinie
    alive = {f"cert-{c['id']}" for c in panel.db.all("certificates")} | {f"site-{s['id']}" for s in panel.db.all("sites")}
    panel.db.set_setting("cert_auto_tried", {k: v for k, v in tried.items() if k in alive})
    if attached:
        from . import proxy_state

        await proxy_state.push(panel)
    for cert_id, name in todo:
        job = panel.jobs.start("cert", t("jobs.title_cert", name=name), lambda j, cid=cert_id: issue(panel, j, cid))
        async for _ in job.follow():
            pass
        if job.status == "ok":
            fails.pop(f"cert-{cert_id}", None)
        else:
            fails[f"cert-{cert_id}"] = fails.get(f"cert-{cert_id}", 0) + 1
        done.append(t("certs.auto_issued" if job.status == "ok" else "certs.auto_failed", domains=name))
    panel.db.set_setting("cert_auto_fails", {k: v for k, v in fails.items() if k in alive})
    return done
