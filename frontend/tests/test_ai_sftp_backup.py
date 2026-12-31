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

    async def post(self, path, json=None, **kw):
        return {}

    async def delete(self, path, **kw):
        self.users = []
        return {}


def test_project_sftp_card(admin, monkeypatch):
    panel = admin.app.state.panel
    node_id = panel.db.insert("nodes", name="neptun", transport="direct", status="paired", api_url="http://neptun.example.com:40123",
                              proxy_address="135.181.211.5", secret=panel.sealer.seal(b"n" * 32))  # fmt: skip
    spec = AppSpec(slug="whytpy", source=AppSource(kind="runtime", runtime="php"), container_port=80)
    app_id = deploy.create_app_row(panel, "whytpy", node_id, spec, {})
    node = FakeNodeSftp()
    monkeypatch.setattr(Panel, "node_client", lambda self, n: node)
    card = admin.get(f"/apps/{app_id}/sftp").text
    assert "135.181.211.5" not in card  # adres pojawia się razem z kontem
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

    redis = panel.plugins.app_template("apps-catalog:redis")
    assert redis["kind"] == "compose" and "--requirepass" in redis["source"]["compose"]
    assert "${RANDOM}" not in redis["env"] and redis["env"].startswith("REDIS_PASSWORD=")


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


def _tunnel_app(panel: Panel, monkeypatch, gateway: str = "203.0.114.7") -> tuple[int, int, FakeNodeSftp, list]:
    """Aplikacja na węźle widocznym tylko przez WireGuard + bramka; zwraca też listę wysyłek do bramki."""
    from deployra_panel.services import proxy_state, sftp_access

    panel.db.insert("gateway", name="vps", role="hub", status="active", public_host=gateway, api_url="http://gw:2751",
                    secret=panel.sealer.seal(b"g" * 32), wg_enabled=1)  # fmt: skip
    node_id = panel.db.insert("nodes", name="dom", transport="direct", status="paired", api_url="http://10.8.0.32:2750",
                              proxy_address="10.8.0.32", secret=panel.sealer.seal(b"n" * 32))  # fmt: skip
    spec = AppSpec(slug="scout", source=AppSource(kind="runtime", runtime="node-script"), container_port=8080)
    app_id = deploy.create_app_row(panel, "scout", node_id, spec, {})
    node, pushes = FakeNodeSftp(), []

    async def push(p):
        pushes.append(proxy_state.build_state(p).streams)
        return {"status": "applied"}

    async def responds(host, port, timeout=4):
        return False

    async def free(gateway, port):
        return False

    monkeypatch.setattr(sftp_access, "port_busy", free)
    monkeypatch.setattr(panel.config, "sftp_port", 0)  # dowolny wolny port w testach
    monkeypatch.setattr(Panel, "node_client", lambda self, n: node)
    monkeypatch.setattr(proxy_state, "push", push)
    monkeypatch.setattr(sftp_access, "responds", responds)
    return app_id, node_id, node, pushes


def test_sftp_behind_wireguard_uses_shared_entry(admin, monkeypatch):
    panel = admin.app.state.panel
    app_id, node_id, node, pushes = _tunnel_app(panel, monkeypatch)
    assert "10.8.0.32" not in admin.get(f"/apps/{app_id}/sftp").text  # przed założeniem konta nie ma mylącego adresu
    created = admin.post(f"/apps/{app_id}/sftp").text
    assert "sftp://scout@203.0.114.7:22200/" in created and "10.8.0.32" not in created
    assert "22200/TCP" in created  # bramka nie odpowiada: podpowiedź o firewallu
    [stream] = pushes[-1]
    assert (stream.listen_port, stream.upstream_host, stream.upstream_port) == (22200, "127.0.0.1", panel.sftp_gate.port)
    assert "203.0.114.7" in admin.get(f"/nodes/{node_id}/sftp").text

    count = len(pushes)
    admin.post(f"/apps/{app_id}/sftp")  # nowe hasło nie rusza bramki
    assert len(pushes) == count

    admin.post(f"/apps/{app_id}/sftp/public", data={"port": 443})  # zarezerwowany: zostaje poprzedni
    assert len(pushes) == count and pushes[-1][0].listen_port == 22200
    admin.post(f"/apps/{app_id}/sftp/public", data={"port": 8022})
    assert [s.listen_port for s in pushes[-1]] == [8022]
    taken = admin.post("/proxy/streams/save", data={"listen_port": 8022, "upstream_host": "10.0.0.5", "upstream_port": 22, "tcp": "1"})
    assert taken.status_code == 400 and panel.db.all("streams") == []

    assert "/proxy/sftp-entry/off" in admin.get("/proxy/streams").text
    admin.post("/proxy/sftp-entry/off")
    assert pushes[-1] == [] and panel.sftp_gate is None


def test_sftp_rejected_by_gateway_keeps_password(admin, monkeypatch):
    from deployra_panel.services import proxy_state, sftp_access

    panel = admin.app.state.panel
    app_id, _, node, _ = _tunnel_app(panel, monkeypatch)
    node.users = [{"username": "scout", "slug": "scout", "password": True, "keys": 0}]
    assert f"/apps/{app_id}/sftp/public" in admin.get(f"/apps/{app_id}/sftp").text
    accepted = proxy_state.push

    async def rejected(p):
        return {"status": "rejected", "message": "port zajęty"}

    monkeypatch.setattr(proxy_state, "push", rejected)
    page = admin.post(f"/apps/{app_id}/sftp").text
    assert "port zajęty" in page and node.puts[-1][1]["password"] in page  # hasło nie ginie razem z błędem bramki
    assert sftp_access.entry_port(panel) is None
    monkeypatch.setattr(proxy_state, "push", accepted)
    assert "203.0.114.7" in admin.post(f"/apps/{app_id}/sftp/public").text


def test_sftp_refuses_port_used_on_gateway(admin, monkeypatch):
    from deployra_panel.services import sftp_access

    panel = admin.app.state.panel
    app_id, _, _, pushes = _tunnel_app(panel, monkeypatch)

    async def busy(gateway, port):
        return port == 8080

    monkeypatch.setattr(sftp_access, "port_busy", busy)
    admin.post(f"/apps/{app_id}/sftp/public", data={"port": 8080})
    assert pushes == [] and sftp_access.entry_port(panel) is None


def test_sftp_without_public_gateway(admin, monkeypatch):
    panel = admin.app.state.panel
    app_id, _, _, pushes = _tunnel_app(panel, monkeypatch, gateway="10.8.0.1")
    assert "10.8.0.32" in admin.post(f"/apps/{app_id}/sftp").text
    assert pushes == [] and panel.db.all("streams") == []


def test_sftp_responds_needs_ssh_banner():
    import asyncio

    from deployra_panel.services import sftp_access

    async def check(banner: bytes) -> bool:
        async def serve(reader, writer):
            writer.write(banner)
            writer.close()

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        async with server:
            return await sftp_access.responds("127.0.0.1", server.sockets[0].getsockname()[1])

    assert asyncio.run(check(b"SSH-2.0-Deployra\r\n")) is True
    assert asyncio.run(check(b"")) is False
