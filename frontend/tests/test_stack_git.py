"""Stacki z Gita w panelu: wybór pliku, zapis, automatyczne wdrażanie, webhook, powrót do wersji i dostęp do hosta."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re

import pytest

from deployra_common.client import RemoteError
from deployra_common.jobs import JobFailed
from deployra_panel.context import Panel
from deployra_panel.services import stack_git, stack_rows

URL = "https://github.com/ola/sklep.git"
A, B, C = "a" * 40, "b" * 40, "c" * 40
WEB = "services:\n  web:\n    image: nginx:1\n    environment:\n      HASLO: ${HASLO}\n"
HOST = "services:\n  web:\n    image: x\n    volumes: ['/var/run/docker.sock:/var/run/docker.sock']\n"


class FakeNode:
    def __init__(self):
        self.stack, self.sent, self.head, self.fail, self.version = None, [], A, None, None

    async def get(self, path, **kw):
        path = path.split("?")[0]
        if path == "/api/stacks":
            return [{"name": "sklep", "managed": True, "containers": [], "running": 0, "profiles": [], "active": []}] if self.stack else []
        if "/history/" in path:
            return self.version
        if path == "/api/ports":
            return {"ports": []}
        if path == "/api/containers":
            return []
        if not self.stack:
            raise RemoteError(404, "nie ma")
        return self.stack

    async def post(self, path, json=None, **kw):
        self.sent.append(("POST", path.split("?")[0], json))
        if path == "/api/git/composes":
            files = [("compose.yml", WEB, "HASLO=zmien\n"), ("deploy/prod.yml", HOST, "")]
            return {"branch": "main", "branches": ["dev", "main"], "sha": self.head,
                    "files": [{"path": p, "compose": c, "services": ["web"], "example": e} for p, c, e in files]}  # fmt: skip
        return {"branches": {"main": self.head}, "default": "main"}

    async def put(self, path, json=None, **kw):
        self.sent.append(("PUT", path, json))
        return {"job": {"id": "x"}}

    async def delete(self, path, **kw):
        self.sent.append(("DELETE", path, None))
        return {"job": {"id": "x"}}


@pytest.fixture
def node(admin, monkeypatch):
    panel, fake = admin.app.state.panel, FakeNode()
    fake.id = panel.db.insert("nodes", name="dom", transport="direct", status="paired", api_url="http://n:2750",
                              secret=panel.sealer.seal(b"n" * 32), info={"version": "6.0.0"})  # fmt: skip
    fake.url, fake.panel = f"/nodes/{fake.id}/stacks", panel
    monkeypatch.setattr(Panel, "node_client", lambda self, n: fake)

    async def follow(client, job_id, job, prefix=""):
        if fake.fail:
            raise JobFailed(fake.fail)
        method, _, body = fake.sent[-1]
        if method == "DELETE":
            fake.stack = None
            return {"result": None}
        sha = body["git_commit"] or fake.head
        old = (fake.stack or {}).get("env") or {}
        fake.stack = {"name": "sklep", "compose": WEB, "env": old if body["env"] is None else body["env"], "git": {"path": body["path"], "sha": sha}}
        return {"result": {"sha": sha, "subject": "zmiana"}}

    monkeypatch.setattr("deployra_panel.services.relay.follow_remote_job", follow)
    return fake


FORM = {"name": "sklep", "git_url": URL, "git_branch": "main", "git_token": "tajny-token", "path": "compose.yml", "compose": WEB, "env": "HASLO=x", "git_auto": "1"}


def finished(admin, reply):
    """Czeka na zadanie z odpowiedzi i zwraca jego stan."""
    assert reply.status_code < 400, reply.headers
    return waited(admin, reply.headers["HX-Redirect"].rsplit("/", 1)[1])


def waited(admin, job_id):
    import time

    for _ in range(200):
        job = admin.app.state.panel.jobs.get(job_id)
        if job.done:
            return job.status
        time.sleep(0.02)
    raise AssertionError("zadanie nie skończyło się na czas")


def row(node):
    return stack_rows.find(node.panel, node.id, "local", "sklep")


def create(admin, node, **changes):
    return admin.post(f"{node.url}/git", data={**FORM, **changes})


def test_files_to_choose_from(admin, node):
    found = admin.post(f"{node.url}/git/files", data={"git_url": URL, "git_branch": "main", "git_token": "t"}).json()
    assert [f["path"] for f in found["files"]] == ["compose.yml", "deploy/prod.yml"] and found["files"][0]["example"] == "HASLO=zmien\n"
    assert not found["files"][0]["host"] and "docker.sock" in found["files"][1]["host"][0]
    assert node.sent[-1][2]["git_token"] == "t"
    assert admin.post(f"{node.url}/git/files", data={"git_url": "ftp://x"}).status_code == 400
    assert admin.post(f"{node.url}/git/files", data={}).status_code == 400
    page = admin.get(f"{node.url}/new?source=git").text
    assert "stackGit(" in page and 'name="host"' in page and "stackFile" in page


def test_create_deploys_the_chosen_file(admin, node):
    assert finished(admin, create(admin, node)) == "ok"
    method, path, body = node.sent[-1]
    assert (method, path) == ("PUT", "/api/stacks/sklep/git?ep=local")
    assert body["path"] == "compose.yml" and body["env"] == {"HASLO": "x"} and body["git_token"] == "tajny-token" and body["strict"] and body["git_commit"] is None
    saved = row(node)
    assert saved["git"]["sha"] == A and saved["git"]["auto"] and "tajny-token" not in json.dumps(saved["git"])
    assert "tajny-token" not in str(saved) and stack_git.draft_env(node.panel, saved) is None
    page = admin.get(f"{node.url}/sklep").text
    assert "stack-git from:body" in page and "readonly" in page and 'name="stack_files"' not in page and "/convert" not in page
    card = admin.get(f"{node.url}/sklep/git").text
    assert URL in card and A[:8] in card and f"/hooks/stack/{saved['id']}" in card and "tajny-token" not in card
    assert '<i class="bi bi-git"></i> main' in admin.get(node.url).text
    assert create(admin, node).status_code == 409  # kreator nie podmieni działającego stacka


def test_failed_first_deploy_keeps_the_form(admin, node):
    node.fail = "nie ma pliku"
    assert finished(admin, create(admin, node)) == "error"
    assert row(node)["last_error"] == "nie ma pliku" and stack_git.draft_env(node.panel, row(node)) == {"HASLO": "x"}
    assert "edit=sklep" in admin.get(node.url).text
    assert "edit=sklep" in admin.get(f"{node.url}/sklep").headers["HX-Redirect"]
    page = admin.get(f"{node.url}/new?edit=sklep").text
    assert "HASLO=x" in page and "nie ma pliku" in page and "tajny-token" not in page
    node.fail = None
    assert finished(admin, create(admin, node, edit=row(node)["id"], like=row(node)["id"], git_token="")) == "ok"
    assert node.sent[-1][2]["git_token"] == "tajny-token" and row(node)["last_error"] is None


def test_saved_token_never_goes_to_another_address(admin, node):
    finished(admin, create(admin, node))
    admin.post(f"{node.url}/git/files", data={"git_url": URL, "like": row(node)["id"]})
    assert node.sent[-1][2]["git_token"] == "tajny-token"
    admin.post(f"{node.url}/git/files", data={"git_url": "https://zly.example.com/a/b.git", "like": row(node)["id"]})
    assert node.sent[-1][2]["git_token"] is None


def test_variables_keep_the_commit(admin, node):
    finished(admin, create(admin, node))
    node.head = B
    assert finished(admin, admin.post(f"{node.url}/save", data={"name": "sklep", "compose": "cokolwiek", "env": "HASLO=nowe", "note": "n"})) == "ok"
    body = node.sent[-1][2]
    assert body["git_commit"] == A and body["env"] == {"HASLO": "nowe"} and body["note"] == "n" and "compose" not in body
    assert not row(node)["git"].get("commit")


def sign(admin, node, sha=B, event="push", ref="refs/heads/main", secret=None):
    saved = row(node)
    body = json.dumps({"ref": ref, "after": sha}).encode()
    key = secret or node.panel.sealer.unseal(saved["webhook_secret"])
    headers = {"X-GitHub-Event": event, "X-Hub-Signature-256": "sha256=" + hmac.new(key.encode(), body, hashlib.sha256).hexdigest()}
    return admin.post(f"/hooks/stack/{saved['id']}", content=body, headers=headers)


def test_webhook(admin, node):
    finished(admin, create(admin, node))
    node.head, count = B, len(node.sent)
    assert sign(admin, node, secret="zly").status_code == 403 and admin.post("/hooks/stack/99").status_code == 404
    assert sign(admin, node, event="ping").json()["pong"] and sign(admin, node, event="pull_request").json()["ignored"]
    assert sign(admin, node, ref="refs/heads/dev").json()["ignored"] and sign(admin, node, sha="0" * 40).json()["ignored"]
    assert len(node.sent) == count
    reply = sign(admin, node)
    assert reply.status_code == 202 and waited(admin, reply.json()["job"]) == "ok"
    assert node.sent[-1][2]["env"] is None and row(node)["git"]["sha"] == B and node.stack["env"] == {"HASLO": "x"}
    admin.post(f"{node.url}/sklep/git/auto", data={})
    assert not row(node)["git"]["auto"] and sign(admin, node, sha=C).json()["ignored"]


def test_checking_for_commits(admin, node):
    finished(admin, create(admin, node))
    check = lambda force=False: admin.portal.call(stack_git.check, node.panel, row(node), force)  # noqa: E731
    assert check() is None
    node.head, node.fail = B, "nie wstaje"
    assert waited(admin, check().id) == "error"
    assert check() is None and row(node)["git"]["sha"] == A  # nieudany commit nie wdraża się co kilka minut od nowa
    node.fail, node.head = None, C
    assert waited(admin, check().id) == "ok" and row(node)["git"]["sha"] == C
    assert "HX-Redirect" not in admin.post(f"{node.url}/sklep/git/check").headers


def test_return_to_a_version_stops_auto(admin, node):
    finished(admin, create(admin, node))
    node.head = B
    waited(admin, sign(admin, node).json()["job"])
    node.version = {"id": "1700000000000", "at": 1.7e9, "compose": WEB, "env": {"HASLO": "dawne"}, "sha": A}
    assert finished(admin, admin.post(f"{node.url}/sklep/history/1700000000000/restore")) == "ok"
    assert node.sent[-1][2]["git_commit"] == A and node.sent[-1][2]["env"] == {"HASLO": "dawne"} and row(node)["git"]["commit"] == A
    assert sign(admin, node, sha=C).json()["ignored"]
    assert admin.post(f"{node.url}/sklep/git/check").status_code == 400
    assert finished(admin, admin.post(f"{node.url}/sklep/git/deploy")) == "ok"
    assert row(node)["git"]["commit"] is None and row(node)["git"]["sha"] == B
    node.version["sha"] = None
    assert admin.post(f"{node.url}/sklep/history/1700000000000/restore").status_code == 409


def test_host_access_needs_consent_and_permission(admin, node, client):
    from deployra_common.passwords import hash_password

    wants = {"path": "deploy/prod.yml", "compose": HOST}
    assert create(admin, node, **wants).status_code == 400 and row(node) is None
    assert finished(admin, create(admin, node, **wants, host="1")) == "ok" and node.sent[-1][2]["strict"] is False
    assert waited(admin, sign(admin, node).json()["job"]) == "ok" and node.sent[-1][2]["strict"] is False  # zgoda dotyczy też kolejnych commitów
    admin.app.state.panel.db.insert("users", email="ola@example.com", password_hash=hash_password("haslo-oli-1"), permissions="1", created_at="x", undeletable=0)
    client.post("/login", data={"email": "ola@example.com", "password": "haslo-oli-1"})
    csrf = {"X-CSRF-Token": re.search(r'name="csrf-token" content="([^"]+)"', client.get(node.url, headers={"HX-Request": ""}).text).group(1)}
    assert finished(admin, client.post(f"{node.url}/sklep/git/deploy", headers=csrf)) == "ok" and node.sent[-1][2]["strict"] is True
    edit = {**FORM, **wants, "host": "1", "edit": row(node)["id"], "like": row(node)["id"]}
    assert client.post(f"{node.url}/git", data=edit, headers=csrf).status_code == 400
    assert finished(admin, client.post(f"{node.url}/git", data={**edit, "compose": ""}, headers=csrf)) == "ok"
    assert node.sent[-1][2]["strict"] is True and row(node)["strict"] == 1


def test_bad_input(admin, node):
    for changes in ({"name": "Zła nazwa"}, {"path": "../x.yml"}, {"path": ""}, {"git_url": "plik"}, {"env": "bez znaku"}, {"git_branch": "a b"}):
        assert create(admin, node, **changes).status_code == 400, changes
    assert row(node) is None and node.sent == []
    admin.app.state.panel.db.update("nodes", node.id, info={"version": "5.4.0"})
    assert create(admin, node).status_code == 400 and "6.0.0" in admin.get(f"{node.url}/new?source=git").text
    assert admin.post(f"{node.url}/sklep/git/deploy").status_code == 404


def test_remove_forgets_everything(admin, node):
    finished(admin, create(admin, node))
    assert finished(admin, admin.post(f"{node.url}/sklep/remove")) == "ok"
    assert node.sent[-1][:2] == ("DELETE", "/api/stacks/sklep?volumes=false&ep=local") and row(node) is None


def test_account_gives_token_and_webhook(admin, node, monkeypatch):
    from deployra_panel.services import git_accounts

    panel, calls = node.panel, []
    account = panel.db.insert("git_accounts", provider="github", name="gh", base_url="https://github.com", login="ola", token=panel.sealer.seal("z-konta"), created_at="x")
    panel.db.set_setting("panel_domain", "panel.example.com")

    async def ensure(_panel, _account, repo, url, secret):
        calls.append(("+", repo, url))
        return 7

    async def drop(_panel, _account, repo, hook):
        calls.append(("-", repo, hook))

    async def head(*_):
        return node.head

    monkeypatch.setattr(git_accounts, "ensure_hook", ensure)
    monkeypatch.setattr(git_accounts, "drop_hook", drop)
    monkeypatch.setattr(git_accounts, "head", head)
    finished(admin, create(admin, node, git_token="", git_account=account))
    saved = row(node)
    assert node.sent[-1][2]["git_token"] == "z-konta" and saved["git"]["hook"] == 7 and saved["git_secret"] is None
    assert calls == [("+", "ola/sklep", f"https://panel.example.com/hooks/stack/{saved['id']}")] and git_accounts.in_use(panel, account) == ["sklep"]
    admin.post(f"{node.url}/sklep/git/auto", data={})
    assert calls[-1] == ("-", "ola/sklep", 7) and row(node)["git"]["hook"] is None
    assert create(admin, node, name="inny", git_url="https://gitlab.com/a/b.git", git_account=account).status_code == 400


def test_tick_runs_waiting_commit(admin, node):
    finished(admin, create(admin, node))
    stack_git.update(node.panel, row(node)["id"], pending=B)
    node.head = B
    admin.portal.call(stack_git.tick, node.panel)
    assert waited(admin, row(node)["last_job"]) == "ok" and row(node)["git"]["sha"] == B and not row(node)["git"]["pending"]
    stack_git.update(node.panel, row(node)["id"], checked_at=0)
    node.head = C

    async def poll():
        await stack_git.tick(node.panel)
        await asyncio.sleep(0.3)

    admin.portal.call(poll)
    assert waited(admin, row(node)["last_job"]) == "ok" and row(node)["git"]["sha"] == C
