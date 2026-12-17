"""Pliki do docker-compose: pole w stackach, kreatorze i karcie aplikacji."""

from __future__ import annotations

import io
import zipfile

import pytest

from deployra_common import hostaccess
from deployra_common.schemas import AppSource, AppSpec
from deployra_panel.context import Panel
from deployra_panel.services import deploy, stack_files

COMPOSE = "services:\n  web:\n    build: .\n"


class FakeNode:
    def __init__(self):
        self.uploads = []

    async def upload_file(self, path, file_path, **kw):
        with zipfile.ZipFile(file_path) as archive:
            self.uploads.append((path, {n: archive.read(n) for n in archive.namelist()}))
        return {"files": len(self.uploads[-1][1])}

    async def get(self, path, **kw):
        if path.startswith("/api/stack-files/"):
            return {"files": [{"path": "conf/stary.conf", "size": 5}], "more": False}
        if path.startswith("/api/stacks/"):
            return {"name": "web", "compose": COMPOSE, "env": {}}
        return {"ports": []}


@pytest.fixture
def node(admin, monkeypatch):
    panel = admin.app.state.panel
    fake = FakeNode()
    fake.id = panel.db.insert("nodes", name="dom", transport="direct", status="paired", api_url="http://n:2750",
                              secret=panel.sealer.seal(b"n" * 32), info={"version": "4.3.0"})  # fmt: skip
    monkeypatch.setattr(Panel, "node_client", lambda self, n: fake)
    return fake


def _zip(files: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, text in files.items():
            archive.writestr(name, text)
    return buffer.getvalue()


def test_flatten_respects_folders_used_in_compose():
    assert stack_files.flatten(["app-main/Dockerfile", "app-main/src/x"], COMPOSE)
    assert not stack_files.flatten(["conf/nginx.conf"], "services: {web: {volumes: ['./conf:/etc/nginx']}}")
    assert not stack_files.flatten(["web/Dockerfile"], "services:\n  web:\n    build: web\n")
    assert stack_files.flatten(["web/Dockerfile"], COMPOSE)  # sama nazwa usługi to nie folder
    assert not stack_files.flatten(["a/x", "b/y"], COMPOSE)


def test_stack_form_uploads_files_before_deploy(admin, node):
    page = admin.get(f"/nodes/{node.id}/stacks/web").text
    assert 'name="stack_files"' in page and "conf/stary.conf" in page
    reply = admin.post(f"/nodes/{node.id}/stacks/save", data={"name": "web", "compose": COMPOSE},
                       files=[("stack_files", ("Dockerfile", b"FROM x")), ("stack_files", ("app.js", b"y"))])  # fmt: skip
    assert reply.status_code < 400
    assert node.uploads == [("/api/stack-files/web?flatten=0&ep=local", {"Dockerfile": b"FROM x", "app.js": b"y"})]
    admin.post(f"/nodes/{node.id}/stacks/save", data={"name": "web", "compose": COMPOSE},
               files={"stack_files": ("p.zip", _zip({"p-main/Dockerfile": "FROM x"}))})  # fmt: skip
    assert node.uploads[-1][0].startswith("/api/stack-files/web?flatten=1")
    bad = admin.post(f"/nodes/{node.id}/stacks/save", data={"name": "web", "compose": COMPOSE}, files={"stack_files": ("p.zip", b"nie zip")})
    assert bad.status_code == 400 and len(node.uploads) == 2


def test_old_node_is_named_and_nothing_is_sent(admin, node):
    panel = admin.app.state.panel
    panel.db.update("nodes", node.id, info={"version": "4.2.0"})
    page = admin.get(f"/nodes/{node.id}/stacks/new").text
    assert 'name="stack_files"' not in page and stack_files.since_text() in page
    reply = admin.post(f"/nodes/{node.id}/stacks/save", data={"name": "web", "compose": COMPOSE}, files={"stack_files": ("a", b"x")})
    assert reply.status_code == 400 and node.uploads == []


def test_compose_app_wizard_and_card(admin, node):
    panel = admin.app.state.panel
    assert 'name="stack_files"' in admin.get("/apps/new").text
    reply = admin.post("/apps/new", data={"kind": "compose", "name": "Sklep", "node_id": node.id, "compose": COMPOSE, "container_port": "80"},
                       files={"stack_files": ("Dockerfile", b"FROM x")})  # fmt: skip
    assert reply.status_code < 400 and node.uploads[0][0].startswith("/api/stack-files/sklep?")
    app = panel.db.get("apps", "sklep", key="slug")
    assert "conf/stary.conf" in admin.get(f"/apps/{app['id']}/stack-files").text
    assert admin.post(f"/apps/{app['id']}/stack-files", files={"stack_files": ("app.js", b"y")}).status_code < 400
    assert node.uploads[-1][1] == {"app.js": b"y"}
    assert admin.post(f"/apps/{app['id']}/stack-files", data={"x": "1"}).status_code == 400

    other = deploy.create_app_row(panel, "bot", node.id, AppSpec(slug="bot", source=AppSource(kind="image", image="x"), container_port=80), {})
    assert admin.post(f"/apps/{other}/stack-files", files={"stack_files": ("a", b"y")}).status_code == 400


def test_uploaded_file_cannot_bypass_host_access_check():
    assert hostaccess.compose_problems("include: [inny.yml]\nservices: {a: {image: x}}")
    assert hostaccess.compose_problems("services: {a: {extends: {file: inny.yml, service: b}}}")
    assert hostaccess.compose_problems("services: {a: {image: x, volumes: ['../../../etc:/h']}}")
    assert not hostaccess.compose_problems("services: {a: {build: ., volumes: ['./conf:/etc/app', 'dane:/data']}}")
