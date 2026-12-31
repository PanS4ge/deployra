"""Kopie i aktualizacje zwykłych stacków oraz próba odtworzenia kopii."""

from __future__ import annotations

import contextlib
from datetime import datetime
from pathlib import Path

import pytest
from test_app_updates import OLD, Hub
from test_stack_git import finished, waited

from deployra_common.client import RemoteError
from deployra_common.jobs import JobFailed
from deployra_panel.context import Panel
from deployra_panel.services import app_updates, deploy, stack_git, stack_rows, stack_updates, volume_backups
from deployra_common.schemas import AppSpec

FILE = "services:\n  web:\n    image: grafana/grafana:11.2.0  # wykresy\n  php:\n    image: 'php:8.3-apache'\n"


class Node:
    """Węzeł, który pamięta, o co prosił panel."""

    def __init__(self):
        self.sent, self.fail, self.uploaded = [], {}, None
        self.stack = {"name": "sklep", "compose": FILE, "env": {"HASLO": "x"}, "git": None}
        self.containers = [{"name": f"sklep-{n}-1", "app": None, "stack": s, "image": i, "digests": [OLD], "base": False, "state": "running"}
                           for n, i, s in (("web", "grafana/grafana:11.2.0", "sklep"), ("php", "php:8.3-apache", "sklep"), ("panel", "php:8.3-apache", "deployra"))]

    async def get(self, path, **_):
        bare = path.split("?")[0]
        if bare == "/api/images/digests":
            return {"endpoints": [{"id": "local", "name": "Host", "error": None, "containers": self.containers}]}
        if bare == "/api/stacks":
            return [{"name": "sklep", "managed": True, "containers": [], "running": 1, "profiles": [], "active": []}, {"name": "deployra", "managed": False, "containers": [], "running": 1, "profiles": [], "active": []}]
        if bare.endswith("/data"):
            return {"volumes": ["sklep_dane"], "folders": ["/srv/zdjecia"]}
        if bare == "/api/stacks/sklep":
            return self.stack
        if bare.startswith("/api/stacks/"):
            raise RemoteError(404, "nie ma")
        return {"files": [], "more": False}

    async def _start(self, method, path, body):
        self.sent.append((method, path, body))
        return {"job": {"id": path}}

    async def post(self, path, json=None, **_):
        return await self._start("POST", path, json)

    async def put(self, path, json=None, **_):
        return await self._start("PUT", path, json)

    async def delete(self, path, **_):
        self.sent.append(("DELETE", path, None))

    @contextlib.asynccontextmanager
    async def stream(self, method, path, **_):
        class Response:
            async def aiter_bytes(inner, size):
                yield b"PACZKA" * 100

        yield Response()

    async def upload_file(self, path, file_path, **_):
        self.uploaded = Path(file_path).read_bytes()
        return {"transfer": "t-up"}


@pytest.fixture
def node(admin, monkeypatch, tmp_path):
    panel, fake = admin.app.state.panel, Node()
    fake.id = panel.db.insert("nodes", name="dom", transport="direct", status="paired", api_url="http://n:2750", secret=panel.sealer.seal(b"n" * 32), info={"version": "6.0.0"})
    fake.url, fake.panel, fake.store = f"/nodes/{fake.id}/stacks", panel, tmp_path / "store"
    monkeypatch.setattr(Panel, "node_client", lambda self, n: fake)
    panel.db.set_setting("backup_config", {"target": "local", "local_path": str(fake.store)})

    async def follow(client, job_id, job, prefix=""):
        for part, error in fake.fail.items():
            if part in job_id:
                raise JobFailed(error)
        if "/export" in job_id:
            return {"result": {"transfer": "t1"}}
        return {"result": {"files": 7, "size": 2048, "parts": 2, "slug": "sklep"}}

    monkeypatch.setattr("deployra_panel.services.relay.follow_remote_job", follow)
    return fake


def schedule(node):
    row = stack_rows.find(node.panel, node.id, "local", "sklep")
    return volume_backups.schedule_for(node.panel, -row["id"]) if row else None


# --- kopie ------------------------------------------------------------------------------------------


def test_stack_backup_restore_and_test(admin, node):
    card = admin.get(f"{node.url}/sklep/backups").text
    assert "sklep_dane" in card and 'value="/srv/zdjecia"' in card and schedule(node) is None
    form = {"cron": "0 4 * * *", "retention": "2", "enabled": "1", "stop_app": "1", "folders": ["/srv/zdjecia", "/etc"]}
    assert admin.post(f"{node.url}/sklep/backups", data=form).status_code == 200
    sched = schedule(node)
    assert sched["folders"] == ["/srv/zdjecia"] and sched["verify"] == 0  # /etc nikt nie proponował
    assert finished(admin, admin.post(f"{node.url}/sklep/backups/run")) == "ok"
    assert node.sent[0] == ("POST", "/api/stacks/sklep/export?ep=local", {"stop": True, "folders": ["/srv/zdjecia"]})
    files = list(node.store.rglob("*.dvb"))
    assert len(files) == 1 and files[0].parent.name.startswith("sklep-") and b"PACZKA" not in files[0].read_bytes()

    node.sent.clear()
    assert finished(admin, admin.post(f"{node.url}/sklep/backups/test", data={"name": files[0].name})) == "ok"
    assert node.sent[-1][1] == "/api/transfers/t-up/verify" and node.uploaded == b"PACZKA" * 100
    assert schedule(node)["test_status"] == "ok" and "7" in schedule(node)["test_message"]
    assert files[0].name in admin.get(f"{node.url}/sklep/backups").text

    node.sent.clear()
    assert finished(admin, admin.post(f"{node.url}/sklep/backups/restore", data={"name": files[0].name})) == "ok"
    assert [s[1] for s in node.sent] == ["/api/stacks/sklep/import?ep=local"]
    for action in ("restore", "test"):
        assert admin.post(f"{node.url}/sklep/backups/{action}", data={"name": "v99_20260101-000000.dvb"}).status_code == 400


def test_weekly_check_and_alert(admin, node):
    admin.post(f"{node.url}/sklep/backups", data={"cron": "0 4 * * *", "enabled": "1", "verify": "1"})
    sid = schedule(node)["id"]
    finished(admin, admin.post(f"{node.url}/sklep/backups/run"))
    assert waited(admin, volume_backups.TESTING[sid].id) == "ok"  # pierwsza kopia od razu przechodzi próbę
    first = volume_backups.TESTING[sid]
    finished(admin, admin.post(f"{node.url}/sklep/backups/run"))
    assert volume_backups.TESTING[sid] is first  # następna próba dopiero za tydzień
    node.panel.db.update("volume_backups", sid, test_at=1)
    node.fail = {"/verify": "plik uszkodzony"}
    finished(admin, admin.post(f"{node.url}/sklep/backups/run"))
    assert waited(admin, volume_backups.TESTING[sid].id) == "error"
    assert schedule(node)["test_status"] == "error" and "uszkodzony" in admin.get(f"{node.url}/sklep/backups").text


def test_backup_errors(admin, node):
    assert admin.post(f"{node.url}/nieznany/backups", data={"cron": "0 4 * * *"}).status_code >= 400
    assert stack_rows.find(node.panel, node.id, "local", "nieznany") is None
    assert admin.post(f"{node.url}/sklep/backups", data={"cron": "zły"}).status_code == 400
    assert admin.post(f"{node.url}/sklep/backups/run").status_code == 400 and admin.get(f"{node.url}/sklep/backups?ep=ct-101").status_code == 409
    admin.post(f"{node.url}/sklep/backups", data={"cron": "0 4 * * *", "enabled": "1"})
    node.fail = {"/export": "brak miejsca"}
    assert finished(admin, admin.post(f"{node.url}/sklep/backups/run")) == "error" and schedule(node)["last_error"] == "brak miejsca"
    node.panel.db.update("nodes", node.id, info={"version": "5.4.0"})
    assert admin.get(f"{node.url}/sklep/backups").status_code == 409 and "stack-backups from:body" not in admin.get(f"{node.url}/sklep").text


def test_interrupted_backup_does_not_block_the_schedule(admin, node):
    admin.post(f"{node.url}/sklep/backups", data={"cron": "* * * * *", "enabled": "1"})
    sid = schedule(node)["id"]
    node.panel.db.update("volume_backups", sid, last_status="running")  # panel padł w trakcie kopii
    volume_backups.LAST_FIRED.pop(sid, None)
    assert admin.portal.call(volume_backups.tick, node.panel, datetime(2026, 12, 31, 5, 0)) == [sid]
    assert waited(admin, volume_backups.RUNNING[sid].id) == "ok"
    node.panel.db.execute("DELETE FROM stacks WHERE name = 'sklep'")
    assert admin.portal.call(volume_backups.tick, node.panel, datetime(2026, 12, 31, 5, 1)) == []


def test_app_backup_buttons(admin, node):
    app_id = deploy.create_app_row(node.panel, "Chmura", node.id, AppSpec.model_validate({"slug": "chmura", "source": {"kind": "image", "image": "x"}, "container_port": 80}), {})
    admin.post(f"/apps/{app_id}/volume-backups", data={"cron": "0 3 * * *", "enabled": "1"})
    assert finished(admin, admin.post(f"/apps/{app_id}/volume-backups/run")) == "ok"
    name = next(node.store.rglob("*.dvb")).name
    assert finished(admin, admin.post(f"/apps/{app_id}/volume-backups/test", data={"name": name})) == "ok"
    assert name in admin.get(f"/apps/{app_id}/volume-backups").text and node.sent[-1][1] == "/api/transfers/t-up/verify"


# --- aktualizacje ------------------------------------------------------------------------------------


def look(admin, node, hub):
    result = admin.portal.call(lambda: app_updates.check(node.panel, transport=hub.transport()))
    return result, stack_rows.find(node.panel, node.id, "local", "sklep")


def test_updates_are_found_shown_and_applied(admin, node):
    result, row = look(admin, node, Hub())
    assert result["stacks"] == 1 and {i["image"] for i in row["items"]} == {"grafana/grafana:11.2.0", "php:8.3-apache"}
    assert stack_rows.find(node.panel, node.id, "local", "deployra") is None  # cudzy stack, także samej Deployry
    page = admin.get(f"{node.url}/sklep").text
    assert "/sklep/images/update" in page and "11.3.0" in page and "bi-arrow-up" in admin.get(node.url).text and "sklep" in admin.get("/settings/app-updates").text
    assert finished(admin, admin.post(f"{node.url}/sklep/images/update")) == "ok"
    method, path, body = node.sent[-1]
    assert (method, path) == ("PUT", "/api/stacks/sklep?pull=true&ep=local") and body["rollback"] and body["env"] == {"HASLO": "x"}
    assert "image: grafana/grafana:11.3.0  # wykresy" in body["compose"] and "php:8.3-apache" in body["compose"]
    assert stack_rows.find(node.panel, node.id, "local", "sklep")["items"] is None


def test_ignore_and_policy(admin, node):
    hub = Hub()
    look(admin, node, hub)
    admin.post(f"{node.url}/sklep/images/ignore")
    assert "/sklep/images/update" not in admin.get(f"{node.url}/sklep").text
    _, row = look(admin, node, hub)
    assert not stack_updates.available(row)
    hub.digests[("library/php", "8.3-apache")] = "sha256:" + "c" * 64
    assert stack_updates.available(look(admin, node, hub)[1])
    assert admin.post(f"{node.url}/sklep/images/policy", data={"policy": "off"}).status_code == 200 and "/sklep/images/update" not in admin.get(f"{node.url}/sklep").text
    assert admin.post(f"{node.url}/sklep/images/policy", data={"policy": "zla"}).status_code == 400
    assert admin.post(f"{node.url}/nieznany/images/policy", data={"policy": "off"}).status_code >= 400


def test_auto_takes_new_builds_once(admin, node):
    hub = Hub()
    hub.tags = {}
    admin.post(f"{node.url}/sklep/images/policy", data={"policy": "auto"})
    node.fail = {"/update": "nie wstało"}
    _, row = look(admin, node, hub)
    assert waited(admin, row["last_job"]) == "ok" and node.sent[-1][1] == "/api/stacks/sklep/update?ep=local"
    count = len(node.sent)
    _, row = look(admin, node, hub)
    assert len(node.sent) == count and not stack_updates.available(row)  # ten sam obraz nie próbuje się co 12 godzin
    hub.digests[("library/php", "8.3-apache")], node.fail = "sha256:" + "c" * 64, {}
    _, row = look(admin, node, hub)
    assert waited(admin, row["last_job"]) == "ok" and len(node.sent) == count + 1
    assert stack_rows.find(node.panel, node.id, "local", "sklep")["items"] is None


def test_git_stack_only_says_about_new_versions(admin, node):
    row = stack_rows.ensure(node.panel, node.id, "local", "sklep")
    node.panel.db.update("stacks", row["id"], git={"url": "https://github.com/a/b.git", "branch": "main", "path": "compose.yml", "sha": "a" * 40})
    node.containers = node.containers[:1]
    _, row = look(admin, node, Hub())
    assert stack_updates.plan(node.panel, row) is None and stack_updates.notice(node.panel, row)["can"] is False
    page = admin.get(f"{node.url}/sklep").text
    assert "/sklep/images/ignore" in page and "/sklep/images/update" not in page
    node.stack["git"] = {"path": "compose.yml", "sha": "b" * 40}
    admin.portal.call(stack_git.restored, node.panel, row)
    assert stack_rows.get(node.panel, row["id"])["git"]["commit"] == "b" * 40


def test_tag_in_a_variable(admin, node):
    look(admin, node, Hub())
    node.stack["compose"] = "services:\n  web:\n    image: grafana/grafana:${WERSJA}\n"
    assert finished(admin, admin.post(f"{node.url}/sklep/images/update")) == "error" and node.sent == []


def test_one_backup_at_a_time_on_a_node(admin, node, monkeypatch):
    import asyncio

    for name in ("a", "b"):
        row = stack_rows.ensure(node.panel, node.id, "local", name)
        volume_backups.save(node.panel, -row["id"], "0 4 * * *", 3, False, True, verify=False)
    busy, most = [], []
    real = volume_backups.Source.export

    async def export(self, job):
        busy.append(1)
        most.append(len(busy))
        await asyncio.sleep(0.05)
        busy.pop()
        return await real(self, job)

    monkeypatch.setattr(volume_backups.Source, "export", export)
    ids = [r["id"] for r in node.panel.db.all("volume_backups")]

    async def both():
        jobs = [volume_backups.start(node.panel, sid) for sid in ids]
        while not all(job.done for job in jobs):
            await asyncio.sleep(0.01)
        return jobs

    jobs = admin.portal.call(both)
    assert [job.status for job in jobs] == ["ok", "ok"] and max(most) == 1 and len(most) == 2


def test_no_room_for_a_test_is_not_a_broken_backup(admin, node, monkeypatch):
    admin.post(f"{node.url}/sklep/backups", data={"cron": "0 4 * * *", "enabled": "1"})
    finished(admin, admin.post(f"{node.url}/sklep/backups/run"))
    name = next(node.store.rglob("*.dvb")).name

    async def full(self, path, file_path, **_):
        raise RemoteError(507, "mało miejsca")

    monkeypatch.setattr(Node, "upload_file", full)
    assert finished(admin, admin.post(f"{node.url}/sklep/backups/test", data={"name": name})) == "ok"
    assert schedule(node)["test_status"] == "skipped" and not node.panel.db.all("alerts")
    monkeypatch.setattr(volume_backups, "RESERVE", 1 << 60)  # pełny dysk panelu
    assert finished(admin, admin.post(f"{node.url}/sklep/backups/run")) == "error"
    assert not list((node.panel.config.data_dir / "uploads").glob("*.dvb")) and len(list(node.store.rglob("*.dvb"))) == 1
