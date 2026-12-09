"""Asystent AI, SFTP projektu, kopia WireGuarda w kopii panelu, zmienne domeny w szablonach."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from deployra_common import wg
from deployra_common.schemas import AppSource, AppSpec
from deployra_panel.context import Panel
from deployra_panel.services import ai_chat, backup_storage, deploy


class Block(SimpleNamespace):
    def model_dump(self, exclude_none: bool = False) -> dict:
        return {k: v for k, v in vars(self).items() if not (exclude_none and v is None)}


class FakeClient:
    """Zamiast API: najpierw prośba o narzędzie, potem odpowiedź tekstem."""

    calls: list[dict] = []

    def __init__(self, api_key: str):
        assert api_key == "sk-ant-test"
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create))

    async def create(self, **params):
        FakeClient.calls.append(params)
        if len(FakeClient.calls) == 1:
            return SimpleNamespace(stop_reason="tool_use", content=[
                Block(type="thinking", thinking="", signature="sig"),
                Block(type="tool_use", id="tu_1", name="deployra_list_nodes", input={})])
        return SimpleNamespace(stop_reason="end_turn", content=[Block(type="text", text="Masz 0 węzłów.")])

    async def close(self):
        pass


def test_ai_settings_widget_and_chat_with_tools(admin, monkeypatch):
    import anthropic

    panel = admin.app.state.panel
    assert "ai-widget" not in admin.get("/").text  # bez klucza nie ma okienka
    assert admin.post("/settings/ai", data={"api_key": "sk-ant-test", "model": "claude-opus-5-5"}).status_code == 204
    conf = panel.db.setting("ai_config")
    assert conf["api_key"] != "sk-ant-test" and panel.sealer.unseal(conf["api_key"]) == "sk-ant-test"
    assert "ai-widget" in admin.get("/").text and "sk-ant-test" not in admin.get("/settings/ai").text

    FakeClient.calls = []
    monkeypatch.setattr(anthropic, "AsyncAnthropic", FakeClient)
    reply = admin.post("/ai/chat", data={"message": "ile mam węzłów?"})
    assert reply.status_code == 200 and "Masz 0 węzłów." in reply.text and "deployra_list_nodes" in reply.text
    first, second = FakeClient.calls
    names = {t["name"] for t in first["tools"]}
    assert "deployra_list_nodes" in names and not any("delete" in n for n in names)
    assert first["model"] == "claude-opus-5-5" and first["fallbacks"] == "default"
    tool_turn = second["messages"][-1]
    assert tool_turn["role"] == "user" and tool_turn["content"][0]["tool_use_id"] == "tu_1"
    assert second["messages"][-2]["content"][0]["type"] == "thinking"  # bloki myślenia wracają bez zmian
    history = admin.get("/ai/messages").text
    assert "ile mam węzłów?" in history and "Masz 0 węzłów." in history
    admin.post("/ai/reset")
    assert "Masz 0" not in admin.get("/ai/messages").text


def test_ai_errors_roll_back_conversation(panel: Panel, monkeypatch):
    import anthropic
    import httpx2

    ai_chat.save(panel, "sk-ant-test", "claude-haiku-5-5")

    class Broken(FakeClient):
        async def create(self, **params):
            assert "fallbacks" not in params  # Haiku nie ma fallbacku
            raise anthropic.APIConnectionError(request=httpx2.Request("POST", "https://api.anthropic.com/v1/messages"))

    monkeypatch.setattr(anthropic, "AsyncAnthropic", Broken)
    user = {"id": 99, "email": "x@example.com", "role": "admin", "permissions": 0}
    result = asyncio_run(ai_chat.ask(panel, user, "hej"))
    assert result["error"] and ai_chat.history(99) == []


def asyncio_run(coro):
    import asyncio

    return asyncio.run(coro)


class FakeNodeSftp:
    def __init__(self):
        self.users, self.puts = [], []

    async def get(self, path, **kw):
        return {"enabled": True, "port": 40334, "fingerprint": "x", "users": self.users}

    async def put(self, path, json=None, **kw):
        self.puts.append((path, json))
        self.users = [{"username": path.rsplit("/", 1)[1], "slug": json["slug"], "password": True, "keys": 0}]
        return {}

    async def delete(self, path, **kw):
        self.users = []
        return {}


def test_project_sftp_card(admin, monkeypatch):
    panel = admin.app.state.panel
    node_id = panel.db.insert("nodes", name="oliwia", transport="direct", status="paired", api_url="http://srv18.mikr.us:40323",
                              proxy_address="135.181.211.5", secret=panel.sealer.seal(b"n" * 32))  # fmt: skip
    spec = AppSpec(slug="whytpy", source=AppSource(kind="runtime", runtime="php"), container_port=80)
    app_id = deploy.create_app_row(panel, "whytpy", node_id, spec, {})
    node = FakeNodeSftp()
    monkeypatch.setattr(Panel, "node_client", lambda self, n: node)
    card = admin.get(f"/apps/{app_id}/sftp").text
    assert "135.181.211.5:40334" in card and "whytpy" in card
    created = admin.post(f"/apps/{app_id}/sftp").text
    path, body = node.puts[0]
    assert path == "/api/sftp/whytpy" and body["slug"] == "whytpy" and body["password"] in created
    assert "sftp://whytpy@135.181.211.5:40334/" in created
    detail = admin.get(f"/apps/{app_id}").text
    assert "/var/www/html" in detail and "sites/whytpy" in detail  # katalog plików widoczny jako montowanie


def test_backup_carries_wireguard_keys(panel: Panel):
    private, public = wg.genkey()
    sid = panel.db.insert("wg_servers", name="vpn", iface="wgsrv0", private_key=panel.sealer.seal(private), public_key=public, port=51820,
                          ipv4_cidr="10.8.0.0/24", nat=1, status="active", created_at="x")  # fmt: skip
    psk = wg.genpsk()
    panel.db.insert("wg_clients", server_id=sid, name="tel", ipv4="10.8.0.2", public_key=public, psk=panel.sealer.seal(psk), enabled=1, created_at="x")
    _, raw = backup_storage.create_backup_payload(panel, secrets_included=True)
    tables = json.loads(raw)["tables"]
    assert tables["wg_servers"][0]["private_key_plain"] == private and "private_key" not in tables["wg_servers"][0]
    assert tables["wg_clients"][0]["psk_plain"] == psk
    _, raw = backup_storage.create_backup_payload(panel, secrets_included=False)
    assert "private_key_plain" not in json.loads(raw)["tables"]["wg_servers"][0]


def test_template_domain_vars_and_catalog(panel: Panel):
    spec = AppSpec(slug="blog", source=AppSource(kind="image", image="ghost:5-alpine"), container_port=2368, domains=["blog.example.com"],
                   env={"url": "${APP_URL}", "host": "${APP_DOMAIN}", "other": "x"})  # fmt: skip
    deploy.fill_app_vars(spec)
    assert spec.env == {"url": "https://blog.example.com", "host": "blog.example.com", "other": "x"}

    plausible = panel.plugins.app_template("apps-catalog:plausible")
    assert plausible["kind"] == "compose" and "plausible_events_db" in plausible["source"]["compose"]
    assert "${RANDOM}" not in plausible["env"] and "BASE_URL=${APP_URL}" in plausible["env"]
    ghost = panel.plugins.app_template("apps-catalog:ghost")
    assert "database__client=sqlite3" in ghost["env"]


def test_openai_compatible_providers_with_tools(admin, monkeypatch):
    """Gemini (i każdy dostawca zgodny z OpenAI): pętla narzędzi przez /chat/completions, klucz w nagłówku Bearer."""
    import httpx

    panel = admin.app.state.panel
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append((str(request.url), request.headers.get("authorization"), body))
        if len(seen) == 1 and "generativelanguage" in str(request.url):
            assert body["tools"][0]["type"] == "function" and body["messages"][0]["role"] == "system"
            assert "[page: /apps/7]" in body["messages"][-1]["content"]
            return httpx.Response(200, json={"choices": [{"finish_reason": "tool_calls", "message": {"role": "assistant", "content": None,
                "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "deployra_list_nodes", "arguments": "{}"}}]}}]})  # fmt: skip
        if "generativelanguage" in str(request.url):
            assert body["messages"][-1]["role"] == "tool" and body["messages"][-1]["tool_call_id"] == "call_1"
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "Brak węzłów."}}]})

    monkeypatch.setattr(ai_chat, "_TRANSPORT", httpx.MockTransport(handler))
    assert admin.post("/settings/ai", data={"provider": "gemini", "api_key": "AIza-test", "model": ""}).status_code == 204
    conf = ai_chat.config(panel)
    assert conf["provider"] == "gemini" and conf["model"] == "gemini-2.5-flash" and ai_chat.enabled(panel)
    assert "Gemini" in admin.get("/settings/ai").text and "AIza-test" not in admin.get("/settings/ai").text

    reply = admin.post("/ai/chat", data={"message": "jakie mam węzły?", "page": "/apps/7"}).text
    assert "Brak węzłów." in reply and "deployra_list_nodes" in reply
    url, auth, _ = seen[0]
    assert url == "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions" and auth == "Bearer AIza-test"
    assert "jakie mam węzły?" in admin.get("/ai/messages").text and "[page:" not in admin.get("/ai/messages").text

    # Ollama: bez klucza, własny adres; zmiana dostawcy zaczyna nową rozmowę
    assert admin.post("/settings/ai", data={"provider": "ollama", "base_url": "http://ollama:11434/v1", "model": "qwen2.5"}).status_code == 204
    assert ai_chat.enabled(panel) and not ai_chat.config(panel).get("api_key")
    seen.clear()
    admin.post("/ai/chat", data={"message": "hej"})
    assert seen[0][0] == "http://ollama:11434/v1/chat/completions" and seen[0][1] is None and seen[0][2]["model"] == "qwen2.5"
    assert "jakie mam węzły?" not in admin.get("/ai/messages").text

    assert admin.post("/settings/ai", data={"provider": "custom", "base_url": ""}).status_code == 400
    assert admin.post("/settings/ai", data={"provider": "openai", "model": "gpt 4; rm"}).status_code == 400


def test_openai_compatible_errors(panel: Panel, monkeypatch):
    import httpx

    ai_chat.save(panel, "sk-test", "gpt-4.1", provider_name="openai")
    monkeypatch.setattr(ai_chat, "_TRANSPORT", httpx.MockTransport(lambda r: httpx.Response(401, json={"error": {"message": "bad key"}})))
    user = {"id": 77, "email": "x@example.com", "role": "admin", "permissions": 0}
    result = asyncio_run(ai_chat.ask(panel, user, "hej"))
    assert result["error"] == ai_chat.t("ai.bad_key") and ai_chat.history(77) == []
    monkeypatch.setattr(ai_chat, "_TRANSPORT", httpx.MockTransport(lambda r: httpx.Response(500, json={"error": {"message": "boom"}})))
    assert "boom" in asyncio_run(ai_chat.ask(panel, user, "hej"))["error"]
