"""Włączanie i wyłączanie kontenerów aplikacji razem z jej stanem w panelu i monitorem."""

from __future__ import annotations

from typing import Any

from ..i18n import t
from . import deploy

ACTIONS = ("start", "stop", "restart", "kill", "pause", "unpause")


async def run(panel: Any, app: dict[str, Any], action: str) -> None:
    """Błędy węzła przechodzą do wołającego; stan w panelu zmienia się dopiero po udanej akcji."""
    from ..routes.docker import _p
    from . import alerts, sleep, uptime

    if action not in ACTIONS:
        raise ValueError(t("msg.bad_data"))
    spec, _ = deploy.load(panel, app)
    ep, client = spec.endpoint or "local", panel.node_client(panel.node(app["node_id"]))
    mine = uptime.app_containers(await client.get(_p("/api/containers", ep)), app)
    for cid in [c["id"] for c in mine] if mine else [f"app-{app['slug']}"]:
        await client.post(_p(f"/api/containers/{cid}/action/{action}", ep))

    await sleep.container_action(panel, app, action)
    monitor = uptime.monitor_for(panel, "app", app["id"])
    if action in ("start", "unpause"):
        panel.db.update("apps", app["id"], status="running")
        if monitor and monitor.get("status") == "paused":
            panel.db.update("monitors", monitor["id"], status="unknown")
    elif action in ("stop", "kill", "pause"):
        panel.db.update("apps", app["id"], status="paused" if action == "pause" else "stopped")
        if monitor:
            panel.db.update("monitors", monitor["id"], status="paused", last_message=t("uptime.msg.stopped"))
            active = alerts._active(panel).get(("monitor_down", "monitor", monitor["id"]))
            if active:
                await alerts.resolve(panel, active, t("uptime.msg.stopped"))
