"""Testy App Store / Marketplace: katalog aplikacji, filtrowanie, widok instalacji oraz 1-click deploy z proxy."""

from __future__ import annotations

import pytest


def test_marketplace_catalog(admin):
    res = admin.get("/apps/marketplace")
    assert res.status_code == 200, res.text
    html = res.text
    assert "Vaultwarden" in html
    assert "Nextcloud" in html
    assert "Uptime Kuma" in html
    assert "PostgreSQL 16" in html
    assert "Redis 7" in html
    assert "Gitea" in html


def test_marketplace_category_and_search(admin):
    # Filtrowanie kategorii: security
    res = admin.get("/apps/marketplace?category=security")
    assert res.status_code == 200
    assert "Vaultwarden" in res.text
    assert "PostgreSQL" not in res.text

    # Szukanie po nazwie: nextcloud
    res = admin.get("/apps/marketplace?q=nextcloud")
    assert res.status_code == 200
    assert "Nextcloud" in res.text
    assert "Vaultwarden" not in res.text


def test_marketplace_install_view(admin):
    panel = admin.app.state.panel
    panel.db.insert("nodes", name="srv1", status="paired", transport="wireguard", tunnel_ip="10.66.0.2")

    res = admin.get("/apps/marketplace/apps-catalog:vaultwarden/install")
    assert res.status_code == 200
    assert "Vaultwarden" in res.text
    assert "srv1" in res.text
    assert "slug" in res.text


def test_marketplace_install_submit(admin, monkeypatch):
    panel = admin.app.state.panel
    node_id = panel.db.insert("nodes", name="node-prod", status="paired", transport="wireguard", tunnel_ip="10.66.0.3")

    runs = []

    async def fake_deploy(p, job, app_id, **kwargs):
        runs.append(app_id)
        return True

    monkeypatch.setattr("deployra_panel.services.deploy.run", fake_deploy)

    # 1. Błąd - brak sparowanego węzła
    bad_res = admin.post(
        "/apps/marketplace/apps-catalog:vaultwarden/install",
        data={"name": "Bad Vault", "node_id": "999"},
        follow_redirects=False,
    )
    assert bad_res.status_code == 400

    # 2. Poprawna instalacja z domeną i SSL
    res = admin.post(
        "/apps/marketplace/apps-catalog:vaultwarden/install",
        data={
            "name": "My Vaultwarden",
            "slug": "my-vault",
            "node_id": str(node_id),
            "domains": "vault.example.com",
            "force_ssl": "1",
        },
        follow_redirects=False,
    )
    assert res.status_code in (204, 302, 303)
    redirect_url = res.headers.get("HX-Redirect") or res.headers.get("location")
    assert "/apps/" in redirect_url

    # Weryfikacja bazy danych
    from deployra_panel.services import deploy

    app = panel.db.get("apps", "my-vault", key="slug")
    assert app is not None
    assert app["name"] == "My Vaultwarden"
    assert app["node_id"] == node_id
    assert app["domains"] == ["vault.example.com"]
    spec, opts = deploy.load(panel, app)
    assert spec.source.kind == "image"
    assert "vaultwarden/server" in spec.source.image
    assert spec.container_port == 80
    assert spec.memory_mb == 128
