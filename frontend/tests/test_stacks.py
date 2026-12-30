"""Stacki w panelu: podgląd pliku, profile, akcje na usługach, wspólne logi i historia."""

from __future__ import annotations

import re

import pytest

from deployra_common.schemas import AppSource, AppSpec
from deployra_panel.context import Panel
from deployra_panel.services import deploy, stack_check

FILE = """services:
  web:
    image: nginx:${WERSJA:-1.27}
    restart: unless-stopped
    ports: ["8080:80", "127.0.0.1:9000:9000/tcp"]
    depends_on: [db]
  db:
    image: postgres:16
    restart: unless-stopped
    environment:
      POSTGRES_PASSWORD: ${HASLO_DB}
  adminer:
    image: adminer:4   # $${NIE} i ${W_KOMENTARZU}
    restart: unless-stopped
    ports: ["8081:8080"]
    profiles: [narzedzia]
"""


def names(report, state):
    return [v["name"] for v in report["variables"] if v["state"] == state]


# --- podgląd pliku ------------------------------------------------------------------------


def test_profiles_decide_what_runs():
    off = stack_check.look(FILE, {"HASLO_DB": "x"})
    assert [(s["name"], s["on"]) for s in off["services"]] == [("web", True), ("db", True), ("adminer", False)]
    assert off["profiles"] == [{"name": "narzedzia", "services": ["adminer"], "on": False}] and stack_check.host_ports(off) == [8080, 9000]
    assert stack_check.host_ports(stack_check.look(FILE, {}, ["narzedzia"])) == [8080, 9000, 8081]
    typed = stack_check.look(FILE, {"COMPOSE_PROFILES": "narzedzia"}, [])
    assert typed["typed"] and typed["profiles"][0]["on"] and "COMPOSE_PROFILES" not in str(typed["variables"])
    assert stack_check.look(FILE, {"COMPOSE_PROFILES": "*"})["services"][2]["on"]


def test_variables_without_value():
    report = stack_check.look(FILE, {})
    assert names(report, "missing") == ["HASLO_DB"] and names(report, "default") == ["WERSJA"]
    assert report["variables"][1]["secret"] and not report["variables"][0]["secret"]
    report = stack_check.look("services: {a: {image: 'x:${T:?podaj}', environment: [KLUCZ, 'B=1'], command: '${A:-${B_KEY}}'}}", {"T": ""})
    assert names(report, "required") == ["T"] and set(names(report, "missing")) == {"KLUCZ", "B_KEY"} and "T" in report["problems"][0]
    assert names(stack_check.look("services: {a: {image: 'x$${ESC}', command: $GOLA}}", {"GOLA": ""}), "set") == ["GOLA"]


def test_problems_found_before_docker_sees_the_file():
    report = stack_check.look("services: {a: {image: x, depends_on: [b, brak]}, b: {image: y, profiles: [p]}}")
    assert len(report["problems"]) == 2 and "(p)" in report["problems"][0] + report["problems"][1]
    assert not stack_check.look("services: {a: {image: x, depends_on: {b: {condition: service_started, required: false}}}, b: {image: y, profiles: [p]}}")["problems"]
    assert "80" in stack_check.look("services: {a: {image: x, ports: ['80:1']}, b: {image: y, ports: [{target: 2, published: 80}]}}")["problems"][0]
    for fine in ("['80:1/udp']", "['127.0.0.2:80:1']"):
        assert not stack_check.look("services: {a: {image: x, ports: ['127.0.0.1:80:1/tcp']}, b: {image: y, ports: %s}}" % fine)["problems"]
    assert stack_check.look("services: {a: {image: x, profiles: [p]}}")["problems"]


def test_tips():
    base = "services: {db: {image: postgres, restart: always, ports: ['%s']}}"
    assert stack_check.look(base % "5432:5432")["tips"] and not stack_check.look(base % "127.0.0.1:5432:5432")["tips"]
    tips = stack_check.look("services: {a: {image: x, depends_on: {m: {condition: service_completed_successfully}}}, m: {image: y}, n: {image: z, restart: 'no'}}")["tips"]
    assert len(tips) == 1 and re.search(r": a\.", tips[0])  # m to jednorazowa migracja, n ktoś ustawił świadomie


@pytest.mark.parametrize("text", ["", "a: [", "services: []", "services: {a: null}", "tekst", "services:\n\ta: 1", "services: {a: {ports: 5, profiles: x, depends_on: 3, environment: y}}"])
def test_half_written_file_never_crashes(text):
    stack_check.look(text, {}, ["p"], {"compose": FILE, "env": {}})
    stack_check.look(FILE, {}, ["p"], {"compose": text, "env": {}})


def test_yaml_error_names_the_line():
    assert "3" in stack_check.look("services:\n  a:\n    image: 'x\n")["error"] or "4" in stack_check.look("services:\n  a:\n    image: 'x\n")["error"]


def test_changes_against_the_saved_version():
    saved = {"compose": FILE, "env": {"HASLO_DB": "a", "COMPOSE_PROFILES": "narzedzia"}}
    change = lambda *a: {s["name"]: s["change"] for s in stack_check.look(*a, saved)["services"]}  # noqa: E731
    assert set(change(FILE, {"HASLO_DB": "a"}, ["narzedzia"]).values()) == {"same"}
    assert change(FILE, {"HASLO_DB": "b"}, []) == {"web": "same", "db": "changed", "adminer": "changed"}
    report = stack_check.look(FILE.replace("  db:\n", "  baza:\n"), {"HASLO_DB": "a"}, ["narzedzia"], saved)
    assert report["removed"] == ["db"] and next(s for s in report["services"] if s["name"] == "baza")["change"] == "new"


# --- trasy --------------------------------------------------------------------------------


class FakeNode:
    def __init__(self):
        self.stack = {"name": "sklep", "compose": FILE, "env": {"HASLO_DB": "tajne-haslo", "COMPOSE_PROFILES": "narzedzia"}}
        self.sent = []
        self.version = {"id": "1700000000000", "at": 1.7e9, "note": "", "ok": True, "compose": FILE.replace("postgres:16", "postgres:15"), "env": {"HASLO_DB": "inne", "NOWA": "1"}}

    async def get(self, path, **kw):
        path = path.split("?")[0]
        if path == "/api/stacks":
            return [{"name": "sklep", "managed": True, "containers": [], "running": 0, "profiles": ["narzedzia"], "active": []}]
        if path.endswith("/history"):
            return [{**{k: v for k, v in self.version.items() if k not in ("compose", "env")}, "current": False, "profiles": []}]
        if "/history/" in path:
            return self.version
        if path.startswith("/api/stacks/"):
            return self.stack
        if path == "/api/containers":
            row = {"image": "x", "status": "Up", "state": "running", "ports": [{"host": 8080, "container": 80, "proto": "tcp"}], "stack": "sklep"}
            return [{**row, "id": s * 12, "short_id": s * 12, "name": f"sklep-{n}-1", "service": n} for s, n in (("a", "web"), ("b", "db"), ("c", "stary"))] + \
                   [{**row, "id": "d" * 12, "short_id": "d" * 12, "name": "obcy", "service": "web", "stack": "inny"}]  # fmt: skip
        if path.endswith("/logs"):
            who = path.split("/")[3][0]
            return {"lines": {"a": ["2026-12-30T10:00:01.5Z drugi <b>", "  dalszy ciag"], "b": ["2026-12-30T10:00:00Z pierwszy"], "c": ["2026-12-30T10:00:03Z trzeci"]}.get(who, ["OBCY"])}
        if path == "/api/ports":
            return {"ports": [{"port": 8080, "owner": "sklep-web-1"}, {"port": 8081, "owner": "cudzy"}]}
        return {"files": [], "more": False}


@pytest.fixture
def node(admin, monkeypatch):
    panel, fake = admin.app.state.panel, FakeNode()
    fake.id = panel.db.insert("nodes", name="dom", transport="direct", status="paired", api_url="http://n:2750",
                              secret=panel.sealer.seal(b"n" * 32), info={"version": "5.3.2"})  # fmt: skip
    fake.url = f"/nodes/{fake.id}/stacks"
    monkeypatch.setattr(Panel, "node_client", lambda self, n: fake)

    def relay(panel, node, title, method, path, body=None):
        fake.sent.append((method, path, body))

        async def done(job):
            return None

        return panel.jobs.start("node", title, done)

    monkeypatch.setattr("deployra_panel.routes.stacks.relay_job", relay)
    return fake


def test_page_keeps_profiles_out_of_env_and_saves_them_back(admin, node):
    page = admin.get(f"{node.url}/sklep").text
    assert re.search(r'name="profiles" value="narzedzia" checked', page)
    assert "COMPOSE_PROFILES" not in page.split('id="stack-env"')[1].split("</textarea>")[0]
    form = {"name": "sklep", "compose": FILE.replace("8081", "8089"), "env": "HASLO_DB=x", "profiles": "narzedzia", "note": " nowy port ", "rollback": "1"}
    assert admin.post(f"{node.url}/save", data=form).status_code < 400
    method, path, body = node.sent[-1]
    assert (method, path) == ("PUT", "/api/stacks/sklep?pull=false&ep=local")
    assert body["env"] == {"HASLO_DB": "x", "COMPOSE_PROFILES": "narzedzia"} and body["note"] == "nowy port" and body["rollback"] is True
    admin.post(f"{node.url}/save", data={**form, "env": "COMPOSE_PROFILES=inny"})
    assert node.sent[-1][2]["env"] == {"COMPOSE_PROFILES": "inny"}  # wpis ręczny ma pierwszeństwo


def test_port_of_a_disabled_profile_is_not_a_clash(admin, node):
    assert admin.post(f"{node.url}/save", data={"name": "sklep", "compose": FILE}).status_code < 400
    clash = admin.post(f"{node.url}/save", data={"name": "sklep", "compose": FILE, "profiles": "narzedzia"})
    assert clash.status_code == 409 and len(node.sent) == 1


def test_live_check(admin, node):
    data = {"compose": FILE, "env": "", "saved_compose": FILE.replace("nginx", "caddy"), "saved_env": ""}
    text = admin.post(f"{node.url}/check", data=data).text
    assert 'data-names="HASLO_DB"' in text and 'value="narzedzia"' in text and "badge info" in text
    broken = admin.post(f"{node.url}/check", data={"compose": "services:\n  a: [", "profiles": "narzedzia"}).text
    assert '<input type="hidden" name="profiles" value="narzedzia">' in broken  # literówka w pliku nie gubi zaznaczenia
    assert admin.post(f"{node.url}/check", data={**data, "env": "bez znaku"}).status_code == 200


def test_services_and_actions(admin, node):
    text = admin.get(f"{node.url}/sklep/services").text
    assert text.count("<tr>") == 1 + 4 and "sklep/update?service=web" in text and "sklep/up?service=adminer" in text and "service=stary" not in text
    assert admin.post(f"{node.url}/sklep/update?service=web").status_code < 400
    assert node.sent[-1][:2] == ("POST", "/api/stacks/sklep/update?service=web&ep=local")
    admin.post(f"{node.url}/sklep/remove?volumes=true")
    assert node.sent[-1][:2] == ("DELETE", "/api/stacks/sklep?volumes=true&ep=local")
    count = len(node.sent)
    assert admin.post(f"{node.url}/sklep/exec").status_code == 404 and admin.post(f"{node.url}/sklep/down?service=web").status_code == 404
    assert admin.post(f"{node.url}/Zla%20nazwa/up").status_code == 404 and len(node.sent) == count


def test_logs_are_merged_by_time(admin, node):
    text = admin.get(f"{node.url}/sklep/logs").text
    assert [text.index(x) for x in ("pierwszy", "drugi &lt;b&gt;", "dalszy ciag", "trzeci")] == sorted(text.index(x) for x in ("pierwszy", "drugi", "dalszy ciag", "trzeci"))
    assert "OBCY" not in text and "<b>\n" not in text
    only = admin.get(f"{node.url}/sklep/logs?service=db").text
    assert "pierwszy" in only and "drugi" not in only
    assert "drugi" not in admin.get(f"{node.url}/sklep/logs?q=PIERWSZY").text


def test_history_diff_hides_values_and_restore_deploys(admin, node):
    assert "/history/1700000000000/restore" in admin.get(f"{node.url}/sklep/history").text
    diff = admin.get(f"{node.url}/sklep/history/1700000000000").text
    assert "postgres:15" in diff and "NOWA" in diff and "HASLO_DB" in diff and "tajne-haslo" not in diff and "inne" not in diff
    admin.post(f"{node.url}/sklep/history/1700000000000/restore")
    method, path, body = node.sent[-1]
    assert method == "PUT" and "postgres:15" in body["compose"] and body["env"] == node.version["env"] and body["rollback"] and body["note"]


def test_restore_checks_host_access_again(admin, node, client):
    from deployra_common.passwords import hash_password

    node.version["compose"] = "services: {a: {image: x, privileged: true}}"
    admin.app.state.panel.db.insert("users", email="ola@example.com", password_hash=hash_password("haslo-oli-1"), permissions="1", created_at="x", undeletable=0)
    client.post("/login", data={"email": "ola@example.com", "password": "haslo-oli-1"})
    csrf = re.search(r'name="csrf-token" content="([^"]+)"', client.get(node.url, headers={"HX-Request": ""}).text).group(1)
    reply = client.post(f"{node.url}/sklep/history/1700000000000/restore", headers={"X-CSRF-Token": csrf})
    assert reply.status_code == 403 and node.sent == []
    assert client.post(f"{node.url}/sklep/remove", headers={"X-CSRF-Token": csrf}).status_code == 403


def test_old_node_gets_only_what_it_understands(admin, node):
    admin.app.state.panel.db.update("nodes", node.id, info={"version": "5.3.1"})
    page = admin.get(f"{node.url}/sklep").text
    assert "5.3.2" in page and 'name="rollback"' not in page and 'name="profiles"' not in page and "COMPOSE_PROFILES=narzedzia" in page
    for path in ("up", "update", "restart?service=web"):
        assert admin.post(f"{node.url}/sklep/{path}").status_code == 409, path
    assert admin.post(f"{node.url}/sklep/restart").status_code < 400 and len(node.sent) == 1


def test_compose_app_is_not_edited_as_a_stack(admin, node):
    panel = admin.app.state.panel
    app_id = deploy.create_app_row(panel, "sklep", node.id, AppSpec(slug="sklep", source=AppSource(kind="compose", compose=FILE), container_port=80), {})
    assert admin.get(f"{node.url}/sklep").headers["HX-Redirect"] == f"/apps/{app_id}"
    assert admin.post(f"{node.url}/save", data={"name": "sklep", "compose": FILE}).status_code == 409  # zgubiłby port i domenę aplikacji
    assert admin.post(f"{node.url}/sklep/down").status_code == 409 and node.sent == []


def test_copy_and_list(admin, node):
    page = admin.get(f"{node.url}/new?copy=sklep").text
    assert 'value="sklep-2"' in page and "postgres:16" in page
    assert "/stacks/sklep/up" in admin.get(node.url).text
