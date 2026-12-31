"""Narzędzia MCP do agentic hostingu: plan, tworzenie, zmiana, proxy, diagnoza."""

from __future__ import annotations

import json

import pytest

from deployra_panel.context import Panel
from deployra_panel.services import deploy
from deployra_panel.services.mcp_hosting import flow
from deployra_panel.services.mcp_server import registry


@pytest.fixture
def admin_user(panel: Panel) -> dict:
    uid = panel.db.insert("users", email="agent@deployra.local", password_hash="x", name="Agent", permissions="0")
    return panel.db.get("users", uid)


@pytest.fixture
def node_id(panel: Panel) -> int:
    return panel.db.insert("nodes", name="neptun", transport="direct", status="paired", info={"port_pool": [20000, 29999]})


async def call(panel: Panel, user: dict, tool: str, **args):
    res = await registry.call_tool(panel, user, tool, args)
    text = res["content"][0]["text"]
    if res["isError"]:
        return {"error": text}
    return json.loads(text)


@pytest.mark.anyio
async def test_plan_warns_about_public_port_as_container_port(panel: Panel, admin_user, node_id):
    out = await call(panel, admin_user, "deployra_plan_app", kind="image", name="Web", node_id=node_id, image="nginx:alpine",
                     container_port=20001, domains=["web.example.com"])
    assert out["valid"] is True
    assert any("public port pool" in w for w in out["warnings"])
    assert "web.example.com" in out["flow"][0] and ":20001" in out["flow"][0]
    assert not panel.db.get("apps", "web", key="slug")  # plan niczego nie tworzy


@pytest.mark.anyio
async def test_create_and_update_runtime_app(panel: Panel, admin_user, node_id):
    out = await call(panel, admin_user, "deployra_create_app", kind="runtime", runtime="php", name="Whytpy", node_id=node_id,
                     host_port=20001, domains=["whytpy.pl"], env={"APP_ENV": "prod"}, deploy=False)
    assert "error" not in out, out
    app = panel.db.get("apps", out["app_id"])
    spec, options = deploy.load(panel, app)
    assert (spec.container_port, spec.host_port, spec.memory_mb) == (80, 20001, 256)  # port i pamięć środowiska
    assert spec.env == {"APP_ENV": "prod"} and options["https"] is True

    upd = await call(panel, admin_user, "deployra_update_app", app_id=out["app_id"], host_port=20002, env_set={"DEBUG": "0"},
                     env_unset=["APP_ENV"], redeploy=False)
    assert set(upd["changed"]) == {"host_port", "env"}
    spec, _ = deploy.load(panel, panel.db.get("apps", out["app_id"]))
    assert spec.host_port == 20002 and spec.env == {"DEBUG": "0"} and spec.container_port == 80

    dup = await call(panel, admin_user, "deployra_create_app", kind="runtime", runtime="php", name="Whytpy", node_id=node_id, deploy=False)
    assert "error" in dup


@pytest.mark.anyio
async def test_create_app_rejects_unknown_runtime_and_offline_node(panel: Panel, admin_user, node_id):
    assert "Unknown runtime" in (await call(panel, admin_user, "deployra_create_app", kind="runtime", runtime="cobol", name="x",
                                            node_id=node_id))["error"]  # fmt: skip
    off = panel.db.insert("nodes", name="off", transport="direct", status="pending")
    assert "not paired" in (await call(panel, admin_user, "deployra_create_app", kind="image", image="nginx", name="y", node_id=off))["error"]


@pytest.mark.anyio
async def test_proxy_host_is_stored_like_the_form(panel: Panel, admin_user, node_id):
    out = await call(panel, admin_user, "deployra_create_proxy_host", domains=["App.Example.com"], node_id=node_id, port=20005, https=False)
    assert "error" not in out, out
    site = panel.db.get("sites", out["site_id"])
    assert site["domains"] == ["app.example.com"]
    assert site["target"] == {"type": "node", "node_id": node_id, "port": 20005, "scheme": "http", "path": ""}  # słownik, nie tekst

    taken = await call(panel, admin_user, "deployra_create_proxy_host", domains=["app.example.com"], target="http://10.0.0.5:8080", https=False)
    assert "already used" in taken["error"]

    other = await call(panel, admin_user, "deployra_create_proxy_host", domains=["ha.example.com"], target="http://192.168.1.10:8123", https=False)
    assert panel.db.get("sites", other["site_id"])["target"]["host"] == "192.168.1.10"

    upd = await call(panel, admin_user, "deployra_update_proxy_host", site_id=out["site_id"], port=20006)
    assert panel.db.get("sites", out["site_id"])["target"]["port"] == 20006, upd

    refused = await call(panel, admin_user, "deployra_delete_proxy_host", site_id=out["site_id"], confirm=False)
    assert "Refusing" in refused["error"]
    assert (await call(panel, admin_user, "deployra_delete_proxy_host", site_id=out["site_id"], confirm=True))["deleted"] == out["site_id"]


@pytest.mark.anyio
async def test_permissions_and_confirmations(panel: Panel, node_id):
    uid = panel.db.insert("users", email="ro@deployra.local", password_hash="x", name="RO", permissions="O")  # tylko MCP
    user = panel.db.get("users", uid)
    names = {t["name"] for t in registry.list_tools(user)}
    assert "deployra_plan_app" in names and "deployra_create_app" not in names and "deployra_exec" not in names
    res = await registry.call_tool(panel, user, "deployra_delete_app", {"app_id": 1, "confirm": True})
    assert res["isError"] and "Permission denied" in res["content"][0]["text"]


def test_flow_for_worker_and_static():
    from deployra_common.schemas import AppSpec

    worker = AppSpec(slug="bot", source={"kind": "runtime", "runtime": "python-script"})
    assert "background process" in flow(worker, "n1", None, {})[0]
    static = AppSpec(slug="site", source={"kind": "static"}, domains=["a.example.com"])
    assert "static nginx" in flow(static, "n1", None, {"https": True})[0]


@pytest.mark.anyio
async def test_search_logs_tool_works(panel: Panel, admin_user):
    out = await call(panel, admin_user, "deployra_search_logs", query="error level:error", hours=1)
    assert out == {"hits": [], "errors": [], "nodes": 0}  # wcześniej: ImportError (moduł logsearch nie istniał w panelu)


@pytest.mark.anyio
async def test_backup_tools_use_the_configured_storage(panel: Panel, admin_user, node_id, monkeypatch, tmp_path):
    """Lista kopii i zrzut bazy importowały funkcję, której nie ma, więc oba narzędzia zawsze kończyły się błędem."""
    from pathlib import Path

    class Node:
        async def download(self, path, file_path, timeout=None):
            assert path == "/api/containers/baza/action/quick/dump_sql"
            Path(file_path).write_bytes(b"GZ")
            return {}

    monkeypatch.setattr(panel, "node_client", lambda node: Node())
    dump = {"node_id": node_id, "container_id": "baza", "save_to_backup_storage": True}
    assert "Settings" in (await call(panel, admin_user, "deployra_dump_database", **dump))["error"]
    panel.db.set_setting("backup_config", {"target": "local", "local_path": str(tmp_path)})
    saved = await call(panel, admin_user, "deployra_dump_database", **dump)
    assert saved["size_bytes"] == 2 and (tmp_path / saved["filename"]).read_bytes() == b"GZ"
    (tmp_path / "deployra-backup-20260101-000000.json").write_text("{}", encoding="utf-8")
    listed = await call(panel, admin_user, "deployra_list_backups")
    assert listed["is_configured"] and listed["storage_type"] == "local" and "error" not in listed, listed


def test_every_import_inside_a_function_exists():
    """Import w środku funkcji psuje się dopiero przy jej wywołaniu, więc sprawdzamy wszystkie naraz."""
    import ast
    import importlib
    from pathlib import Path

    import deployra_panel

    root, missing = Path(deployra_panel.__file__).parent, []
    for file in root.rglob("*.py"):
        package = ["deployra_panel", *file.relative_to(root).parts[:-1]]
        for node in ast.walk(ast.parse(file.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.ImportFrom) or not (node.level or (node.module or "").startswith("deployra")):
                continue
            base = package[: len(package) - node.level + 1] if node.level else []
            name = ".".join([*base, *([node.module] if node.module else [])])
            module = importlib.import_module(name)
            for alias in node.names:
                if not hasattr(module, alias.name) and importlib.util.find_spec(f"{name}.{alias.name}") is None:
                    missing.append(f"{file.name}:{node.lineno} {name}.{alias.name}")
    assert not missing
