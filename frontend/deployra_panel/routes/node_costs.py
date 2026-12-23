"""Koszty i transfer węzłów: podsumowanie, limity transferu, terminy opłat."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from ..context import Panel, get_panel
from ..deps import current_user, node_or_404, require
from ..i18n import t
from ..permissions import Permission
from ..services import node_costs
from ..web import redirect, render

router = APIRouter(dependencies=[Depends(current_user)])
MANAGE = Depends(require(Permission.ALLOW_MODIFY_DOCKERS))


@router.get("/nodes/costs")
def page(request: Request, panel: Panel = Depends(get_panel), user: dict = MANAGE):
    return render(request, "nodes/costs.html", title=t("costs.title"), modes=node_costs.MODES, periods=node_costs.PERIODS,
                  currencies=node_costs.CURRENCIES, **node_costs.overview(panel))  # fmt: skip


@router.post("/nodes/{node_id}/billing")
async def save(request: Request, node: dict = Depends(node_or_404), panel: Panel = Depends(get_panel), user: dict = MANAGE):
    await node_costs.save(panel, node, await request.form())
    return redirect(request, "/nodes/costs", t("costs.saved"))


@router.post("/nodes/{node_id}/billing/paid")
async def paid(request: Request, node: dict = Depends(node_or_404), panel: Panel = Depends(get_panel), user: dict = MANAGE):
    due = await node_costs.paid(panel, node)
    return redirect(request, "/nodes/costs", t("costs.paid", date=f"{due:%d.%m.%Y}"))
