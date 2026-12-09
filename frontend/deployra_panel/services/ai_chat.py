"""Czat z asystentem AI w rogu panelu — Claude, ChatGPT, Gemini i inni dostawcy.

Dostawca, klucz API (zaszyfrowany) i model leżą w ustawieniach panelu (`ai_config`). Asystent dostaje narzędzia Deployry
z rejestru MCP — dokładnie te, do których zalogowany użytkownik ma uprawnienia — więc może sprawdzać węzły, aplikacje
i logi albo wdrażać, tak jak klient MCP. Narzędzia usuwające są wyłączone: to robi się w panelu, z potwierdzeniem.

Claude idzie przez oficjalne SDK `anthropic` (bloki odpowiedzi wracają do API bez zmian, także bloki myślenia).
Pozostali dostawcy mówią protokołem OpenAI Chat Completions (OpenAI, Gemini, OpenRouter, Mistral, Groq, DeepSeek, xAI,
Ollama i każdy zgodny serwer pod własnym adresem) — jedna pętla narzędzi na httpx. Rozmowa trzyma się w pamięci panelu
(per użytkownik, do restartu) w formacie dostawcy; zmiana dostawcy zaczyna nową rozmowę.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import Any

import httpx
from loguru import logger

from ..i18n import t


@dataclass(frozen=True)
class Provider:
    label: str
    base_url: str | None  # None = SDK Anthropic
    default_model: str
    models: tuple[str, ...]
    key_url: str | None
    key_required: bool = True


PROVIDERS: dict[str, Provider] = {
    "anthropic": Provider("Claude (Anthropic)", None, "claude-opus-5-5", ("claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"),
                          "https://console.anthropic.com/settings/keys"),
    "openai": Provider("ChatGPT (OpenAI)", "https://api.openai.com/v1", "gpt-4.1", ("gpt-4.1", "gpt-4.1-mini", "gpt-4o", "o4-mini"),
                       "https://platform.openai.com/api-keys"),
    "gemini": Provider("Gemini (Google)", "https://generativelanguage.googleapis.com/v1beta/openai", "gemini-2.5-flash",
                       ("gemini-2.5-pro", "gemini-2.5-flash", "gemini-2.5-flash-lite"), "https://aistudio.google.com/apikey"),
    "openrouter": Provider("OpenRouter", "https://openrouter.ai/api/v1", "openrouter/auto",
                           ("openrouter/auto", "anthropic/claude-sonnet-5.5", "openai/gpt-4.1", "google/gemini-2.5-pro"), "https://openrouter.ai/keys"),
    "mistral": Provider("Mistral", "https://api.mistral.ai/v1", "mistral-large-latest", ("mistral-large-latest", "mistral-small-latest"),
                        "https://console.mistral.ai/api-keys"),
    "groq": Provider("Groq", "https://api.groq.com/openai/v1", "llama-3.3-70b-versatile", ("llama-3.3-70b-versatile",), "https://console.groq.com/keys"),
    "deepseek": Provider("DeepSeek", "https://api.deepseek.com/v1", "deepseek-chat", ("deepseek-chat", "deepseek-reasoner"),
                         "https://platform.deepseek.com/api_keys"),
    "xai": Provider("Grok (xAI)", "https://api.x.ai/v1", "grok-3", ("grok-3", "grok-3-mini"), "https://console.x.ai"),
    "ollama": Provider("Ollama", "http://localhost:11434/v1", "llama3.1", ("llama3.1", "qwen2.5", "mistral-nemo"), None, key_required=False),
    "custom": Provider("OpenAI-compatible", "", "", (), None, key_required=False),
}  # fmt: skip
DEFAULT_PROVIDER = "anthropic"
MODEL_RE = re.compile(r"^[\w.:/@+-]{1,120}$")
MAX_STEPS = 12  # wywołań narzędzi w jednej odpowiedzi
MAX_RESULT = 40_000  # znaków wyniku narzędzia (logi potrafią mieć megabajty)
MAX_HISTORY = 60  # wiadomości w rozmowie, starsze odpadają od początku (pełnymi turami)
BLOCKED = ("delete", "remove")  # narzędzia nieodwracalne — tylko w panelu
TIMEOUT = 180.0

SYSTEM = """You are the assistant built into Deployra, a self-hosted panel that runs apps on the user's own servers (nodes) \
behind a gateway with HTTPS. You talk to the panel's operator inside the panel. Answer in the user's language (usually Polish).

Use the tools to look at the real state (nodes, apps, containers, logs, proxy hosts, jobs) instead of guessing. \
Before changing anything (deploy, update, container actions, writing files) say in one sentence what you are about to do. \
Deleting is not available to you — tell the user where in the panel to do it. Keep answers short and concrete; \
use plain text with short lists, and give exact names, ports and paths."""

# user_id → {"provider": ..., "messages": [...] w formacie dostawcy}
_conversations: dict[int, dict[str, Any]] = {}


class ChatError(Exception):
    """Błąd do pokazania w okienku (już przetłumaczony)."""


def config(panel: Any) -> dict[str, Any]:
    conf = dict(panel.db.setting("ai_config") or {})
    if conf.get("provider") not in PROVIDERS:
        conf["provider"] = DEFAULT_PROVIDER
    return conf


def provider(conf: dict[str, Any]) -> Provider:
    return PROVIDERS[conf["provider"]]


def model_of(conf: dict[str, Any]) -> str:
    model = str(conf.get("model") or "")
    return model if MODEL_RE.match(model) else provider(conf).default_model


def base_url(conf: dict[str, Any]) -> str:
    return (conf.get("base_url") or provider(conf).base_url or "").rstrip("/")


def enabled(panel: Any) -> bool:
    conf = config(panel)
    if conf["provider"] == "custom" and not conf.get("base_url"):
        return False
    return bool(conf.get("api_key")) or not provider(conf).key_required


def save(panel: Any, api_key: str | None, model: str, clear_key: bool = False, provider_name: str = DEFAULT_PROVIDER, url: str = "") -> None:
    if provider_name not in PROVIDERS:
        raise ValueError(t("ai.bad_provider"))
    model = model.strip()
    if model and not MODEL_RE.match(model):
        raise ValueError(t("ai.bad_model"))
    url = url.strip().rstrip("/")
    if url and not re.match(r"^https?://[\w.\-\[\]:]+(/[\w.\-/]*)?$", url):
        raise ValueError(t("ai.bad_url"))
    if provider_name == "custom" and not url:
        raise ValueError(t("ai.url_required"))
    old = config(panel)
    conf = {"provider": provider_name, "model": model or PROVIDERS[provider_name].default_model, "base_url": url or None,
            "api_key": old.get("api_key") if old.get("provider") == provider_name else None}  # fmt: skip
    if clear_key:
        conf["api_key"] = None
    elif api_key and api_key.strip():
        conf["api_key"] = panel.sealer.seal(api_key.strip())
    panel.db.set_setting("ai_config", conf)


# --- rozmowa ----------------------------------------------------------------------------------


def _is_user_text(msg: dict[str, Any]) -> bool:
    return msg["role"] == "user" and isinstance(msg.get("content"), str)


def history(user_id: int) -> list[dict[str, str]]:
    """Do wyświetlenia: tylko tekst użytkownika i asystenta (bez wyników narzędzi i myślenia)."""
    out = []
    for msg in (_conversations.get(user_id) or {}).get("messages", []):
        if _is_user_text(msg):
            out.append({"role": "user", "text": msg["content"].split("\n\n[page: ", 1)[0]})
        elif msg["role"] == "assistant":
            content = msg.get("content")
            text = content if isinstance(content, str) else "".join(b.get("text", "") for b in content or [] if b.get("type") == "text")
            if (text or "").strip():
                out.append({"role": "assistant", "text": text.strip()})
    return out


def reset(user_id: int) -> None:
    _conversations.pop(user_id, None)


def tools_for(user: dict[str, Any]) -> list[dict[str, Any]]:
    from .mcp_server import registry

    return [{"name": tool["name"], "description": tool["description"][:1024], "input_schema": tool["inputSchema"]}
            for tool in registry.list_tools(user) if not any(word in tool["name"] for word in BLOCKED)]  # fmt: skip


def _trim(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Ucina najstarsze tury, zaczynając zawsze od wiadomości użytkownika z tekstem (nie od wyniku narzędzia)."""
    if len(messages) <= MAX_HISTORY:
        return messages
    cut = len(messages) - MAX_HISTORY
    while cut < len(messages) and not _is_user_text(messages[cut]):
        cut += 1
    return messages[cut:]


def _rollback(messages: list[dict[str, Any]]) -> None:
    """Błąd w środku pętli: rozmowa wraca do stanu sprzed ostatniej wiadomości użytkownika (bez urwanych wywołań narzędzi)."""
    while messages and not _is_user_text(messages[-1]):
        messages.pop()
    if messages:
        messages.pop()


async def _run_tool(panel: Any, user: dict[str, Any], name: str, args: Any) -> tuple[str, bool]:
    from .mcp_server import registry

    if any(word in name for word in BLOCKED):
        return t("ai.tool_blocked"), True
    result = await registry.call_tool(panel, user, name, args if isinstance(args, dict) else {})
    text = "".join(c.get("text", "") for c in result.get("content", []))
    if len(text) > MAX_RESULT:
        text = text[:MAX_RESULT] + f"\n… [{len(text) - MAX_RESULT} more characters cut]"
    return text, bool(result.get("isError"))


async def ask(panel: Any, user: dict[str, Any], text: str, page: str = "") -> dict[str, Any]:
    """Jedna wiadomość użytkownika → odpowiedź asystenta (z pętlą narzędzi). Zwraca {text, tools, error}."""
    conf = config(panel)
    if not enabled(panel):
        return {"text": "", "tools": [], "error": t("ai.no_key")}
    state = _conversations.get(user["id"])
    if not state or state.get("provider") != conf["provider"]:
        state = _conversations[user["id"]] = {"provider": conf["provider"], "messages": []}
    messages = state["messages"]
    content = text.strip()[:8000]
    if page and re.match(r"^/[\w\-./?=&%]{0,200}$", page):
        content += f"\n\n[page: {page}]"  # na jakiej stronie panelu jest użytkownik — „to”, „ta aplikacja”
    messages.append({"role": "user", "content": content})
    used: list[str] = []
    started = time.monotonic()
    model = model_of(conf)
    try:
        if provider(conf).base_url is None:
            outcome = await _ask_anthropic(panel, user, conf, model, messages, used)
        else:
            outcome = await _ask_openai(panel, user, conf, model, messages, used)
    except ChatError as exc:
        _rollback(messages)
        return {"text": "", "tools": used, "error": str(exc)}
    state["messages"] = _trim(messages)
    logger.info(f"AI: {user.get('email')} · {conf['provider']}/{model} · narzędzia: {json.dumps(used)} · {time.monotonic() - started:.1f} s")
    return {"text": outcome or t("ai.empty"), "tools": used, "error": None}


# --- Claude (SDK anthropic) ---------------------------------------------------------------------


async def _ask_anthropic(panel: Any, user: dict, conf: dict, model: str, messages: list[dict], used: list[str]) -> str:
    import anthropic

    client = anthropic.AsyncAnthropic(api_key=panel.sealer.unseal(conf.get("api_key")))
    params: dict[str, Any] = {"model": model, "max_tokens": 16000, "system": SYSTEM, "tools": tools_for(user)}
    if model.startswith(("claude-opus-5", "claude-sonnet-5")):
        params["output_config"] = {"effort": "medium"}
        # odmowa klasyfikatora → ta sama prośba na modelu zapasowym (Haiku nie ma fallbacku)
        params.update(betas=["server-side-fallback-2026-07-01"], fallbacks="default")
    try:
        for _ in range(MAX_STEPS):
            response = await client.beta.messages.create(messages=list(_trim(messages)), **params)
            messages.append({"role": "assistant", "content": [b.model_dump(exclude_none=True) for b in response.content]})
            if response.stop_reason == "refusal":
                return t("ai.refused")
            if response.stop_reason != "tool_use":
                return "".join(b.get("text", "") for b in messages[-1]["content"] if b.get("type") == "text").strip()
            results = []
            for block in response.content:
                if block.type != "tool_use":
                    continue
                used.append(block.name)
                output, is_error = await _run_tool(panel, user, block.name, block.input)
                results.append({"type": "tool_result", "tool_use_id": block.id, "content": output, "is_error": is_error})
            messages.append({"role": "user", "content": results})
        return t("ai.too_many_steps")
    except anthropic.AuthenticationError:
        raise ChatError(t("ai.bad_key")) from None
    except anthropic.RateLimitError:
        raise ChatError(t("ai.rate_limited")) from None
    except anthropic.APIStatusError as exc:
        raise ChatError(t("ai.api_error", error=f"{exc.status_code}: {exc.message}")) from None
    except anthropic.APIConnectionError:
        raise ChatError(t("ai.connection_error")) from None
    finally:
        await client.close()


# --- OpenAI Chat Completions (OpenAI, Gemini, OpenRouter, Mistral, Groq, DeepSeek, xAI, Ollama…) ------


def _openai_tools(user: dict) -> list[dict[str, Any]]:
    return [{"type": "function", "function": {"name": tool["name"], "description": tool["description"], "parameters": tool["input_schema"]}}
            for tool in tools_for(user)]  # fmt: skip


def _api_error(response: httpx.Response) -> str:
    try:
        data = response.json()
        body = data[0] if isinstance(data, list) and data else data
        detail = (body.get("error") or {}).get("message") if isinstance(body.get("error"), dict) else body.get("error") or body.get("message")
    except (ValueError, AttributeError):
        detail = None
    return f"{response.status_code}: {(detail or response.text or response.reason_phrase)[:300]}"


async def _ask_openai(panel: Any, user: dict, conf: dict, model: str, messages: list[dict], used: list[str],
                      transport: httpx.AsyncBaseTransport | None = None) -> str:  # fmt: skip
    url = base_url(conf)
    if not url:
        raise ChatError(t("ai.url_required"))
    key = panel.sealer.unseal(conf.get("api_key")) if conf.get("api_key") else None
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    if conf["provider"] == "openrouter":
        headers.update({"X-Title": "Deployra"})
    tools = _openai_tools(user)
    async with httpx.AsyncClient(timeout=TIMEOUT, headers=headers, transport=transport or _TRANSPORT) as client:
        for _ in range(MAX_STEPS):
            body = {"model": model, "messages": [{"role": "system", "content": SYSTEM}, *_trim(messages)]}
            if tools:
                body.update(tools=tools, tool_choice="auto")
            try:
                response = await client.post(f"{url}/chat/completions", json=body)
            except httpx.HTTPError:
                raise ChatError(t("ai.connection_error")) from None
            if response.status_code in (401, 403):
                raise ChatError(t("ai.bad_key"))
            if response.status_code == 429:
                raise ChatError(t("ai.rate_limited"))
            if response.status_code >= 400:
                raise ChatError(t("ai.api_error", error=_api_error(response)))
            try:
                choice = response.json()["choices"][0]
                message = choice["message"]
            except (ValueError, KeyError, IndexError, TypeError):
                raise ChatError(t("ai.api_error", error=response.text[:300])) from None
            calls = message.get("tool_calls") or []
            reply = {"role": "assistant", "content": message.get("content") or ""}
            if calls:
                reply["tool_calls"] = calls
            messages.append(reply)
            if not calls:
                if choice.get("finish_reason") == "content_filter":
                    return t("ai.refused")
                return (message.get("content") or "").strip()
            for call in calls:
                fn = call.get("function") or {}
                name = fn.get("name") or ""
                used.append(name)
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except ValueError:
                    output, is_error = "Invalid JSON in tool arguments — send a valid JSON object.", True
                else:
                    output, is_error = await _run_tool(panel, user, name, args)
                messages.append({"role": "tool", "tool_call_id": call.get("id") or name, "content": ("ERROR: " if is_error else "") + output})
        return t("ai.too_many_steps")


_TRANSPORT: httpx.AsyncBaseTransport | None = None  # testy podstawiają MockTransport
