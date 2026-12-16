"""Diagnostyka hosta (DNS → certyfikat → trasa → HTTPS z zewnątrz), „Napraw HTTPS” i samonaprawa certyfikatów."""

from __future__ import annotations

import asyncio

import httpx

from deployra_panel.db import now
from deployra_panel.services import certs, site_doctor
from test_route_via_node import Fake, _offline


def _gateway(panel, monkeypatch, check=None):
    panel.db.insert("gateway", name="gw", role="hub", status="paired", secret=panel.sealer.seal(b"g" * 32), api_url="http://10.66.0.1:2751",
                    subnet="10.66.0.0/24", hub_address="10.66.0.1", public_host="203.0.113.10")  # fmt: skip
    gw = Fake()
    if check is not None:
        original = gw.post

        async def post(path, json=None, **kw):
            if path == "/api/check":
                gw.calls.append(("POST", path, json))
                return check
            return await original(path, json=json, **kw)

        gw.post = post
    monkeypatch.setattr(panel, "_client", lambda key, url, secret: gw)
    return gw


def test_missing_certificate_is_explained_with_a_fix(admin, monkeypatch):
    panel = admin.app.state.panel
    _gateway(panel, monkeypatch)

    def outside(request):
        raise httpx.ConnectError("[SSL: TLSV1_UNRECOGNIZED_NAME] tlsv1 unrecognized name")

    _offline(monkeypatch, dns={"203.0.113.10": {"203.0.113.10"}}, outside=outside)
    site_id = panel.db.insert("sites", kind="redirect", domains=["e8400.example.com"], redirect={"url": "https://x.example.com"}, enabled=1,
                              created_at=now())  # fmt: skip
    page = admin.post(f"/proxy/hosts/{site_id}/route-test").text
    assert "Domena nie ma rekordu w DNS" in page and "203.0.113.10" in page  # podpowiedź: rekord A na IP bramki
    assert "Host nie ma certyfikatu" in page and f"/proxy/hosts/{site_id}/fix-cert" in page
    assert "ERR_SSL_UNRECOGNIZED_NAME_ALERT" in page and "Pierwszy problem" in page


def test_node_behind_cloudflare_proxy_is_detected(admin, monkeypatch):
    panel = admin.app.state.panel
    _gateway(panel, monkeypatch, check={"ok": False, "status": None, "error": "timed out"})
    node_id = panel.db.insert("nodes", name="frog01", transport="direct", proxy_address="frog01.example.com", status="paired", secret="x",
                              api_url="https://frog01.example.com:2750")  # fmt: skip
    monkeypatch.setattr(panel, "node_client", lambda n: Fake())
    _offline(monkeypatch, dns={"frog01.example.com": {"104.21.3.4"}, "e8400.example.com": {"203.0.113.10"}, "203.0.113.10": {"203.0.113.10"}})
    site_id = panel.db.insert("sites", kind="proxy", domains=["e8400.example.com"], enabled=1, created_at=now(),
                              target={"type": "node", "node_id": node_id, "port": 8081, "scheme": "http", "path": ""})  # fmt: skip
    page = admin.post(f"/proxy/hosts/{site_id}/route-test").text
    assert "proxy Cloudflare" in page and "Port 8081" in page and "frog01" in page
    assert "DNS: e8400.example.com" in page


def test_fix_cert_creates_and_issues(admin, monkeypatch):
    panel = admin.app.state.panel
    issued = []

    async def issue(panel_, job, cert_id):
        issued.append(cert_id)
        return {}

    monkeypatch.setattr(certs, "issue", issue)
    site_id = panel.db.insert("sites", kind="proxy", domains=["a.example.com"], enabled=1, created_at=now(),
                              target={"type": "address", "host": "10.0.0.5", "port": 80, "scheme": "http", "path": ""})  # fmt: skip
    response = admin.post(f"/proxy/hosts/{site_id}/fix-cert")
    assert response.status_code in (200, 204, 303), response.text
    cert_id = panel.db.get("sites", site_id)["cert_id"]
    assert cert_id and panel.db.get("certificates", cert_id)["domains"] == ["a.example.com"]


def test_auto_issue_heals_sites_without_https(admin, monkeypatch):
    panel = admin.app.state.panel
    _gateway(panel, monkeypatch)
    issued = []

    async def issue(panel_, job, cert_id):
        issued.append(cert_id)
        return {}

    async def points_here(panel_, domain, expected):
        return domain != "nowhere.example.com"

    monkeypatch.setattr(certs, "issue", issue)
    monkeypatch.setattr(certs, "points_here", points_here)
    target = {"type": "address", "host": "10.0.0.5", "port": 80, "scheme": "http", "path": ""}
    fresh = panel.db.insert("sites", kind="proxy", domains=["new.example.com"], enabled=1, created_at=now(), target=target)
    lan = panel.db.insert("sites", kind="proxy", domains=["nas.lan"], enabled=1, created_at=now(), target=target)
    missing_dns = panel.db.insert("sites", kind="proxy", domains=["nowhere.example.com"], enabled=1, created_at=now(), target=target)
    off = panel.db.insert("sites", kind="proxy", domains=["off.example.com"], enabled=0, created_at=now(), target=target)
    broken = certs.create(panel, ["broken.example.com"])
    panel.db.update("certificates", broken, status="error", error="boom")
    panel.db.insert("sites", kind="proxy", domains=["broken.example.com"], enabled=1, created_at=now(), target=target, cert_id=broken)
    unused = certs.create(panel, ["unused.example.com"])  # żaden host go nie używa — nie ponawiamy
    panel.db.update("certificates", unused, status="error", error="boom")

    done = asyncio.run(certs.auto_issue(panel))
    assert panel.db.get("sites", fresh)["cert_id"] and sorted(issued) == sorted([panel.db.get("sites", fresh)["cert_id"], broken])
    assert not panel.db.get("sites", lan)["cert_id"] and not panel.db.get("sites", missing_dns)["cert_id"] and not panel.db.get("sites", off)["cert_id"]
    assert len(done) == 2
    issued.clear()
    assert asyncio.run(certs.auto_issue(panel)) == [] and issued == []  # w oknie AUTO_RETRY nie ponawia


def test_auto_issue_skips_foreign_domains_and_gives_up(admin, monkeypatch):
    """Domena kierująca gdzie indziej nie jest próbowana wcale, a trwale zepsuta — coraz rzadziej, w końcu wcale."""
    panel = admin.app.state.panel
    _gateway(panel, monkeypatch)
    tried = []

    async def issue(panel_, job, cert_id):
        tried.append(cert_id)
        panel_.db.update("certificates", cert_id, status="error", error="boom")
        raise certs.JobFailed("boom")

    async def resolve(host):
        return {"foreign.example.com": {"23.1.2.3"}, "ours.example.com": {"203.0.113.9"}}.get(host, set())

    async def ips(panel_):
        return {"203.0.113.9"}

    monkeypatch.setattr(certs, "issue", issue)
    monkeypatch.setattr(site_doctor, "resolve", resolve)
    monkeypatch.setattr(site_doctor, "gateway_ips", ips)
    target = {"type": "address", "host": "10.0.0.5", "port": 80, "scheme": "http", "path": ""}
    ids = {}
    for name in ("foreign", "ours", "expired"):
        ids[name] = certs.create(panel, [f"{name}.example.com"])
        panel.db.update("certificates", ids[name], status="error", error="x")
        panel.db.insert("sites", kind="proxy", domains=[f"{name}.example.com"], enabled=1, created_at=now(), target=target, cert_id=ids[name])
    clock = {"now": 1_900_000_000.0}
    monkeypatch.setattr(certs.time, "time", lambda: clock["now"])
    for _ in range(24 * 30):  # miesiąc, co godzinę
        asyncio.run(certs.auto_issue(panel))
        clock["now"] += 3600
    assert tried == [ids["ours"]] * certs.AUTO_LIMIT


def test_cert_hint_recognises_lego_cli_change():
    assert "lego" in site_doctor.cert_hint("flag provided but not defined: -accept-tos")
    assert "port 80" in site_doctor.cert_hint("acme: error: 400 :: urn:ietf:params:acme:error:connection :: Timeout during connect")
