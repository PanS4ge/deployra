"""Dokumentacja `/api/v1`: opisana jest każda trasa, a strona, OpenAPI i pliki w `docs/` mówią to samo co kod."""

import json
from pathlib import Path

from deployra_panel import i18n
from deployra_panel.i18n import catalog
from deployra_panel.services import api_docs, tokens

DOCS = Path(__file__).resolve().parents[2] / "docs"


def test_every_route_has_a_group_text_and_example():
    routes, grouped = api_docs._routes(), [name for names in api_docs.GROUPS.values() for name in names]
    assert sorted(grouped) == sorted(routes)
    for lang in catalog.languages:
        token = i18n.current.set(lang)
        try:
            text = json.dumps(api_docs.schema(), ensure_ascii=False)
        finally:
            i18n.current.reset(token)
        assert "apidoc." not in text, text[text.index("apidoc."):][:60]
    doc = api_docs.schema()
    for methods in doc["paths"].values():
        for spec in methods.values():
            assert spec["operationId"] in api_docs.ANSWERS or spec["responses"]["200"]["content"]["application/json"]["example"] == api_docs._JOB
            assert spec.get("x-scope") in (None, *tokens.SCOPES)
    assert set(api_docs.ANSWERS) | set(api_docs.BODIES) | set(api_docs.QUERIES) <= set(routes)


def test_example_bodies_are_valid():
    """Przykład, którego API by nie przyjęło, jest gorszy niż brak przykładu."""
    from deployra_panel.routes import api_manage as m

    models = {"create_app": m.NewApp, "update_app": m.AppChanges, "update_env": m.EnvChanges, "replace_env": m.EnvReplace, "restore_version": m.RestoreVersion,
              "set_hours": m.Hours, "restore_backup": m.BackupName, "create_project": m.NewProject, "update_project": m.ProjectChanges, "save_stack": m.StackBody,
              "create_proxy_host": m.ProxyHost, "update_proxy_host": m.ProxyChanges}  # fmt: skip
    assert set(models) == set(api_docs.BODIES)
    for name, model in models.items():
        model.model_validate(api_docs.BODIES[name])


def test_markdown_files_are_current():
    for lang, name in api_docs.FILES.items():
        assert (DOCS / name).read_text(encoding="utf-8") == api_docs.markdown(lang), "uruchom: python scripts/api_docs.py"


def test_openapi_is_public_and_says_nothing_about_the_panel(client, admin):
    from deployra_panel import __version__

    admin.app.state.panel.db.insert("projects", name="Tajny projekt", color="blue", created_at="x")
    client.cookies.clear()
    response = client.get("/api/v1/openapi.json")
    doc = response.json()
    assert response.status_code == 200 and doc["openapi"].startswith("3.") and doc["info"]["version"] == "1" and "Tajny" not in response.text
    assert __version__ not in json.dumps({k: v for k, v in doc.items() if k != "paths"})
    assert doc["paths"]["/api/v1/apps/{app}/deploy"]["post"]["x-scope"] == "deploy" and "/api/v1/{path}" not in str(doc["paths"])


def test_page_shows_every_route_with_this_panel_address(admin):
    page = admin.get("/settings/api/docs", headers={"HX-Request": ""}).text
    for route in api_docs._routes().values():
        assert route.path.replace("{ref}", "{app}") in page, route.path
    assert "http://testserver/api/v1/apps/blog/deploy?wait=30" in page and "apidoc." not in page.replace("/static/", "")
    assert "/settings/api/docs" in admin.get("/settings/api", headers={"HX-Request": ""}).text
