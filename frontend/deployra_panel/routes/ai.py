"""Asystent AI: okienko czatu w rogu panelu i ustawienia klucza API."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, Request

from ..context import Panel, get_panel
from ..deps import current_user, require
from ..i18n import t
from ..permissions import Permission
from ..services import ai_chat
from ..web import redirect, render

router = APIRouter(dependencies=[Depends(current_user)])


@router.get("/settings/ai")
def settings_page(request: Request, panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_RISKY_SETTINGS))):
    conf = ai_chat.config(panel)
    return render(request, "settings/ai.html", title=t("ai.title"), tab="ai", has_key=bool(conf.get("api_key")),
                  model=conf.get("model") or ai_chat.DEFAULT_MODEL, models=ai_chat.MODELS)  # fmt: skip


@router.post("/settings/ai")
def settings_save(request: Request, api_key: str = Form(""), model: str = Form(ai_chat.DEFAULT_MODEL), clear_key: str = Form(""),
                  panel: Panel = Depends(get_panel), user: dict = Depends(require(Permission.ALLOW_RISKY_SETTINGS))):  # fmt: skip
    ai_chat.save(panel, api_key, model, clear_key=bool(clear_key))
    return redirect(request, "/settings/ai", t("ai.saved"))


@router.get("/ai/messages")
def messages(request: Request, user: dict = Depends(current_user)):
    return render(request, "partials/ai_messages.html", items=ai_chat.history(user["id"]))


@router.post("/ai/chat")
async def chat(request: Request, message: str = Form(...), panel: Panel = Depends(get_panel), user: dict = Depends(current_user)):
    if not message.strip():
        return render(request, "partials/ai_messages.html", items=[])
    result = await ai_chat.ask(panel, user, message)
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
