"""Asystent AI: okienko czatu w rogu panelu i ustawienia klucza API."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, Request

from ..context import Panel, get_panel
from ..deps import current_user, require
from ..i18n import t
from ..permissions import Permission
from ..services import ai_chat
from ..web import redirect, render, toast

router = APIRouter(dependencies=[Depends(current_user)])


@router.get("/settings/ai")
def settings_page(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_RISKY_SETTINGS))):
    conf = ai_chat.config(panel)
    providers = {name: {"label": p.label, "base_url": p.base_url, "default_model": p.default_model, "models": list(p.models),
                        "key_url": p.key_url, "key_required": p.key_required} for name, p in ai_chat.PROVIDERS.items()}  # fmt: skip
    return render(request, "settings/ai.html", title=t("ai.title"), tab="ai", has_key=bool(conf.get("api_key")), conf=conf,
                  model=ai_chat.model_of(conf), providers=providers, on=ai_chat.enabled(panel))  # fmt: skip


@router.post("/settings/ai")
def settings_save(request: Request, api_key: str = Form(""), model: str = Form(""), clear_key: str = Form(""), provider: str = Form(ai_chat.DEFAULT_PROVIDER),
                  base_url: str = Form(""), panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_RISKY_SETTINGS))):  # fmt: skip
    try:
        ai_chat.save(panel, api_key, model, clear_key=bool(clear_key), provider_name=provider, url=base_url)
    except ValueError as exc:
        return toast(str(exc), "err", status=400)
    return redirect(request, "/settings/ai", t("ai.saved"))


@router.get("/ai/messages")
def messages(request: Request, user: dict = Depends(current_user)):
    return render(request, "partials/ai_messages.html", items=ai_chat.history(user["id"]))


@router.post("/ai/chat")
async def chat(request: Request, message: str = Form(...), page: str = Form(""), panel: Panel = Depends(get_panel), user: dict = Depends(current_user)):
    if not message.strip():
        return render(request, "partials/ai_messages.html", items=[])
    result = await ai_chat.ask(panel, user, message, page=page)
    items = [{"role": "user", "text": message.strip()}]
    if result["error"]:
        items.append({"role": "error", "text": result["error"]})
    else:
        items.append({"role": "assistant", "text": result["text"], "tools": result["tools"]})
    return render(request, "partials/ai_messages.html", items=items)


@router.post("/ai/reset")
def reset(request: Request, user: dict = Depends(current_user)):
    ai_chat.reset(user["id"])
    return render(request, "partials/ai_messages.html", items=[])
