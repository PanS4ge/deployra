"""Kontrole w tle, których brakowało alertom: certyfikaty, bramki i tunel, automatyczna kopia stanu panelu.

Wywoływane z pętli zasobów (co kilka minut / co godzinę); każda kontrola sama łapie błędy i nie zatrzymuje pętli.
Stan alertu (aktywny / rozwiązany) trzyma tabela `alerts`, więc ten sam problem nie przychodzi co kilka minut.
"""

from __future__ import annotations

import asyncio
import time
import zlib
from datetime import datetime, timezone
from typing import Any

from loguru import logger

from ..i18n import t
from . import alerts

GATEWAY_GRACE = 180  # s bez odpowiedzi API bramki, zanim alert
HANDSHAKE_STALE = 300  # s bez handshake'u WireGuard peera bramki brzegowej


def _active(panel: Any, rule: str, kind: str, target_id: int) -> dict | None:
    return alerts._active(panel).get((rule, kind, target_id))


async def _set(panel: Any, rule: str, kind: str, target_id: int, name: str, bad: bool, text: str, ok_text: str, value: float | None = None) -> None:
    config = alerts.settings(panel).get(rule) or {}
    active = _active(panel, rule, kind, target_id)
    if bad and not active and config.get("enabled", True):
        await alerts.fire(panel, rule, kind, target_id, name, value, text)
    elif active and (not bad or not config.get("enabled", True)):
        await alerts.resolve(panel, active, ok_text)


# --- certyfikaty -----------------------------------------------------------------------------------


def _days_left(expires_at: Any) -> float | None:
    if not expires_at:
        return None
    try:
        when = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00"))
    except ValueError:
        try:
            return (float(expires_at) - time.time()) / 86400
        except ValueError:
            return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return (when - datetime.now(timezone.utc)).total_seconds() / 86400


async def certificates(panel: Any) -> None:
    """Certyfikat wygasa za mniej niż próg (domyślnie 14 dni) — próbuje odnowić i alertuje, gdy nie działa."""
    from deployra_common.jobs import Job
    from . import certs

    try:
        await certs.sync_from_gateway(panel)
    except Exception as exc:  # noqa: BLE001 — bez bramki porównujemy z tym, co w bazie
        logger.debug(f"certyfikaty: {exc}")
    threshold = float(alerts.settings(panel).get("cert_expiring", {}).get("threshold") or 14)
    staging_mode = bool(panel.db.setting("acme_staging", False))
    for cert in panel.db.all("certificates"):
        days = _days_left(cert.get("expires_at"))
        name = ", ".join((cert.get("domains") or [])[:2]) or f"#{cert['id']}"
        stale_staging = bool(cert.get("staging")) and not staging_mode and cert.get("status") in ("valid", "expiring")

        if (
            panel.gateway_client()
            and cert.get("challenge") != "custom"
            and cert.get("status") != "issuing"
            and ((days is not None and days <= 30) or cert.get("status") in ("expiring", "expired", "missing") or stale_staging)
        ):
            cid = cert["id"]

            async def _run_issue(j: Job, cid: int = cid) -> dict:
                return await certs.issue(panel, j, cid)

            try:
                job = panel.jobs.start("cert", t("jobs.title_cert", name=name), _run_issue)
                async for _ in job.follow():
                    pass
                if job.status == "ok":
                    cert = panel.db.get("certificates", cert["id"]) or cert
                    days = _days_left(cert.get("expires_at"))
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"auto-odnowienie certyfikatu #{cert['id']} ({name}): {exc}")

        if days is None or (cert.get("challenge") == "custom" and days > threshold):
            continue
        await _set(
            panel,
            "cert_expiring",
            "cert",
            cert["id"],
            name,
            days < threshold,
            t("alerts.text.cert_expiring", days=max(0, int(days)), threshold=int(threshold)),
            t("alerts.ok.cert_expiring"),
            round(days, 1),
        )


async def cert_failed(panel: Any, cert: dict, error: str) -> None:
    from .notify import Message
    from .site_doctor import cert_hint

    name = ", ".join((cert.get("domains") or [])[:2]) or f"#{cert['id']}"
    body = cert_hint(error) + "\n\n" + error[:1400]  # najpierw co zrobić, potem surowy błąd lego
    await alerts.event(panel, "cert_renew_failed", Message(t("alerts.title.cert_renew_failed", name=name), body, "err"))


# --- bramki i tunel ----------------------------------------------------------------------------------

_DOWN_SINCE: dict[int, float] = {}


async def gateways(panel: Any) -> None:
    """API bramki nie odpowiada dłużej niż chwilę (gateway_offline); peer bramki brzegowej bez handshake'u (tunnel_peer_offline)."""
    for gw in panel.gateways():
        client = panel.client_for_gateway(gw)
        if not client:
            continue
        name = gw.get("name") or gw.get("public_host") or f"#{gw['id']}"
        try:
            status = await asyncio.wait_for(client.get("/api/status"), 15)
            _DOWN_SINCE.pop(gw["id"], None)
            down = False
        except Exception:  # noqa: BLE001
            status = None
            since = _DOWN_SINCE.setdefault(gw["id"], time.time())
            down = time.time() - since >= GATEWAY_GRACE
        if status is not None or down:
            await _set(panel, "gateway_offline", "gateway", gw["id"], name, down, t("alerts.text.gateway_offline", minutes=GATEWAY_GRACE // 60),
                       t("alerts.ok.gateway_offline"))  # fmt: skip
        if gw.get("role") == "hub" and status:
            await _edge_peer(panel, status)


async def _edge_peer(panel: Any, status: dict) -> None:
    edge = panel.edge_row()
    if not edge or not edge.get("secret"):
        return
    for peer in status.get("peers") or []:
        if peer.get("kind") != "edge":
            continue
        shake = float(peer.get("latest_handshake") or 0)
        stale = not shake or time.time() - shake > HANDSHAKE_STALE
        await _set(panel, "tunnel_peer_offline", "peer", int(edge["id"]), edge.get("name") or "edge", stale,
                   t("alerts.text.tunnel_peer_offline", minutes=HANDSHAKE_STALE // 60), t("alerts.ok.tunnel_peer_offline"))  # fmt: skip


# --- automatyczna kopia stanu panelu --------------------------------------------------------------------


async def panel_backup(panel: Any) -> None:
    """Kopia stanu panelu co `auto_hours` godzin (0 = tylko ręcznie). Błąd = alert panel_backup_failed."""
    from . import backup_storage

    conf = panel.db.setting("backup_config") or {}
    hours = int(conf.get("auto_hours") or 0)
    if hours <= 0:
        return
    last = conf.get("last_auto_at") or 0
    if time.time() - float(last) < hours * 3600:
        return
    conf = {**conf, "last_auto_at": time.time()}
    panel.db.set_setting("backup_config", conf)
    result = await asyncio.to_thread(backup_storage.run_backup, panel)
    if not result.get("ok"):
        await backup_failed(panel, result.get("error") or "?")


async def backup_failed(panel: Any, error: str) -> None:
    from .notify import Message

    await alerts.event(panel, "panel_backup_failed", Message(t("alerts.title.panel_backup_failed", name="Deployra"), error[:1500], "err"))


async def task_failed(panel: Any, task: dict, status: str, output: str) -> None:
    from .notify import Message

    app = panel.db.get("apps", task.get("app_id") or 0) or {}
    name = f"{app.get('name') or '?'} · {task.get('name') or task.get('command') or task['id']}"
    await alerts.event(panel, "task_failed", Message(t("alerts.title.task_failed", name=name), t("alerts.text.task_failed", status=status,
                       output=(output or "")[-800:]), "err"))  # fmt: skip


# --- ochrona przed pętlą awarii (CrashLoop) --------------------------------------------------------


async def crash_loops(panel: Any) -> None:
    """Wykrywa kontenery w pętli awarii (stan 'restarting' lub pętla crash-loop) na węzłach."""
    config = alerts.settings(panel).get("container_crash_loop") or {}
    if not config.get("enabled", True):
        return

    nodes = panel.db.fetchall("SELECT * FROM nodes WHERE status = 'paired'")
    for node in nodes:
        client = panel.node_client(node)
        if not client:
            continue
        try:
            containers = await asyncio.wait_for(client.get("/api/containers"), 10)
        except Exception:  # noqa: BLE001
            continue

        for c in containers or []:
            cid = str(c.get("id") or c.get("Id") or "")[:12]
            if not cid:
                continue
            name = c.get("name") or (c.get("Names") or [""])[0].lstrip("/") or cid
            target_id = zlib.crc32(f"{node['id']}:{name}".encode()) & 0x7FFFFFFF  # stałe między restartami panelu, inaczej niż hash()
            full_name = f"{node['name']} · {name}"
            state = c.get("state") or c.get("State") or ""
            is_restarting = False
            if isinstance(state, str):
                is_restarting = state.lower() == "restarting"
            elif isinstance(state, dict):
                is_restarting = bool(state.get("Restarting")) or str(state.get("Status", "")).lower() == "restarting"

            bad = is_restarting
            await _set(
                panel,
                "container_crash_loop",
                "container",
                target_id,
                full_name,
                bad,
                t("alerts.text.container_crash_loop", name=full_name),
                t("alerts.ok.container_crash_loop", name=full_name),
            )


async def auto_certificates(panel: Any) -> None:
    """Domeny bez HTTPS i certyfikaty z błędem — sam dobiera albo wydaje (services.certs.auto_issue)."""
    from .certs import auto_issue

    for line in await auto_issue(panel):
        logger.info(f"certyfikaty (auto): {line}")


async def archive_jobs(panel: Any) -> None:
    count = panel.jobs.auto_archive()
    if count:
        logger.info(f"zadania: {count} starych błędów przeniesiono do archiwum")


async def tick(panel: Any, hourly: bool) -> None:
    from .migrate import sweep_leftovers
    from .disk_care import tick as disks
    from .file_links import tick as shared_files
    from .git_deploy import tick as git_commits
    from .hours import tick as work_hours
    from .mailer import tick as mailbox
    from .node_costs import tick as node_bills
    from .own_domain import tick as own_domains
    from .sleep import tick as sleeping_apps
    from .stack_git import tick as stack_commits
    from .standby import tick as standby_nodes
    from .wireguard import expire_tick as wireguard_expiry, keep_up as wireguard_up, watch_tick as wireguard_clients

    for check in ([standby_nodes, work_hours, sleeping_apps, git_commits, stack_commits, gateways, panel_backup, crash_loops, wireguard_up, wireguard_expiry, wireguard_clients, own_domains, shared_files, mailbox] + ([archive_jobs, certificates, auto_certificates, sweep_leftovers, disks, node_bills] if hourly else [])):
        try:
            await check(panel)
        except Exception as exc:  # noqa: BLE001 — jedna kontrola nie zatrzymuje pozostałych
            logger.warning(f"kontrola {check.__name__}: {type(exc).__name__}: {exc}")
