"""Testy certyfikatów: wykrywanie stagingu, walidacja domen, automatyczne podpinanie do hostów proxy."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from deployra_common.jobs import Job
from deployra_panel.services import certs as certs_svc
from deployra_panel.services import proxy_state, relay


def test_find_covering_skips_staging_and_self_signed(admin):
    panel = admin.app.state.panel
    future = (datetime.now(timezone.utc) + timedelta(days=60)).isoformat()
    panel.db.insert(
        "certificates", name="staging", domains=["*.chlebek.site"], challenge="dns-cloudflare",
        status="valid", expires_at=future, staging=1, self_signed=0,
    )
    panel.db.insert(
        "certificates", name="self", domains=["kupony.chlebek.site"], challenge="custom",
        status="valid", expires_at=future, staging=0, self_signed=1,
    )
    assert certs_svc.find_covering(panel, ["kupony.chlebek.site"]) is None

    prod_id = panel.db.insert(
        "certificates", name="prod", domains=["*.chlebek.site"], challenge="dns-cloudflare",
        status="valid", expires_at=future, staging=0, self_signed=0,
    )
    found = certs_svc.find_covering(panel, ["kupony.chlebek.site"])
    assert found and found["id"] == prod_id


def test_issue_attaches_matching_site_and_pushes_proxy(admin, monkeypatch):
    panel = admin.app.state.panel
    panel.db.set_setting("acme_email", "admin@example.com")
    failed_cert = panel.db.insert(
        "certificates", name="old", domains=["kupony.chlebek.site"], challenge="http", status="error",
    )
    site_id = panel.db.insert(
        "sites", kind="proxy", domains=["kupony.chlebek.site"],
        target={"type": "address", "host": "10.8.0.30", "port": 8085, "scheme": "http", "path": ""},
        cert_id=failed_cert, ssl_forced=0, http2=1, enabled=1,
    )
    new_cert = certs_svc.create(panel, ["kupony.chlebek.site"])

    future = (datetime.now(timezone.utc) + timedelta(days=90)).isoformat()
    pushed = []

    async def fake_start_and_follow(client, path, payload, job, prefix=""):
        return {"result": {"not_after": future, "issuer": "CN=R10,O=Let's Encrypt,C=US", "staging": False, "self_signed": False, "domains": ["kupony.chlebek.site"]}}

    async def fake_push(p):
        pushed.append(True)
        return {"ok": True, "status": "applied"}

    monkeypatch.setattr(panel, "gateway_client", lambda: object())
    monkeypatch.setattr(relay, "start_and_follow", fake_start_and_follow)
    monkeypatch.setattr(proxy_state, "push", fake_push)

    asyncio.run(certs_svc.issue(panel, Job("j1", "cert"), new_cert))

    cert_row = panel.db.get("certificates", new_cert)
    assert cert_row["status"] == "valid" and cert_row["staging"] == 0
    assert panel.db.get("sites", site_id)["cert_id"] == new_cert
    assert pushed == [True]


def test_proxy_save_rejects_mismatched_cert_and_renders_badges(admin, monkeypatch):
    panel = admin.app.state.panel
    future = (datetime.now(timezone.utc) + timedelta(days=60)).isoformat()
    other_cert = panel.db.insert(
        "certificates", name="other", domains=["other.example.com"], challenge="http",
        status="valid", expires_at=future, staging=0,
    )
    staging_cert = panel.db.insert(
        "certificates", name="stg", domains=["*.chlebek.site"], challenge="dns-cloudflare",
        status="valid", expires_at=future, staging=1, issuer="CN=(STAGING) Pretend Pear X1",
    )

    async def fake_push(p):
        return {"ok": True, "status": "applied"}

    monkeypatch.setattr(proxy_state, "push", fake_push)

    bad = admin.post("/proxy/hosts/save", data={
        "kind": "proxy", "domains": "kupony.chlebek.site",
        "target_type": "address", "host": "10.8.0.30", "port": "8085", "scheme": "http",
        "cert": str(other_cert), "enabled": "1",
    })
    assert bad.status_code == 400

    ok = admin.post("/proxy/hosts/save", data={
        "kind": "proxy", "domains": "kupony.chlebek.site",
        "target_type": "address", "host": "10.8.0.30", "port": "8085", "scheme": "http",
        "cert": str(staging_cert), "enabled": "1",
    })
    assert ok.status_code == 204

    certs_page = admin.get("/certs")
    assert certs_page.status_code == 200
    assert "Staging" in certs_page.text

    # Nieudany certyfikat nie powinien renderować linku https:// na liście proxy
    err_cert = panel.db.insert("certificates", name="err", domains=["bad.example.com"], challenge="http", status="error")
    panel.db.insert(
        "sites", kind="proxy", domains=["bad.example.com"],
        target={"type": "address", "host": "10.8.0.30", "port": 8085, "scheme": "http", "path": ""},
        cert_id=err_cert, ssl_forced=0, http2=1, enabled=1,
    )
    hosts_page = admin.get("/proxy/hosts")
    assert 'href="http://bad.example.com"' in hosts_page.text
    assert 'href="https://bad.example.com"' not in hosts_page.text


def test_sync_from_gateway_autolinks_orphaned_cert_once_and_watch_reissues_staging(admin, monkeypatch):
    from deployra_panel.services import watch

    panel = admin.app.state.panel
    future = (datetime.now(timezone.utc) + timedelta(days=80)).isoformat()
    valid_cert = panel.db.insert(
        "certificates", name="kupony.chlebek.site", domains=["kupony.chlebek.site"], challenge="http", status="valid",
    )
    site_id = panel.db.insert(
        "sites", kind="proxy", domains=["kupony.chlebek.site"],
        target={"type": "address", "host": "10.8.0.30", "port": 8085, "scheme": "http", "path": ""},
        cert_id=None, ssl_forced=0, http2=1, enabled=1,
    )

    class FakeGw:
        async def get(self, path):
            assert path == "/api/certs"
            return [{
                "id": valid_cert, "domains": ["kupony.chlebek.site"], "issuer": "CN=R10,O=Let's Encrypt",
                "staging": False, "self_signed": False, "not_after": future, "days_left": 80,
            }]

    pushed = []

    async def fake_push(p):
        pushed.append(True)
        return {"ok": True, "status": "applied"}

    monkeypatch.setattr(panel, "gateway_client", lambda: FakeGw())
    monkeypatch.setattr(proxy_state, "push", fake_push)

    # Pierwsza synchronizacja automatycznie podpina osierocony ważny certyfikat do hosta bez certyfikatu
    asyncio.run(certs_svc.sync_from_gateway(panel))
    assert panel.db.get("sites", site_id)["cert_id"] == valid_cert
    assert pushed == [True]

    # Ręczne odpięcie certyfikatu przez użytkownika pozostaje zachowane przy kolejnej synchronizacji
    panel.db.update("sites", site_id, cert_id=None)
    asyncio.run(certs_svc.sync_from_gateway(panel))
    assert panel.db.get("sites", site_id)["cert_id"] is None

    # watch.certificates automatycznie odnawia certyfikat stagingowy, gdy acme_staging jest wyłączone
    stg_cert = panel.db.insert(
        "certificates", name="stg", domains=["stg.example.com"], challenge="http",
        status="valid", expires_at=future, staging=1,
    )
    reissued = []

    async def fake_issue(p, job, cid):
        reissued.append(cid)
        panel.db.update("certificates", cid, staging=0)
        return {"not_after": future}

    monkeypatch.setattr(certs_svc, "issue", fake_issue)
    asyncio.run(watch.certificates(panel))
    assert reissued == [stg_cert]
