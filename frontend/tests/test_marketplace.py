"""App Store: bazy danych jednym kliknięciem i katalog projektów z selfh.st z poleceniem z repozytorium."""

from __future__ import annotations

import asyncio

import pytest

from deployra_panel.services import deploy, selfhst

ROWS = [
    ["1", "Immich", "immich", "immich.app", "github.com/immich-app/immich", "Self-hosted photos and videos", "GitHub", "0", "39", "Icons", "", "", "",
     "113874", "6886", "2026-09-11", "G", [34], [26], "1", "2", "3", "4", ""],
    ["2", "PhotoPrism", "photoprism", "photoprism.app", "github.com/photoprism/photoprism", "AI photos app", "GitHub", "0", "39", "None", "", "", "",
     "900", "1", "2020-01-01", "R", [], [], "", "", "", "", ""],
    ["3", "Zły", "../../etc", "javascript:alert(1)", "evil", "x", "GitHub", "0", "39", "Icons", "", "", "", "1", "1", "", "G", [], [], "", "", "", "", ""],
    ["4", "Memos", "memos", "javascript:alert(1)", "github.com/usememos/memos", "Notes", "GitHub", "0", "39", "Icons", "", "", "", "50", "1", "", "G", [], [], "", "", "", "", ""],
    "śmieć",
]  # fmt: skip


@pytest.fixture
def catalog(monkeypatch):
    async def apps(panel):
        return selfhst.clean(ROWS)

    monkeypatch.setattr(selfhst, "apps", apps)


def test_store_has_only_the_essentials(admin):
    html = admin.get("/apps/marketplace").text
    for name in ("PostgreSQL", "MariaDB", "MySQL", "Redis", "MongoDB"):
        assert name in html
    for gone in ("Vaultwarden", "Nextcloud", "Jellyfin", "Uptime Kuma", "Minecraft (Paper)"):
        assert gone not in html
    assert "/apps/marketplace/selfhst" in html and "https://selfh.st/apps/" in html and "/apps/docker-run" in html


def test_catalog_rows_are_cleaned_and_searchable(admin, catalog):
    items = selfhst.clean(ROWS)
    assert [a["ref"] for a in items] == ["immich", "photoprism", "memos"]  # zły identyfikator i śmieci pominięte, popularne wyżej
    assert items[2]["site"] == "" and items[1]["icon"] == "" and items[1]["inactive"]
    assert [a["ref"] for a in selfhst.search(items, "photo")] == ["photoprism", "immich"]  # nazwa przed opisem
    assert "PhotoPrism" not in admin.get("/apps/marketplace/selfhst").text  # porzucone tylko po wyszukaniu
    page = admin.get("/apps/marketplace/selfhst?q=photo").text
    assert "PhotoPrism" in page and "/apps/docker-run?app=immich" in page and "javascript:" not in page and "selfhst." not in page
    assert admin.get("/apps/marketplace/selfhst/nie-ma/icon").status_code == 404


README = """# App
```bash
docker run --rm --privileged multiarch/qemu-user-static --reset -p yes
```
  ```sh
  docker run -d \\
    -p 5230:5230 -v ~/.memos:/var/opt/memos neosmemo/memos:stable
  ```
"""


def test_install_command_comes_from_project_repository(admin, panel, catalog, monkeypatch):
    panel.db.insert("nodes", name="n1", transport="direct", api_url="http://127.0.0.1:1", status="paired", secret="x")
    asked = []

    async def get(client, url, limit):
        asked.append(url)
        return README.encode() if url.endswith("memos/HEAD/README.md") else None

    monkeypatch.setattr(selfhst, "_get", get)
    app = selfhst.clean(ROWS)[2]
    block, url = asyncio.run(selfhst.install_command(app))
    assert block.startswith("docker run -d") and "neosmemo/memos" in block and "qemu" not in block and url == asked[0]
    assert url == "https://raw.githubusercontent.com/usememos/memos/HEAD/README.md"
    page = admin.get("/apps/docker-run?app=memos").text
    assert "neosmemo/memos:stable" in page and url in page and "drun." not in page
    missing = admin.get("/apps/docker-run?app=immich").text
    assert "https://github.com/immich-app/immich" in missing and "immich.app" in missing
    before = len(asked)
    assert admin.get("/apps/docker-run?app=https://evil.example/x").status_code == 200 and len(asked) == before  # tylko projekty z listy
    assert selfhst.raw_urls("https://evil.example/a/b") == [] and selfhst.raw_urls("https://github.com/a/../b") == []


def test_one_click_install(admin, panel, monkeypatch):
    node_id = panel.db.insert("nodes", name="node-prod", status="paired", transport="direct", api_url="http://127.0.0.1:1")

    async def fake_deploy(p, job, app_id, **kwargs):
        return True

    monkeypatch.setattr("deployra_panel.services.deploy.run", fake_deploy)
    view = admin.get("/apps/marketplace/apps-catalog:postgres/install")
    assert view.status_code == 200 and "node-prod" in view.text
    url = "/apps/marketplace/apps-catalog:postgres/install"
    assert admin.post(url, data={"name": "Baza", "node_id": "999"}, follow_redirects=False).status_code == 400
    res = admin.post(url, data={"name": "Baza", "slug": "baza", "node_id": str(node_id), "domains": "db.example.com"}, follow_redirects=False)
    assert "/apps/" in (res.headers.get("HX-Redirect") or res.headers.get("location"))
    app = panel.db.get("apps", "baza", key="slug")
    spec, _ = deploy.load(panel, app)
    assert spec.source.image == "postgres:17-alpine" and spec.container_port == 5432 and app["domains"] == ["db.example.com"]
    assert len(spec.env["POSTGRES_PASSWORD"]) >= 24
