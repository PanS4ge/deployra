"""Pomiary w formacie Prometheusa (`/api/v1/metrics`): to, co panel i tak zbiera co minutę, bez odpytywania węzłów."""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import datetime, timezone
from typing import Any

from .. import __version__
from . import resources

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
HOST = (("cpu", "cpu_percent", "gauge"), ("ram_used", "memory_used_bytes", "gauge"), ("ram_total", "memory_total_bytes", "gauge"),
        ("disk_used", "disk_used_bytes", "gauge"), ("disk_total", "disk_total_bytes", "gauge"), ("uptime", "uptime_seconds", "gauge"),
        ("wan_rx", "network_receive_bytes_total", "counter"), ("wan_tx", "network_transmit_bytes_total", "counter"))  # fmt: skip


class Page:
    """Zbiera próbki i oddaje je pogrupowane po nazwie, jak wymaga format."""

    def __init__(self) -> None:
        self.groups: dict[str, tuple[str, list[str]]] = {}

    def add(self, name: str, value: Any, kind: str = "gauge", /, **labels: Any) -> None:
        if value is None:
            return
        shown = ",".join(f'{key}="{_escape(text)}"' for key, text in labels.items())
        self.groups.setdefault(name, (kind, []))[1].append(f"deployra_{name}{{{shown}}} {float(value):.10g}")

    def text(self) -> str:
        return "".join(f"# TYPE deployra_{name} {kind}\n" + "\n".join(rows) + "\n" for name, (kind, rows) in self.groups.items())


def _escape(value: Any) -> str:
    return str("" if value is None else value).replace("\\", r"\\").replace('"', r"\"").replace("\n", r"\n")


def _stamp(value: str | None) -> float | None:
    try:
        moment = datetime.fromisoformat(value or "")
    except ValueError:
        return None
    return (moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)).timestamp()


def _nodes(panel: Any, page: Page, nodes: Iterable[dict[str, Any]]) -> None:
    for node in nodes:
        latest = resources.recent(node["id"])
        page.add("node_up", bool(latest), node=node["name"])
        host = latest.get("host") or {}
        for key, name, kind in HOST:
            page.add(f"node_{name}", host.get(key), kind, node=node["name"])
        page.add("node_load1", (host.get("load") or [None])[0], node=node["name"])


def _sites(panel: Any, page: Page) -> None:
    for row in panel.db.fetchall("SELECT m.name, m.kind, m.status, (SELECT c.latency_ms FROM monitor_checks c WHERE c.monitor_id = m.id ORDER BY c.ts DESC LIMIT 1) AS ms "
                                 "FROM monitors m WHERE m.enabled = 1 ORDER BY m.name"):  # fmt: skip
        if row["status"] in ("up", "down"):
            page.add("monitor_up", row["status"] == "up", monitor=row["name"], kind=row["kind"])
            page.add("monitor_latency_seconds", row["ms"] / 1000 if row["ms"] is not None else None, monitor=row["name"], kind=row["kind"])
    for row in panel.db.fetchall("SELECT * FROM certificates ORDER BY id"):
        page.add("certificate_expires_timestamp_seconds", _stamp(row.get("expires_at")), certificate=row.get("name") or ", ".join(row["domains"] or []))
    page.add("alerts_firing", panel.db.scalar("SELECT COUNT(*) FROM alerts WHERE resolved_at IS NULL"))
    backup = panel.db.setting("backup_config") or {}
    if backup.get("last_run"):
        page.add("panel_backup_ok", backup.get("last_status") == "ok")
        page.add("panel_backup_timestamp_seconds", _stamp(str(backup["last_run"])))


def text(panel: Any, app_ids: list[int] | None = None) -> str:
    page = Page()
    page.add("info", 1, version=__version__)
    nodes = {n["id"]: n for n in panel.db.fetchall("SELECT id, name, status FROM nodes WHERE status = 'paired' ORDER BY name")}
    if app_ids is None:
        _nodes(panel, page, nodes.values())
    copies = {row["app_id"]: row for row in panel.db.fetchall("SELECT * FROM volume_backups")}
    for app in panel.db.fetchall("SELECT * FROM apps ORDER BY name"):
        if app_ids is not None and app["id"] not in app_ids:
            continue
        labels = {"app": app["slug"], "node": (nodes.get(app["node_id"]) or {}).get("name")}
        page.add("app_running", app["status"] == "running", **labels)
        usage = resources.app_usage(app) or {}
        page.add("app_cpu_percent", usage.get("cpu"), **labels)
        page.add("app_memory_bytes", usage.get("mem"), **labels)
        copy = copies.get(app["id"]) or {}
        if copy.get("last_status") in ("ok", "error"):
            page.add("app_backup_ok", copy["last_status"] == "ok", **labels)
    if app_ids is None:
        _sites(panel, page)
    return page.text()


def dashboard() -> str:
    """Gotowy pulpit Grafany; leży w `static/grafana-deployra.json`, a test pilnuje, żeby plik się zgadzał."""
    panels: list[dict[str, Any]] = []

    def panel(title: str, expr: str, legend: str, x: int, y: int, width: int = 12, unit: str = "short", kind: str = "timeseries", height: int = 8, **extra: Any) -> None:
        source = {"type": "prometheus", "uid": "${DS_PROMETHEUS}"}
        panels.append({"id": len(panels) + 1, "type": kind, "title": title, "datasource": source, "gridPos": {"x": x, "y": y, "w": width, "h": height},
                       "targets": [{"refId": "A", "datasource": source, "expr": expr, "legendFormat": legend, **({"instant": True} if kind == "stat" else {})}],
                       "fieldConfig": {"defaults": {"unit": unit, **extra}, "overrides": []}})  # fmt: skip

    updown = {"mappings": [{"type": "value", "options": {"0": {"text": "DOWN", "color": "red"}, "1": {"text": "UP", "color": "green"}}}]}
    panel("Nodes", "deployra_node_up", "{{node}}", 0, 0, 12, kind="stat", height=5, **updown)
    panel("Alerts", "deployra_alerts_firing", "", 12, 0, 4, kind="stat", height=5)
    panel("Certificates", "deployra_certificate_expires_timestamp_seconds - time()", "{{certificate}}", 16, 0, 8, "s", "stat", 5)
    panel("Node CPU", "deployra_node_cpu_percent", "{{node}}", 0, 5, unit="percent", min=0)
    panel("Node memory", "100 * deployra_node_memory_used_bytes / deployra_node_memory_total_bytes", "{{node}}", 12, 5, unit="percent", min=0, max=100)
    panel("Node disk", "100 * deployra_node_disk_used_bytes / deployra_node_disk_total_bytes", "{{node}}", 0, 13, unit="percent", min=0, max=100)
    panel("Node network", "rate(deployra_node_network_receive_bytes_total[5m]) + rate(deployra_node_network_transmit_bytes_total[5m])", "{{node}}", 12, 13, unit="Bps", min=0)
    panel("App CPU", "topk(10, deployra_app_cpu_percent)", "{{app}}", 0, 21, unit="percent", min=0)
    panel("App memory", "topk(10, deployra_app_memory_bytes)", "{{app}}", 12, 21, unit="bytes", min=0)
    panel("Response time", "deployra_monitor_latency_seconds", "{{monitor}}", 0, 29, unit="s", min=0)
    panel("Monitors", "deployra_monitor_up", "{{monitor}}", 12, 29, kind="stat", **updown)
    return json.dumps({"__inputs": [{"name": "DS_PROMETHEUS", "label": "Prometheus", "type": "datasource", "pluginId": "prometheus", "pluginName": "Prometheus"}],
                       "title": "Deployra", "uid": "deployra", "schemaVersion": 39, "tags": ["deployra"], "refresh": "1m", "time": {"from": "now-24h", "to": "now"},
                       "panels": panels}, indent=1) + "\n"  # fmt: skip
