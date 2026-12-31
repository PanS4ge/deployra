"""Projekty: skład, dostęp kont do całości, działania na wszystkim i pola w formularzach aplikacji."""

import pytest

from deployra_common.schemas import AppSpec
from deployra_panel.db import now
from deployra_panel.permissions import Permission, encode
from deployra_panel.services import access, databases, deploy, power, projects, relay, stack_rows
from test_app_settings_roundtrip import EditForm
from test_resources import nodes, wait_job  # noqa: F401 — fixture `nodes`

ROOT = {"permissions": encode({Permission.FULL_ACCESS}), "id": 1}


def app(panel, slug="web", status="running"):
    spec = AppSpec.model_validate({"slug": slug, "source": {"kind": "image", "image": "nginx:1"}, "container_port": 80})
    app_id = deploy.create_app_row(panel, slug, 1, spec, {})
    panel.db.update("apps", app_id, status=status)
    return app_id


def account(panel, email="ala@example.com", scoped=1):
    return panel.db.insert("users", email=email, name="Ala", surname="", password_hash="x", permissions="", scoped=scoped, created_at=now())


def grants(panel, user_id):
    return {g["app_id"]: (g["perms"], g["project_id"]) for g in access.grants_for(panel, user_id)}


def test_a_thing_belongs_to_one_project_and_survives_its_removal(admin, nodes):
    panel = admin.app.state.panel
    shop, blog = projects.save(panel, None, " Sklep ", "blue", "opis"), projects.save(panel, None, "Blog", "nieznany")
    assert panel.db.get("projects", shop)["name"] == "Sklep" and panel.db.get("projects", blog)["color"] == "violet"
    for bad in ("", "  ", "x" * 61, "Sklep"):
        with pytest.raises(ValueError):
            projects.save(panel, None, bad)
    web = app(panel)
    projects.assign(panel, "app", web, shop)
    projects.assign(panel, "app", web, blog)
    assert projects.app_ids(panel, shop) == [] and projects.app_ids(panel, blog) == [web]
    projects.delete(panel, blog)
    assert panel.db.get("apps", web) and projects.of(panel, "app", web) is None
    with pytest.raises(ValueError):
        projects.assign(panel, "app", 999, shop)


def test_members_get_every_app_and_a_separate_grant_wins(admin, nodes):
    panel = admin.app.state.panel
    shop, ala = projects.save(panel, None, "Sklep"), account(panel)
    first, second, own = app(panel, "a"), app(panel, "b"), app(panel, "c")
    access.add(panel, ala, "app", "PLD", app_id=own)
    projects.assign(panel, "app", first, shop)
    projects.assign(panel, "app", own, shop)
    projects.set_member(panel, ROOT, shop, ala, "L")
    assert grants(panel, ala) == {own: ("PLD", None), first: ("L", shop)}

    projects.assign(panel, "app", second, shop)  # dodana później też jest widoczna
    projects.set_member(panel, ROOT, shop, ala, "PL")
    assert grants(panel, ala) == {own: ("PLD", None), first: ("PL", shop), second: ("PL", shop)}

    access.add(panel, ala, "app", "LF", app_id=second)  # osobne przypisanie zastępuje to z projektu
    assert grants(panel, ala)[second] == ("LF", None)
    row = panel.db.fetchone("SELECT id FROM grants WHERE app_id = ? AND user_id = ?", [second, ala])
    assert admin.post(f"/settings/users/{ala}/servers/{row['id']}/delete").status_code == 204
    assert grants(panel, ala)[second] == ("PL", shop)  # a po jego usunięciu projekt przejmuje dostęp z powrotem

    projects.assign(panel, "app", first, None)
    assert first not in grants(panel, ala)
    projects.remove_member(panel, shop, ala)
    assert grants(panel, ala) == {own: ("PLD", None)}


def test_nobody_gives_a_project_more_than_they_have(admin, nodes):
    panel = admin.app.state.panel
    shop, ala = projects.save(panel, None, "Sklep"), account(panel)
    with pytest.raises(ValueError):
        projects.set_member(panel, {"permissions": "", "id": 5}, shop, ala, "D")
    assert projects.members(panel, shop) == []


def test_access_from_a_project_is_not_edited_on_the_account_page(admin, nodes):
    panel = admin.app.state.panel
    shop, ala, web = projects.save(panel, None, "Sklep"), account(panel), app(panel)
    projects.assign(panel, "app", web, shop)
    projects.set_member(panel, ROOT, shop, ala, "L")
    grant_id = panel.db.fetchone("SELECT id FROM grants WHERE user_id = ?", [ala])["id"]
    assert "Sklep" in admin.get(f"/settings/users/{ala}/servers").text
    assert admin.post(f"/settings/users/{ala}/servers/{grant_id}", data={"perm_P": "1"}).status_code == 400
    assert admin.post(f"/settings/users/{ala}/servers/{grant_id}/delete").status_code == 400
    assert grants(panel, ala) == {web: ("L", shop)}


def test_pages_forms_and_membership_through_the_panel(admin, nodes):
    panel = admin.app.state.panel
    web, ala = app(panel), account(panel)
    assert "Nie masz jeszcze projektów" in admin.get("/projects").text
    made = admin.post("/projects", data={"name": "Sklep", "color": "green", "note": "<b>x</b>"})
    shop = int(made.headers["HX-Redirect"].rsplit("/", 1)[1])
    assert admin.post("/projects", data={"name": "Sklep"}).status_code == 400
    assert f"app:{web}" in admin.get(f"/projects/{shop}/add").text
    assert admin.post(f"/projects/{shop}/items", data={}).status_code == 400
    assert admin.post(f"/projects/{shop}/items", data={"item": ["app:999"]}).status_code == 400
    assert admin.post(f"/projects/{shop}/items", data={"item": [f"app:{web}", "stack:1:local:blog"]}).status_code == 204
    assert admin.post(f"/projects/{shop}/members", data={"user_id": ala, "perm_L": "1"}).status_code == 204
    page = admin.get(f"/projects/{shop}").text
    assert "ala@example.com" in page and "/nodes/1/stacks/blog" in page and "<b>x</b>" not in page
    assert "Sklep" in admin.get("/projects").text and "project-tag" in admin.get("/apps").text and "project-tag" in admin.get(f"/apps/{web}").text
    assert "Sklep" in admin.get("/search?q=skl").text

    edit = admin.get(f"/apps/{web}/edit").text
    assert f'<option value="{shop}" selected>Sklep' in edit
    assert admin.post(f"/apps/{web}/edit", data=EditForm(edit).data).status_code == 204
    assert projects.of(panel, "app", web)["id"] == shop  # bez tego pola (np. zapis przez API) nic się nie zmienia
    assert admin.post(f"/apps/{web}/edit", data={**EditForm(edit).data, "project_id": ""}).status_code == 204
    assert projects.of(panel, "app", web) is None
    stack = stack_rows.find(panel, 1, "local", "blog")
    assert admin.post(f"/projects/{shop}/items/stack/{stack['id']}/remove").status_code == 204
    assert admin.post(f"/projects/{shop}/items/stack/{stack['id']}/remove").status_code == 404
    assert admin.post(f"/projects/{shop}/delete").status_code == 204 and admin.get(f"/projects/{shop}").status_code == 404


def test_one_failure_does_not_stop_the_rest(admin, nodes, monkeypatch):
    panel = admin.app.state.panel
    shop, seen = projects.save(panel, None, "Sklep"), []
    for slug in ("a", "b", "c"):
        projects.assign(panel, "app", app(panel, slug, "new" if slug == "c" else "running"), shop)
    projects.assign(panel, "stack", stack_rows.ensure(panel, 1, "local", "blog")["id"], shop)

    async def act(_panel, row, action):
        seen.append((row["slug"], action))
        if row["slug"] == "a":
            raise ValueError("zepsute")

    async def follow(_client, path, _body, _job, _prefix=""):
        seen.append(path)

    monkeypatch.setattr(power, "run", act)
    monkeypatch.setattr(relay, "start_and_follow", follow)
    job = wait_job(panel, admin.post(f"/projects/{shop}/run/stop").headers["HX-Redirect"].rsplit("/", 1)[1])
    assert seen == [("a", "stop"), ("b", "stop"), "/api/stacks/blog/stop?ep=local"]  # niewdrożonej nie ma czego zatrzymać
    assert job.status == "error" and any("zepsute" in line for line in job.lines)
    assert admin.post(f"/projects/{shop}/run/kill").status_code == 404


def test_removed_things_leave_the_project(admin, nodes):
    panel = admin.app.state.panel
    shop = projects.save(panel, None, "Sklep")
    row = stack_rows.ensure(panel, 1, "local", "blog")
    conn = panel.db.insert("db_connections", name="baza", node_id=1, endpoint="local", container="pg", created_at=now())
    projects.assign(panel, "stack", row["id"], shop)
    projects.assign(panel, "db", conn, shop)
    stack_rows.forget(panel, row)
    databases.delete(panel, conn)
    assert panel.db.fetchall("SELECT * FROM project_items") == []


def test_copies_land_next_to_the_original(admin, nodes):
    panel = admin.app.state.panel
    shop, web, copy = projects.save(panel, None, "Sklep"), app(panel), app(panel, "web-2")
    projects.follow(panel, web, copy)
    assert projects.of(panel, "app", copy) is None
    projects.assign(panel, "app", web, shop)
    projects.follow(panel, web, copy)
    assert projects.app_ids(panel, shop) == [web, copy]
