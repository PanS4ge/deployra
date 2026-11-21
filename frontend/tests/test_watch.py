"""Brakujące alerty: certyfikat wygasa, bramka nie odpowiada, zadanie cykliczne / kopia panelu nie wyszły."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from deployra_panel.services import alerts, watch


@pytest.fixture
def events(monkeypatch):
    seen = []

    async def capture(panel, rule_id, message):
        seen.append((rule_id, message.title))
        return True

    monkeypatch.setattr(alerts, "event", capture)
    return seen


def _firing(panel, rule):
    return panel.db.fetchall("SELECT * FROM alerts WHERE rule = ? AND status = 'firing'", [rule])


def test_certificate_expiring_fires_once_and_resolves(admin, events):
    panel = admin.app.state.panel
    soon = (datetime.now(timezone.utc) + timedelta(days=5)).isoformat()
    cert = panel.db.insert("certificates", name="x", domains=["app.example.com"], challenge="http", status="valid", expires_at=soon)
    asyncio.run(watch.certificates(panel))
    asyncio.run(watch.certificates(panel))
    assert len(_firing(panel, "cert_expiring")) == 1 and [e[0] for e in events] == ["cert_expiring"]  # raz, nie co godzinę
    panel.db.update("certificates", cert, expires_at=(datetime.now(timezone.utc) + timedelta(days=80)).isoformat())
    asyncio.run(watch.certificates(panel))
    assert _firing(panel, "cert_expiring") == [] and events[-1][0] == "cert_expiring"  # wiadomość „odnowiony”


def test_cert_request_validation(admin):
    from deployra_panel.services import certs

    panel = admin.app.state.panel
    cert = {"id": 1, "domains": ["app.example.com"], "challenge": "http"}
    panel.db.set_setting("acme_email", "")
    with pytest.raises(ValueError) as exc:
        certs.request_for(panel, cert)
    assert "ustawieniach" in str(exc.value)

    panel.db.set_setting("acme_email", "admin@example.com")
    cf_cert = {"id": 2, "domains": ["*.example.com"], "challenge": "dns-cloudflare"}
    with pytest.raises(ValueError) as exc:
        certs.request_for(panel, cf_cert)
    assert "Cloudflare" in str(exc.value)

    panel.db.set_setting("cloudflare_token", panel.sealer.seal("my-token"))
    req = certs.request_for(panel, cf_cert)
    assert req.cloudflare_token == "my-token"
    assert req.email == "admin@example.com"


def test_watch_auto_renews_expiring_certificate(admin, monkeypatch):
    panel = admin.app.state.panel
    soon = (datetime.now(timezone.utc) + timedelta(days=5)).isoformat()
    cert = panel.db.insert("certificates", name="x", domains=["app.example.com"], challenge="http", status="valid", expires_at=soon)

    renewed = []

    async def fake_issue(p, job, cert_id):
        renewed.append(cert_id)
        future = (datetime.now(timezone.utc) + timedelta(days=90)).isoformat()
        panel.db.update("certificates", cert_id, status="valid", expires_at=future)
        return {"not_after": future}

    monkeypatch.setattr("deployra_panel.services.certs.issue", fake_issue)
    monkeypatch.setattr(panel, "gateway_client", lambda: object())

    asyncio.run(watch.certificates(panel))

    assert renewed == [cert]
    row = panel.db.get("certificates", cert)
    assert row["status"] == "valid"
    assert _firing(panel, "cert_expiring") == []


def test_watch_auto_renew_failure_alerts(admin, events, monkeypatch):
    from deployra_common.jobs import JobFailed

    panel = admin.app.state.panel
    soon = (datetime.now(timezone.utc) + timedelta(days=5)).isoformat()
    cert = panel.db.insert("certificates", name="x", domains=["app.example.com"], challenge="http", status="valid", expires_at=soon)

    async def fail_issue(p, job, cert_id):
        c = panel.db.get("certificates", cert_id)
        await watch.cert_failed(panel, c, "lego failed: connection timeout")
        raise JobFailed("lego failed: connection timeout")

    monkeypatch.setattr("deployra_panel.services.certs.issue", fail_issue)
    monkeypatch.setattr(panel, "gateway_client", lambda: object())

    asyncio.run(watch.certificates(panel))

    assert len(_firing(panel, "cert_expiring")) == 1
    assert any(e[0] == "cert_renew_failed" for e in events)


def test_gateway_offline_after_grace(admin, events, monkeypatch):
    panel = admin.app.state.panel
    gw = panel.db.insert("gateway", name="oracle", role="edge", status="paired", secret=panel.sealer.seal(b"e" * 32), api_url="http://10.66.0.7:2751")

    class Down:
        async def get(self, path, **_):
            raise OSError("brak trasy")

    monkeypatch.setattr(panel, "client_for_gateway", lambda g: Down())
    asyncio.run(watch.gateways(panel))
    assert _firing(panel, "gateway_offline") == []  # chwilowa przerwa — jeszcze bez alertu
    watch._DOWN_SINCE[gw] -= watch.GATEWAY_GRACE + 1
    asyncio.run(watch.gateways(panel))
    assert len(_firing(panel, "gateway_offline")) == 1

    class Up:
        async def get(self, path, **_):
            return {"peers": []}

    monkeypatch.setattr(panel, "client_for_gateway", lambda g: Up())
    asyncio.run(watch.gateways(panel))
    assert _firing(panel, "gateway_offline") == []


def test_failed_task_and_auto_backup_alert(admin, events, monkeypatch):
    from deployra_panel.services import backup_storage

    panel = admin.app.state.panel
    asyncio.run(watch.task_failed(panel, {"id": 1, "app_id": 0, "name": "kopia"}, "failed", "exit 1"))
    assert events[-1][0] == "task_failed"
    panel.db.set_setting("backup_config", {"target": "local", "auto_hours": 24})
    calls = []
    monkeypatch.setattr(backup_storage, "run_backup", lambda p: calls.append(1) or {"ok": False, "error": "dysk pełny"})
    asyncio.run(watch.panel_backup(panel))
    asyncio.run(watch.panel_backup(panel))
    assert calls == [1] and events[-1][0] == "panel_backup_failed"  # drugi raz za wcześnie — bez kopii


def test_crash_loop_detection(admin):
    panel = admin.app.state.panel
    node_id = panel.db.insert("nodes", name="node1", status="paired", transport="wireguard", tunnel_ip="10.66.0.2")
    node = panel.db.get("nodes", node_id)

    class MockClient:
        def __init__(self, containers):
            self.containers = containers

        async def get(self, path, *args, **kwargs):
            return self.containers

    # 1. Kontener w stanie restarting
    panel.node_client = lambda n: MockClient([
        {"Id": "c1234567890ab", "Names": ["/broken-app"], "State": "restarting"}
    ])
    asyncio.run(watch.crash_loops(panel))
    assert len(_firing(panel, "container_crash_loop")) == 1

    # 2. Kontener wraca do normy (running)
    panel.node_client = lambda n: MockClient([
        {"Id": "c1234567890ab", "Names": ["/broken-app"], "State": "running"}
    ])
    asyncio.run(watch.crash_loops(panel))
    assert len(_firing(panel, "container_crash_loop")) == 0

