"""Czat z asystentem AI w rogu panelu (Claude przez oficjalne SDK `anthropic`).

Klucz API i model leżą w ustawieniach panelu (`ai_config`, klucz zaszyfrowany). Asystent dostaje narzędzia Deployry
z rejestru MCP — dokładnie te, do których zalogowany użytkownik ma uprawnienia — więc może sprawdzać węzły, aplikacje
i logi albo wdrażać, tak jak klient MCP. Narzędzia usuwające są wyłączone: to robi się w panelu, z potwierdzeniem.

Rozmowa trzyma się w pamięci panelu (per użytkownik, do restartu); bloki odpowiedzi wracają do API bez zmian,
także bloki myślenia, bo model ich wymaga w kolejnych turach.
"""

from __future__ import annotations

import json
import time
from typing import Any

from loguru import logger

from ..i18n import t

MODELS = ("claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5")
DEFAULT_MODEL = "claude-opus-5-5"
MAX_STEPS = 12  # wywołań narzędzi w jednej odpowiedzi
MAX_RESULT = 40_000  # znaków wyniku narzędzia (logi potrafią mieć megabajty)
MAX_HISTORY = 60  # wiadomości w rozmowie, starsze odpadają od początku (pełnymi turami)
BLOCKED = ("delete", "remove")  # narzędzia nieodwracalne — tylko w panelu

SYSTEM = """You are the assistant built into Deployra, a self-hosted panel that runs apps on the user's own servers (nodes) \
behind a gateway with HTTPS. You talk to the panel's operator inside the panel. Answer in the user's language (usually Polish).

Use the tools to look at the real state (nodes, apps, containers, logs, proxy hosts, jobs) instead of guessing. \
Before changing anything (deploy, update, container actions, writing files) say in one sentence what you are about to do. \
Deleting is not available to you — tell the user where in the panel to do it. Keep answers short and concrete; \
use plain text with short lists, and give exact names, ports and paths."""

_conversations: dict[int, list[dict[str, Any]]] = {}


def config(panel: Any) -> dict[str, Any]:
    return panel.db.setting("ai_config") or {}


def enabled(panel: Any) -> bool:
    return bool(config(panel).get("api_key"))


def save(panel: Any, api_key: str | None, model: str, clear_key: bool = False) -> None:
    conf = {**config(panel), "model": model if model in MODELS else DEFAULT_MODEL}
    if clear_key:
        conf.pop("api_key", None)
    elif api_key:
        conf["api_key"] = panel.sealer.seal(api_key.strip())
    panel.db.set_setting("ai_config", conf)


def history(user_id: int) -> list[dict[str, str]]:
    """Do wyświetlenia: tylko tekst użytkownika i asystenta (bez wyników narzędzi i myślenia)."""
    out = []
    for msg in _conversations.get(user_id, []):
        if msg["role"] == "user" and isinstance(msg["content"], str):
            out.append({"role": "user", "text": msg["content"]})
        elif msg["role"] == "assistant":
            text = "".join(b.get("text", "") for b in msg["content"] if b.get("type") == "text").strip()
            if text:
                out.append({"role": "assistant", "text": text})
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
    while cut < len(messages) and not (messages[cut]["role"] == "user" and isinstance(messages[cut]["content"], str)):
        cut += 1
    return messages[cut:]


async def _run_tool(panel: Any, user: dict[str, Any], name: str, args: dict[str, Any]) -> tuple[str, bool]:
    from .mcp_server import registry

    if any(word in name for word in BLOCKED):
        return t("ai.tool_blocked"), True
    result = await registry.call_tool(panel, user, name, args if isinstance(args, dict) else {})
    text = "".join(c.get("text", "") for c in result.get("content", []))
    if len(text) > MAX_RESULT:
        text = text[:MAX_RESULT] + f"\n… [{len(text) - MAX_RESULT} more characters cut]"
    return text, bool(result.get("isError"))


async def ask(panel: Any, user: dict[str, Any], text: str) -> dict[str, Any]:
    """Jedna wiadomość użytkownika → odpowiedź asystenta (z pętlą narzędzi). Zwraca {text, tools, error}."""
    import anthropic

    conf = config(panel)
    key = panel.sealer.unseal(conf.get("api_key"))
    if not key:
        return {"text": "", "tools": [], "error": t("ai.no_key")}
    model = conf.get("model") if conf.get("model") in MODELS else DEFAULT_MODEL
    messages = _conversations.setdefault(user["id"], [])
    messages.append({"role": "user", "content": text.strip()[:8000]})
    used: list[str] = []
    started = time.monotonic()
    client = anthropic.AsyncAnthropic(api_key=key)
    params: dict[str, Any] = {"model": model, "max_tokens": 16000, "system": SYSTEM, "tools": tools_for(user),
                              "output_config": {"effort": "medium"}}  # fmt: skip
    if model != "claude-haiku-5-5":  # odmowa klasyfikatora → ta sama prośba na modelu zapasowym (Haiku nie ma fallbacku)
        params.update(betas=["server-side-fallback-2026-07-01"], fallbacks="default")
    try:
        for _ in range(MAX_STEPS):
            response = await client.beta.messages.create(messages=list(_trim(messages)), **params)
            messages.append({"role": "assistant", "content": [b.model_dump(exclude_none=True) for b in response.content]})
            if response.stop_reason == "refusal":
                return {"text": t("ai.refused"), "tools": used, "error": None}
            if response.stop_reason != "tool_use":
                break
            results = []
            for block in response.content:
                if block.type != "tool_use":
                    continue
                used.append(block.name)
                output, is_error = await _run_tool(panel, user, block.name, block.input)
                results.append({"type": "tool_result", "tool_use_id": block.id, "content": output, "is_error": is_error})
            messages.append({"role": "user", "content": results})
        else:
            return {"text": t("ai.too_many_steps"), "tools": used, "error": None}
    except anthropic.AuthenticationError:
        _rollback(messages)
        return {"text": "", "tools": used, "error": t("ai.bad_key")}
    except anthropic.RateLimitError:
        _rollback(messages)
        return {"text": "", "tools": used, "error": t("ai.rate_limited")}
    except anthropic.APIStatusError as exc:
        _rollback(messages)
        return {"text": "", "tools": used, "error": t("ai.api_error", error=f"{exc.status_code}: {exc.message}")}
    except anthropic.APIConnectionError:
        _rollback(messages)
        return {"text": "", "tools": used, "error": t("ai.connection_error")}
    finally:
        await client.close()
    _conversations[user["id"]] = _trim(messages)
    answer = "".join(b.get("text", "") for b in messages[-1]["content"] if b.get("type") == "text").strip()
    logger.info(f"AI: {user.get('email')} · {model} · narzędzia: {json.dumps(used)} · {time.monotonic() - started:.1f} s")
    return {"text": answer or t("ai.empty"), "tools": used, "error": None}


def _rollback(messages: list[dict[str, Any]]) -> None:
    """Błąd w środku pętli: rozmowa wraca do stanu sprzed ostatniej wiadomości użytkownika (bez urwanych tool_use)."""
    while messages and not (messages[-1]["role"] == "user" and isinstance(messages[-1]["content"], str)):
        messages.pop()
    if messages:
        messages.pop()
