"""Pomiary dla Prometheusa i pulpit Grafany."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

import pytest

from deployra_common.schemas import AppSpec
from deployra_panel.db import now
from deployra_panel.services import deploy, metrics, resources, tokens

LINE = re.compile(r'^deployra_[a-z0-9_]+\{([a-z]+="(\\.|[^"\\])*"(,[a-z]+="(\\.|[^"\\])*")*)?\} -?[0-9.e+-]+$')


@pytest.fixture
def filled(admin, monkeypatch):
    panel = admin.app.state.panel
    monkeypatch.setattr(resources, "LATEST", {})
    ids = [panel.db.insert("nodes", name=name, transport="direct", status="paired", api_url=f"http://{i}:1", secret="x") for i, name in enumerate(('do"m', "zapas"))]
    apps = [deploy.create_app_row(panel, slug.title(), ids[0], AppSpec.model_validate({"slug": slug, "source": {"kind": "image", "image": "x"}, "container_port": 80}), {})
            for slug in ("blog", "sklep")]  # fmt: skip
    panel.db.execute("UPDATE apps SET status = 'running' WHERE id = ?", [apps[0]])
    host = {"cpu": 12.5, "ram_used": 1024, "ram_total": 4096, "disk_used": 5, "disk_total": 10, "load": [0.5, 1, 1], "wan_rx": 7_000_000_123, "uptime": 60}
    resources.LATEST[ids[0]] = {"ts": time.time(), "host": host, "apps": {"blog": {"cpu": 1.5, "mem": 2048}}, "containers": []}
    monitor = panel.db.insert("monitors", name="Strona", kind="url", enabled=1, status="up", created_at=now())
    panel.db.insert("monitor_checks", monitor_id=monitor, ts=time.time(), ok=1, latency_ms=250)
    panel.db.insert("certificates", name="example.com", domains=["example.com"], challenge="http", status="ok", expires_at="2027-01-01T00:00:00+00:00", created_at=now())
    return panel, apps


def ask(admin, panel, **kwargs):
    raw, _ = tokens.create_token(panel, "prom", 1, scopes=kwargs.pop("scopes", ["metrics"]), **kwargs)
    return admin.get("/api/v1/metrics", headers={"Authorization": f"Bearer {raw}"})


def test_metrics_page(admin, filled):
    panel, apps = filled
    got = ask(admin, panel)
    assert got.status_code == 200 and got.headers["content-type"].startswith("text/plain; version=0.0.4")
    rows = [line for line in got.text.splitlines() if not line.startswith("#")]
    assert all(LINE.match(row) for row in rows), [row for row in rows if not LINE.match(row)]
    for row in ('deployra_node_up{node="do\\"m"} 1', 'deployra_node_up{node="zapas"} 0', 'deployra_node_cpu_percent{node="do\\"m"} 12.5',
                'deployra_node_network_receive_bytes_total{node="do\\"m"} 7000000123', 'deployra_app_running{app="blog",node="do\\"m"} 1',
                'deployra_app_running{app="sklep",node="do\\"m"} 0', 'deployra_app_memory_bytes{app="blog",node="do\\"m"} 2048',
                'deployra_monitor_up{monitor="Strona",kind="url"} 1', 'deployra_monitor_latency_seconds{monitor="Strona",kind="url"} 0.25',
                'deployra_certificate_expires_timestamp_seconds{certificate="example.com"} 1798761600', "deployra_alerts_firing{} 0"):  # fmt: skip
        assert row in rows, (row, [r for r in rows if r.split("{")[0] == row.split("{")[0]])
    heads = [line.split()[2] for line in got.text.splitlines() if line.startswith("# TYPE")]
    assert len(heads) == len(set(heads))


def test_token_limits(admin, filled):
    panel, apps = filled
    assert ask(admin, panel, scopes=["read"]).status_code == 403 and admin.get("/api/v1/metrics").status_code == 401
    mine = ask(admin, panel, app_ids=[apps[1]]).text
    assert 'app="sklep"' in mine and 'app="blog"' not in mine and "node_cpu" not in mine and "monitor" not in mine


def test_dashboard_file_is_current(admin, filled):
    file = Path(metrics.__file__).parent.parent / "static" / "grafana-deployra.json"
    assert file.read_text(encoding="utf-8") == metrics.dashboard()
    known = {line.split()[2] for line in ask(admin, filled[0]).text.splitlines() if line.startswith("# TYPE")} | {"deployra_node_network_transmit_bytes_total"}
    used = {name for panel in json.loads(metrics.dashboard())["panels"] for name in re.findall(r"deployra_\w+", panel["targets"][0]["expr"])}
    assert used <= known, used - known
    page = admin.get("/settings/api").text
    assert "/static/grafana-deployra.json" in page and "metrics_path: /api/v1/metrics" in page and admin.get("/static/grafana-deployra.json").status_code == 200
