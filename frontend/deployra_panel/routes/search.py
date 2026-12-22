"""Szybkie szukanie w całym panelu (Ctrl+K, a na telefonie dolny pasek)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from ..context import Panel, get_panel
from ..deps import current_user
from ..services import search
from ..web import render

router = APIRouter(dependencies=[Depends(current_user)])


@router.get("/search")
def results(request: Request, q: str = "", user: dict = Depends(current_user), panel: Panel = Depends(get_panel)):
    return render(request, "partials/search_results.html", groups=search.find(panel, user, q), q=q)
