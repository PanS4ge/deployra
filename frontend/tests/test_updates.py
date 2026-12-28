import time
from types import SimpleNamespace

import httpx
import pytest

from deployra_common.jobs import Job, JobFailed
from deployra_panel import __version__
from deployra_panel.services import updates

NEWER = "99.0.0"


def _github(routes: dict[str, httpx.Response]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        return routes.get(request.url.path, httpx.Response(404, json={"message": "Not Found"}))

    return httpx.MockTransport(handler)


@pytest.mark.anyio
async def test_fetch_latest_release_tags_and_json():
    release = {"tag_name": "v1.4.0", "name": "Deployra 1.4.0", "body": "## Zmiany\n- szybciej", "html_url": "https://github.com/a/b/releases/v1.4.0",
               "published_at": "2026-10-01T10:00:00Z"}  # fmt: skip
    info = await updates.fetch_latest("a/b", _github({"/repos/a/b/releases/latest": httpx.Response(200, json=release)}))
    assert info["version"] == "1.4.0" and info["notes"].startswith("## Zmiany") and info["url"].startswith("https://")

    tags = [{"name": "v1.9.0"}, {"name": "v1.10.0"}, {"name": "nightly"}, {"name": "v1.10.0-rc1"}]
    info = await updates.fetch_latest("a/b", _github({"/repos/a/b/tags": httpx.Response(200, json=tags)}))
    assert info["version"] == "1.10.0"

    # prywatne repozytorium: API GitHuba milczy, wersję bierzemy z tagów publicznego obrazu w GHCR
    ghcr = _github({"/token": httpx.Response(200, json={"token": "anon"}),
                    "/v2/a/deployra-panel/tags/list": httpx.Response(200, json={"tags": ["1.0", "1.2.0", "latest", "1.10.0", "edge"]})})  # fmt: skip
    assert (await updates.fetch_latest("A/b", ghcr))["version"] == "1.10.0"
    with pytest.raises(ValueError, match="prywatne"):
        await updates.fetch_latest("a/b", _github({}))

    custom = _github({"/latest.json":httpx.Response(200, json={"version": "2.0.0", "notes": "x", "url": "javascript:alert(1)"})})
    info = await updates.fetch_latest("https://example.com/latest.json", custom)
    assert info["version"] == "2.0.0" and info["url"] == ""  # tylko linki http(s)


def test_validate_source():
    assert updates.validate_source("https://github.com/PanS4ge/deployra.git") == "PanS4ge/deployra"
    assert updates.validate_source(" ") == ""
    with pytest.raises(ValueError):
        updates.validate_source("to nie repo")


@pytest.mark.anyio
async def test_check_notifies_once_and_keeps_version_on_error(admin):
    panel = admin.app.state.panel
    ok = _github({"/repos/PanS4ge/deployra/releases/latest": httpx.Response(200, json={"tag_name": f"v{NEWER}"})})
    info = await updates.check(panel, ok)
    assert info["version"] == NEWER and info["error"] is None
    await updates.check(panel, ok)
    assert panel.db.scalar("SELECT COUNT(*) FROM notifications WHERE message LIKE ?", [f"%{NEWER}%"]) == 1

    limited = _github({"/repos/PanS4ge/deployra/releases/latest": httpx.Response(403, json={})})
    info = await updates.check(panel, limited)
    assert "ograniczył" in info["error"] and info["version"] == NEWER  # baner nie znika przez chwilowy błąd


def test_banner_snooze_skip(admin):
    panel = admin.app.state.panel
    assert "Dostępna aktualizacja" not in admin.get("/").text
    panel.db.set_setting("update_latest", {"version": NEWER, "name": "Deployra 99", "notes": "- <b>nowość</b>", "checked_at": time.time()})
    page = admin.get("/", headers={"HX-Request": ""}).text
    assert "Dostępna aktualizacja" in page and NEWER in page

    settings = admin.get("/settings/updates", headers={"HX-Request": ""}).text
    assert "&lt;b&gt;nowość&lt;/b&gt;" in settings  # notatki wydania są escapowane

    assert admin.post("/updates/snooze").status_code == 200
    assert "Dostępna aktualizacja" not in admin.get("/", headers={"HX-Request": ""}).text
    panel.db.set_setting("update_snooze", None)
    assert admin.post("/updates/skip", data={"version": NEWER}).status_code == 200
    assert "Dostępna aktualizacja" not in admin.get("/", headers={"HX-Request": ""}).text
    assert updates.offer(panel) is None

    assert admin.post("/settings/updates", data={"update_repo": "zła nazwa"}).status_code == 400
    assert admin.post("/settings/updates", data={"update_repo": "ktos/fork", "update_check": "1"}).status_code == 204
    assert panel.db.setting("update_repo") == "ktos/fork" and panel.db.setting("update_latest") is None


def test_start_without_updater_reports_manual(admin):
    panel = admin.app.state.panel
    panel.db.set_setting("update_latest", {"version": NEWER})
    response = admin.post("/settings/updates/start", data={"target": NEWER})
    assert response.status_code == 204 and response.headers["HX-Redirect"].startswith("/jobs/")


class FakeRemote:
    """Węzeł/bramka: po zleceniu raz „restartuje się”, potem zgłasza nową wersję (albo błąd)."""

    def __init__(self, version: str, fail: bool = False):
        self.version, self.fail, self.calls, self.polls = version, fail, [], 0

    async def post(self, path, json=None):
        self.calls.append(json["version"])
        return {"mode": "image", "state": "queued", "target": json["version"]}

    async def get(self, path, params=None):
        self.polls += 1
        if self.polls == 1:
            return {"version": self.version, "state": "running", "target": self.calls[0], "message": "pobieram obrazy"}
        if self.polls == 2:
            raise httpx.ConnectError("restart")
        if self.fail:
            return {"version": self.version, "state": "error", "target": self.calls[0], "message": "pobieranie nie powiodło się", "log": ["x"]}
        return {"version": self.calls[0], "state": "done", "target": self.calls[0]}


def _item(key, name, client, version="1.0.0"):
    return {"key": key, "name": name, "client": client, "online": True, "version": version, "update": {"available": True, "mode": "image"}}


@pytest.mark.anyio
async def test_run_order_and_failure_does_not_block_panel(admin, monkeypatch):
    panel = admin.app.state.panel
    monkeypatch.setattr(updates, "POLL", 0)
    node, gateway = FakeRemote("1.0.0"), FakeRemote("1.0.0", fail=True)
    me = {**_item("panel", "Panel Deployry", None, __version__), "update": {"available": True}}

    async def fake_components(_panel, log_lines=0):
        return [me, _item("gateway", "Deployra-WG", gateway), _item("node-1", "dom", node)]

    monkeypatch.setattr(updates, "components", fake_components)
    job = Job("update", "test")
    moved = []
    monkeypatch.setattr(panel.updates, "request", lambda version: moved.append(version))
    monkeypatch.setattr(panel.updates, "info", lambda log_lines=0: {"state": "error", "message": "x", "log": []})
    with pytest.raises(JobFailed, match="Deployra-WG"):
        await updates.run(panel, job, NEWER)
    assert node.calls == [NEWER] and gateway.calls == [NEWER] and moved == [NEWER]
    assert panel.db.setting("update_retry")["items"] == [{"key": "gateway", "name": "Deployra-WG"}]
    text = "\n".join(job.lines)
    assert "✔ dom: działa w wersji" in text and "dom: restartuje się" in text and "pobieranie nie powiodło się" in text
    assert "Panel aktualizuje się mimo to" in text and panel.db.setting("update_pending") is None

    # wszystko się udaje → na końcu panel zleca aktualizację samemu sobie
    node, gateway = FakeRemote("1.0.0"), FakeRemote("1.0.0")
    requested = []
    monkeypatch.setattr(panel.updates, "request", lambda version: requested.append(version))
    monkeypatch.setattr(panel.updates, "info", lambda log_lines=0: {"state": "error", "message": "budowanie nie powiodło się", "log": []})
    with pytest.raises(JobFailed, match="Panel"):
        await updates.run(panel, Job("update", "test"), NEWER)
    assert requested == [NEWER] and node.calls == gateway.calls == [NEWER]
    assert panel.db.setting("update_retry") is None  # bramka nadrobiła


@pytest.mark.anyio
async def test_stuck_node_is_skipped_and_goes_to_retry_list(admin, monkeypatch):
    from deployra_panel.services import resources

    panel = admin.app.state.panel
    monkeypatch.setattr(updates, "POLL", 0)
    monkeypatch.setattr(resources, "LATEST", {2: {"ts": time.time(), "docker": {"ok": False, "error": "timeout"}}})
    good, frog = FakeRemote("1.0.0"), FakeRemote("1.0.0")
    items = [_item("node-1", "dom", good), _item("node-2", "frog02", frog), {**_item("node-3", "strych", None), "online": False, "version": None}]

    async def fake_components(_panel, log_lines=0):
        return items

    monkeypatch.setattr(updates, "components", fake_components)
    job = Job("update", "test")
    assert (await updates.run(panel, job, NEWER))["updated"] == ["dom"]
    assert good.calls == [NEWER] and frog.calls == [] and "frog02: Docker nie odpowiada" in "\n".join(job.lines)
    panel.db.set_setting("update_latest", {"version": NEWER})
    assert [r["name"] for r in updates.retry_list(panel, items)] == ["frog02", "strych"]
    assert "node-2,node-3" in admin.get("/settings/updates/components").text

    # panel wstał w nowej wersji → powiadomienie wymienia zaległych, a po nadrobieniu lista się czyści
    panel.db.set_setting("update_pending", {"target": __version__, "job_id": job.id, "started": time.time()})
    updates.finish_pending(panel)
    assert panel.db.scalar("SELECT COUNT(*) FROM notifications WHERE message LIKE ?", ["%Do ponowienia: frog02, strych%"]) == 1
    items[1]["version"], items[2]["version"] = NEWER, NEWER
    assert updates.retry_list(panel, items) == [] and panel.db.setting("update_retry") is None


@pytest.mark.anyio
async def test_panel_waits_when_its_own_node_failed(admin, monkeypatch):
    panel = admin.app.state.panel
    monkeypatch.setattr(updates, "POLL", 0)
    bad = FakeRemote("1.0.0", fail=True)
    me = {**_item("panel", "Panel", None, __version__), "via": {"key": "node-1", "name": "dom", "client": bad, "component": "panel"}}

    async def fake_components(_panel, log_lines=0):
        return [me, _item("node-1", "dom", bad)]

    monkeypatch.setattr(updates, "components", fake_components)
    job = Job("update", "test")
    with pytest.raises(JobFailed, match="Panel, dom"):
        await updates.run(panel, job, NEWER)
    assert "Panel zostaje w obecnej wersji" in "\n".join(job.lines)


def test_finish_pending_after_restart(admin):
    panel = admin.app.state.panel
    panel.db.set_setting("update_pending", {"target": __version__, "started": time.time()})
    updates.finish_pending(panel)
    assert panel.db.setting("update_pending") is None
    assert panel.db.scalar("SELECT COUNT(*) FROM notifications WHERE message LIKE ?", ["%zaktualizowana%"]) == 1

    panel.db.set_setting("update_pending", {"target": NEWER, "started": time.time()})
    updates.finish_pending(panel)  # wciąż trwa (brak błędu, nie minęła godzina)
    assert panel.db.setting("update_pending")["target"] == NEWER
    panel.db.set_setting("update_pending", {"target": NEWER, "started": time.time() - 7200})
    updates.finish_pending(panel)
    assert panel.db.setting("update_pending") is None


def test_link_peers_finds_node_on_same_host():
    no_updater = {"available": False, "mode": None}
    panel_item = {"key": "panel", "name": "Panel", "online": True, "version": "1.2.4", "update": {**no_updater, "container": "abc"}, "address": "deploy.example.com"}
    gateway_item = {"key": "gateway", "name": "Bramka", "online": True, "version": "1.2.4", "update": no_updater, "address": "138.2.182.146"}
    node = {"key": "node-1", "name": "oracle1", "online": True, "version": "1.3.0", "update": {"available": True, "mode": "image"}, "client": object(),
            "address": "138.2.182.146", "peers": [{"id": "abc", "name": "deployra-panel", "component": "panel", "state": "idle"},
                                                  {"id": "g1", "name": "deployra-wg", "component": "gateway", "state": "idle"}]}  # fmt: skip
    other = {**node, "key": "node-2", "name": "cezary", "address": "10.0.0.2", "peers": []}
    updates._link_peers([panel_item, gateway_item, other, node])
    assert panel_item["via"]["name"] == "oracle1" and panel_item["via"]["container"] == "abc"  # po ID kontenera
    assert gateway_item["via"]["container"] == "g1"  # stara bramka bez ID — po adresie maszyny
    assert panel_item["update"]["available"] and panel_item["update"]["mode"] == "node"


class FakePeerNode:
    """Węzeł 1.3.0+ podmieniający sąsiedni kontener; `outcome` = done albo error."""

    def __init__(self, outcome="done"):
        self.outcome, self.requests, self.polls = outcome, [], 0

    async def post(self, path, json=None):
        assert path == "/api/update/peer"
        self.requests.append(json)
        return {"name": "deployra-wg", "component": "gateway", "target": json["version"]}

    async def get(self, path, params=None):
        self.polls += 1
        state = "running" if self.polls < 2 else self.outcome
        return {"peers": [{"id": "new", "name": "deployra-wg", "component": "gateway", "state": state, "target": self.requests[0]["version"],
                           "step": "pulling", "message": "", "log": ["pull failed"] if state == "error" else []}]}  # fmt: skip


class FakeGatewayVersion:
    def __init__(self):
        self.polls = 0

    async def get(self, path, params=None):
        self.polls += 1
        return {"version": NEWER if self.polls >= 3 else "1.2.4"}


@pytest.mark.anyio
async def test_gateway_and_panel_updated_by_node(admin, monkeypatch):
    panel = admin.app.state.panel
    monkeypatch.setattr(updates, "POLL", 0)
    node, gateway = FakePeerNode(), FakeGatewayVersion()
    item = {"key": "gateway", "name": "Bramka", "client": gateway, "online": True, "version": "1.2.4", "update": {"available": True, "mode": "node"},
            "via": {"key": "node-1", "name": "oracle1", "client": node, "component": "gateway", "container": "g1", "peer": "deployra-wg"}}  # fmt: skip
    job = Job("update", "test")
    assert await updates._peer(panel, job, item, NEWER)
    assert node.requests == [{"container": "g1", "version": NEWER}] and "podmienia węzeł oracle1" in "\n".join(job.lines)

    failing = FakePeerNode("error")
    me = {"key": "panel", "name": "Panel", "client": None, "online": True, "version": __version__, "update": {"available": True, "mode": "node"},
          "via": {"key": "node-1", "name": "oracle1", "client": failing, "component": "panel", "container": "p1", "peer": "deployra-wg"}}  # fmt: skip
    job = Job("update", "test")
    assert not await updates._peer(panel, job, me, NEWER)
    assert "pull failed" in "\n".join(job.lines) and panel.db.setting("update_pending") is None


def test_finish_pending_reports_rollback_by_node(admin):
    panel = admin.app.state.panel
    panel.db.set_setting("update_pending", {"target": NEWER, "started": time.time(), "via": "oracle1"})
    updates.finish_pending(panel)  # panel wstał w starej wersji → węzeł przywrócił poprzedni kontener
    assert panel.db.setting("update_pending") is None
    assert panel.db.scalar("SELECT COUNT(*) FROM notifications WHERE message LIKE ?", ["%oracle1%"]) == 1


INSPECT = {
    "Id": "b" * 64, "Name": "/deployra-backend",
    "Config": {"Image": "ghcr.io/pans4ge/deployra-backend:latest", "Env": ["DEPLOYRA_NAME=oracle1", "DEPLOYRA_LANG=pl"]},
    "Mounts": [{"Type": "bind", "Source": "/var/run/docker.sock", "Destination": "/var/run/docker.sock"},
               {"Type": "bind", "Source": "/var/lib/deployra", "Destination": "/var/lib/deployra"}],
}  # fmt: skip
LISTED = [{"id": "b" * 64, "name": "deployra-backend", "image": "ghcr.io/pans4ge/deployra-backend:latest", "system": "backend", "state": "running"},
          {"id": "c1", "name": "app-blog", "image": "ghost:5-alpine", "system": None, "state": "running"}]  # fmt: skip


def test_helper_spec_copies_mounts_and_uses_new_image():
    spec = updates.helper_spec(LISTED, INSPECT, "v1.7.3")
    assert spec["image"] == "ghcr.io/pans4ge/deployra-backend:1.7.3" and spec["name"] == "deployra-backend-update"
    assert spec["command"] == ["python", "-m", "deployra_backend.services.self_update", "b" * 64, "1.7.3"]
    assert {"source": "/var/run/docker.sock", "target": "/var/run/docker.sock"} in spec["volumes"]
    assert {"source": "/var/lib/deployra", "target": "/var/lib/deployra"} in spec["volumes"] and spec["restart"] == "no"
    assert updates.backend_container(LISTED)["name"] == "deployra-backend"
    with pytest.raises(LookupError):
        updates.helper_spec(LISTED, {**INSPECT, "Config": {**INSPECT["Config"], "Image": "deployra-backend"}}, "1.7.3")  # lokalny build
    with pytest.raises(LookupError):
        updates.helper_spec(LISTED, {**INSPECT, "Mounts": INSPECT["Mounts"][1:]}, "1.7.3")  # bez docker.sock


class HelperNode:
    """Węzeł bez aktualizatora: listuje kontenery, po starcie aktualizatora restartuje się i wstaje w nowej wersji."""

    def __init__(self, outcome="ok"):
        self.outcome, self.deleted, self.version, self.polls = outcome, [], "1.0.0", 0

    async def get(self, path, params=None):
        if path == "/api/containers":
            return LISTED
        if path == f"/api/containers/{'b' * 64}":
            return INSPECT
        if path == "/api/containers/deployra-backend-update":
            return {"State": {"Status": "exited", "ExitCode": 0 if self.outcome == "ok" else 1}}
        if path == "/api/containers/deployra-backend-update/logs":
            return {"lines": ["✖ pull failed: manifest unknown"]}
        if path == "/api/update":
            self.polls += 1
            if self.outcome == "ok" and self.polls >= 2:
                return {"version": NEWER, "state": "done", "target": NEWER}
            return {"version": "1.0.0", "state": "idle", "available": False, "reason": "no_container"}
        raise AssertionError(path)

    async def delete(self, path, params=None):
        self.deleted.append(path)


@pytest.mark.anyio
async def test_node_without_updater_gets_helper(admin, monkeypatch):
    panel = admin.app.state.panel
    monkeypatch.setattr(updates, "POLL", 0)  # DONE_GRACE zostaje: aktualizator z kodem 0 to jeszcze nie porażka — węzeł wstaje
    started = []

    async def follow(client, path, body, job, prefix=""):
        started.append((path, body["image"]))
        return {"result": {"id": "h1"}}

    from deployra_panel.services import relay

    monkeypatch.setattr(relay, "start_and_follow", follow)
    node = HelperNode()
    item = {**_item("node-1", "oracle1", node), "update": {"available": True, "mode": "helper"}}

    async def fake_components(_panel, log_lines=0):
        return [item]

    monkeypatch.setattr(updates, "components", fake_components)
    job = Job("update", "test")
    await updates.run(panel, job, NEWER)
    assert started == [("/api/containers", f"ghcr.io/pans4ge/deployra-backend:{NEWER}")]
    assert node.deleted.count("/api/containers/deployra-backend-update") == 2  # pozostałość przed i po aktualizacji
    assert any(NEWER in line and "oracle1" in line for line in job.lines)

    failing = HelperNode(outcome="fail")
    item["client"] = failing
    job = Job("update", "test")
    with pytest.raises(JobFailed, match="oracle1"):
        await updates.run(panel, job, NEWER)
    assert any("manifest unknown" in line for line in job.lines)


def test_components_offer_helper_only_for_fixable_reasons():
    items = [{"key": "node-1", "online": True, "update": {"available": False, "reason": "no_container"}},
             {"key": "node-2", "online": True, "update": {"available": False, "reason": "disabled"}},
             {"key": "node-3", "online": True, "update": {"available": False}}]  # fmt: skip
    for item in items:
        update = item["update"]
        if update.get("reason", "no_updater") in updates.HELPER_REASONS:
            item["update"] = {**update, "available": True, "mode": "helper"}
    assert [i["update"].get("mode") for i in items] == ["helper", None, "helper"]


@pytest.mark.anyio
async def test_fetch_latest_beta_channel():
    # 1. GitHub releases: /releases zawiera wersję beta nowszą niż /releases/latest
    gh_releases = [
        {"tag_name": "v2.2.0-beta.1", "name": "Deployra 2.2 Beta", "body": "beta notes", "html_url": "https://github.com/a/b/releases/v2.2.0-beta.1", "draft": False},
        {"tag_name": "v2.1.0", "name": "Deployra 2.1.0", "body": "stable notes", "html_url": "https://github.com/a/b/releases/v2.1.0", "draft": False},
    ]
    gh_latest = {"tag_name": "v2.1.0", "name": "Deployra 2.1.0", "body": "stable notes", "html_url": "https://github.com/a/b/releases/v2.1.0"}
    routes = {
        "/repos/a/b/releases": httpx.Response(200, json=gh_releases),
        "/repos/a/b/releases/latest": httpx.Response(200, json=gh_latest),
    }
    transport = _github(routes)
    # Bez kanału beta -> stabilna 2.1.0
    stable = await updates.fetch_latest("a/b", transport, beta=False)
    assert stable["version"] == "2.1.0"
    assert not stable["is_beta"]

    # Z kanałem beta -> wersja testowa 2.2.0-beta.1
    beta_rel = await updates.fetch_latest("a/b", transport, beta=True)
    assert beta_rel["version"] == "2.2.0-beta.1"
    assert beta_rel["is_beta"]

    # 2. GitHub tags fallback: tagi beta vs stabilne
    tags = [{"name": "v2.1.0"}, {"name": "v2.2.0-beta.2"}, {"name": "v1.9.0"}]
    tag_transport = _github({"/repos/a/b/tags": httpx.Response(200, json=tags)})
    stable_tag = await updates.fetch_latest("a/b", tag_transport, beta=False)
    assert stable_tag["version"] == "2.1.0"
    assert not stable_tag["is_beta"]

    beta_tag = await updates.fetch_latest("a/b", tag_transport, beta=True)
    assert beta_tag["version"] == "2.2.0-beta.2"
    assert beta_tag["is_beta"]

    # 3. Lista JSON (custom source)
    custom_list = [
        {"version": "2.1.0", "name": "Stable", "url": "https://example.com/2.1.0"},
        {"version": "2.3.0-beta.1", "name": "Beta", "url": "https://example.com/2.3.0-beta.1"},
    ]
    custom_transport = _github({"/versions.json": httpx.Response(200, json=custom_list)})
    stable_custom = await updates.fetch_latest("https://example.com/versions.json", custom_transport, beta=False)
    assert stable_custom["version"] == "2.1.0"
    assert not stable_custom["is_beta"]

    beta_custom = await updates.fetch_latest("https://example.com/versions.json", custom_transport, beta=True)
    assert beta_custom["version"] == "2.3.0-beta.1"
    assert beta_custom["is_beta"]

    # 4. GHCR registry tags
    ghcr = _github({
        "/token": httpx.Response(200, json={"token": "anon"}),
        "/v2/a/deployra-panel/tags/list": httpx.Response(200, json={"tags": ["2.0.0", "2.1.0", "2.4.0-beta.1"]}),
    })
    stable_ghcr = await updates.fetch_latest("A/b", ghcr, beta=False)
    assert stable_ghcr["version"] == "2.1.0"
    assert not stable_ghcr["is_beta"]

    beta_ghcr = await updates.fetch_latest("A/b", ghcr, beta=True)
    assert beta_ghcr["version"] == "2.4.0-beta.1"
    assert beta_ghcr["is_beta"]


def test_settings_update_beta(admin):
    panel = admin.app.state.panel
    panel.db.set_setting("update_latest", {"version": "2.1.0"})

    # Zapisanie włączenia kanału beta
    res = admin.post("/settings/updates", data={"update_repo": "owner/repo", "update_check": "1", "update_beta": "1"})
    assert res.status_code == 200 or res.status_code == 204
    assert panel.db.setting("update_beta") is True
    # Zmiana kanału resetuje stare dane o wydaniu
    assert panel.db.setting("update_latest") is None

    # Sprawdzenie czy w widoku ustawień checkbox jest zaznaczony
    page = admin.get("/settings/updates", headers={"HX-Request": ""}).text
    assert 'name="update_beta"' in page
    assert 'checked' in page

    # Wyłączenie kanału beta
    panel.db.set_setting("update_latest", {"version": "2.2.0-beta.1", "is_beta": True})
    res = admin.post("/settings/updates", data={"update_repo": "owner/repo", "update_check": "1"})
    assert res.status_code == 200 or res.status_code == 204
    assert panel.db.setting("update_beta") is False
    assert panel.db.setting("update_latest") is None


@pytest.mark.anyio
async def test_auto_update_beta_condition(admin, monkeypatch):
    panel = admin.app.state.panel
    panel.db.set_setting("update_auto", True)
    panel.db.set_setting("update_skip", None)
    panel.db.set_setting("update_pending", None)

    started_versions = []
    monkeypatch.setattr(updates, "start", lambda _panel, ver, auto=False: started_versions.append((ver, auto)))

    # 1. Wersja beta przy wyłączonym update_beta -> brak automatycznego startu
    panel.db.set_setting("update_beta", False)
    beta_info = {"version": "99.0.0-beta.1", "is_beta": True, "error": None}
    monkeypatch.setattr(updates, "check", lambda _panel: asyncio.sleep(0, result=beta_info))
    monkeypatch.setattr(updates, "FIRST_CHECK", 0)

    # Uruchomimy loop i anulujemy po 1 ticku
    import asyncio
    task = asyncio.create_task(updates.loop(panel))
    await asyncio.sleep(0.01)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass

    assert started_versions == []

    # 2. Wersja beta przy włączonym update_beta -> automatyczny start
    panel.db.set_setting("update_beta", True)
    task = asyncio.create_task(updates.loop(panel))
    await asyncio.sleep(0.01)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass

    assert started_versions == [("99.0.0-beta.1", True)]




class FakeServiceNode:
    def __init__(self, changed: bool):
        self.changed, self.posts = changed, []

    async def post(self, path, json=None, timeout=None):
        self.posts.append(path)
        return {"kind": "ingress", "changed": self.changed, "image": "nginx:alpine", "needs_config": self.changed}


def test_node_extras_list_unreachable_gateway_and_services():
    node = {"key": "node-6", "name": "cezary", "online": True, "version": "3.2.3", "update": {"available": True, "mode": "image"},
            "client": object(), "address": "cezary178.mikrus.xyz",
            "peers": [{"id": "g6", "name": "deployra-cezary-gateway", "component": "gateway", "image": "ghcr.io/pans4ge/deployra-wg:1.2.4", "state": "idle"}],
            "services": [{"kind": "ingress", "name": "deployra-ingress", "image": "nginx:alpine", "state": "running", "port": 40330, "newer_local": False}]}  # fmt: skip
    offline_gateway = {"key": "gw-2", "name": "Bramka · 10.8.0.1", "online": False, "version": None, "update": None, "address": "10.8.0.1"}
    items = updates._node_extras([offline_gateway, node])
    gw = next(i for i in items if i["key"] == "peer-6-deployra-cezary-gateway")
    assert gw["version"] == "1.2.4" and gw["via"]["container"] == "g6" and gw["update"]["mode"] == "node"
    ingress = next(i for i in items if i["key"] == "svc-6-ingress")
    assert ingress["address"] == "cezary178.mikrus.xyz:40330" and ingress["service"]["kind"] == "ingress"
    assert [i["key"] for i in items] == ["gw-2", "node-6", "peer-6-deployra-cezary-gateway", "svc-6-ingress"]  # pod swoim węzłem
    assert updates._image_version("deployra/local") is None


@pytest.mark.parametrize("own", ["g1", None])
def test_gateway_with_own_updater_is_listed_once(own):
    """4.0.0: bramka na oracle1 szła dwa razy — drugi raz po ID kontenera, którego już nie było, i panel zostawał w starej wersji."""
    gateway = {"key": "gateway", "name": "Bramka", "online": True, "version": "3.2.11", "address": "138.2.182.146",
               "update": {"available": True, "mode": "image", "container": own}}  # fmt: skip
    peers = [{"id": "g1", "name": "deployra-wg", "component": "gateway", "image": "ghcr.io/pans4ge/deployra-wg:3.2.11", "state": "idle"},
             {"id": "g2", "name": "druga-bramka", "component": "gateway", "image": "ghcr.io/pans4ge/deployra-wg:3.2.11", "state": "idle"}]  # fmt: skip
    node = {"key": "node-1", "name": "oracle1", "online": True, "version": "4.0.0", "update": {"available": True, "mode": "image"},
            "client": object(), "address": "138.2.182.146", "peers": peers}  # fmt: skip
    items = [gateway, node]
    updates._link_peers(items)
    assert "via" not in gateway  # ma własny aktualizator
    assert [i["key"] for i in updates._node_extras(items)] == ["gateway", "node-1", "peer-1-druga-bramka"]


@pytest.mark.anyio
async def test_unreachable_gateway_updated_by_node_and_ingress_refreshed(admin, monkeypatch):
    panel = admin.app.state.panel
    monkeypatch.setattr(updates, "POLL", 0)
    node = FakePeerNode()
    item = {"key": "peer-6-deployra-wg", "name": "Bramka na cezary", "client": None, "online": True, "version": "1.2.4",
            "update": {"available": True, "mode": "node"},
            "via": {"key": "node-6", "name": "cezary", "client": node, "component": "gateway", "container": "g6", "peer": "deployra-wg"}}  # fmt: skip
    job = Job("update", "test")
    assert await updates._peer(panel, job, item, NEWER)  # bramki nie da się zapytać — liczy się raport węzła
    assert node.requests == [{"container": "g6", "version": NEWER}]

    synced = []

    async def fake_sync(p, n):
        synced.append(n["id"])
        return {}

    from deployra_panel.services import node_ingress

    monkeypatch.setattr(node_ingress, "sync_node", fake_sync)
    node_id = panel.db.insert("nodes", name="cezary", transport="direct", status="paired", api_url="http://cezary:2750", secret=panel.sealer.seal(b"n" * 32))
    for changed in (False, True):
        service_node = FakeServiceNode(changed)
        svc = {"key": f"svc-{node_id}-ingress", "name": "Wejście · cezary", "version": "nginx:alpine",
               "service": {"kind": "ingress", "node_id": node_id, "client": service_node, "node": "cezary"}}  # fmt: skip
        job = Job("update", "test")
        assert await updates._refresh_service(panel, job, svc)
        assert service_node.posts == ["/api/update/system/ingress"]
    assert synced == [node_id]  # konfigurację wejścia panel wgrywa tylko po odtworzeniu kontenera


class RestartedNode:
    """Węzeł w starej wersji: raz nie odpowiada (restart serwera), potem wraca ze stanem „pobieram obrazy”."""

    def __init__(self, updater: bool, polls: int = 6):
        self.updater, self.polls, self.asked = updater, polls, 0

    async def get(self, path, **kw):
        if path == "/api/containers":
            rows = [{"id": "b", "name": "deployra-backend", "system": "backend", "state": "running"}]
            return rows + ([{"id": "u", "name": "deployra-backend-update", "system": "updater", "state": "running"}] if self.updater else [])
        self.asked += 1
        if self.asked == 2:
            raise httpx.ConnectError("restart")
        done = self.updater and self.asked > self.polls
        return {"version": "9.9.9" if done else "1.0.0", "target": "9.9.9", "state": "running", "step": "pulling", "mode": "image"}


@pytest.mark.anyio
@pytest.mark.parametrize("updater", [False, True])
async def test_interrupted_update_ends_waiting(monkeypatch, updater):
    from deployra_panel.i18n import t

    monkeypatch.setattr(updates, "POLL", 0)
    lines = []
    node = RestartedNode(updater)
    ok = await updates._await_version(SimpleNamespace(log=lines.append), _item("node-1", "frog", node), "9.9.9")
    assert ok is updater  # aktualizator pracuje dalej → czekamy na nową wersję
    assert (f"✖ frog: {t('updater.interrupted')}" in lines) is not updater
    assert updater or node.asked == 4


@pytest.mark.anyio
async def test_failed_node_offers_ssh_command_or_staying(admin, monkeypatch):
    panel = admin.app.state.panel
    frog = FakeRemote("1.0.0")
    items = [{**_item("node-2", "frog02", frog), "behind": True}]

    async def fake_components(_panel, log_lines=0):
        return items

    monkeypatch.setattr(updates, "POLL", 0)
    monkeypatch.setattr(updates, "components", fake_components)
    panel.db.set_setting("update_latest", {"version": NEWER})
    panel.db.set_setting("update_retry", {"target": NEWER, "job_id": "x", "items": [{"key": "node-2", "name": "frog02"}]})
    page = admin.get("/settings/updates/components").text
    assert f"deployra-backend:{NEWER}" in page and "--volumes-from deployra-backend" in page and "/settings/updates/hold" in page
    assert updates.ssh_command(panel, {**items[0], "update": {"mode": "native"}}, NEWER) is None  # usługa systemd, nie kontener

    assert admin.post("/settings/updates/hold", data={"key": "gateway"}).status_code == 400
    assert admin.post("/settings/updates/hold", data={"key": "node-2"}).status_code < 300
    assert updates.retry_list(panel, items) == [] and updates.held(panel, "node-2", NEWER)
    assert not updates.held(panel, "node-2", "99.0.1")  # następne wydanie już go obejmie
    page = admin.get("/settings/updates/components").text
    assert "--volumes-from" not in page and "zostaje" in page
    await updates.run(panel, Job("update", "test"), NEWER)
    assert frog.calls == []  # aktualizacja wszystkiego go pomija
    updates.release(panel, {"node-2"})
    await updates.run(panel, Job("update", "test"), NEWER, {"node-2"})
    assert frog.calls == [NEWER]
