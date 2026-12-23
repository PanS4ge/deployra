"""Konta Git, Git bez Dockerfile, automatyczne wdrażanie i podgląd pull requestów."""

import hashlib
import hmac
import json
import time

import httpx
import pytest
from test_guest import friend  # noqa: F401 — fixture
from test_resources import job_of, make_app, nodes, wait_job  # noqa: F401 — fixture `nodes`

from deployra_panel.services import deploy, git_accounts, git_deploy

REPO = "https://github.com/ada/sklep.git"
A, B, C = "a" * 40, "b" * 40, "c" * 40


class Hub:
    """Atrapa GitHuba: repozytoria, gałęzie, pull requesty i webhooki."""

    def __init__(self):
        self.heads, self.pulls, self.hooks, self.calls, self.down = {"main": A}, [], {}, [], False

    def pull(self, number, branch, sha, repo="ada/sklep", **more):
        self.pulls.append({"number": number, "title": f"Zmiana {number}", "html_url": f"https://github.com/ada/sklep/pull/{number}",
                           "head": {"ref": branch, "sha": sha, "repo": {"full_name": repo}}, **more})  # fmt: skip

    def __call__(self, request):
        path, method = request.url.path, request.method
        self.calls.append((method, path, request.headers.get("authorization")))
        if self.down:
            return httpx.Response(502, json={"message": "awaria"})
        if request.headers.get("authorization") != "Bearer dobry-token":
            return httpx.Response(401, json={"message": "Bad credentials"})
        if path == "/user":
            return httpx.Response(200, json={"login": "ada"})
        if path == "/user/repos":
            return httpx.Response(200, json=[{"full_name": "ada/sklep", "clone_url": REPO, "default_branch": "main", "private": True, "pushed_at": "2026-02"},
                                             {"full_name": "ada/blog", "clone_url": "https://github.com/ada/blog.git", "default_branch": "dev", "pushed_at": "2026-05"}])  # fmt: skip
        if path == "/repos/ada/sklep/pulls":
            return httpx.Response(200, json=self.pulls)
        if path.startswith("/repos/ada/sklep/git/ref/heads/"):
            sha = self.heads.get(path.split("/heads/")[1])
            return httpx.Response(200, json={"object": {"sha": sha}}) if sha else httpx.Response(404, json={"message": "Not Found"})
        if path == "/repos/ada/sklep/hooks" and method == "GET":
            return httpx.Response(200, json=[{"id": i, **h} for i, h in self.hooks.items()])
        if path == "/repos/ada/sklep/hooks":
            self.hooks[len(self.hooks) + 1] = json.loads(request.content)
            return httpx.Response(201, json={"id": len(self.hooks)})
        if path.startswith("/repos/ada/sklep/hooks/"):
            number = int(path.rsplit("/", 1)[1])
            if method == "DELETE":
                self.hooks.pop(number, None)
                return httpx.Response(204)
            self.hooks[number].update(json.loads(request.content))
            return httpx.Response(200, json={"id": number})
        return httpx.Response(404, json={"message": "Not Found"})


@pytest.fixture
def hub(monkeypatch):
    hub = Hub()
    monkeypatch.setattr(git_accounts, "TRANSPORT", httpx.MockTransport(hub))
    git_deploy._LOCKS.clear()
    git_deploy._TASKS.clear()
    return hub


@pytest.fixture
def account(admin, hub):
    response = admin.post("/settings/git", data={"provider": "github", "token": "dobry-token"})
    assert response.status_code == 204, response.headers
    return admin.app.state.panel.db.fetchone("SELECT * FROM git_accounts")


def ready(panel, version="5.2.0"):
    panel.db.execute("UPDATE nodes SET info = ?", [json.dumps({"version": version})])


def git_app(admin, nodes, account=None, **extra):  # noqa: F811
    ready(admin.app.state.panel)
    return make_app(admin, nodes, kind="git", image="", git_url=REPO, git_branch="main", git_mode="runtime", runtime="node-web", container_port="3000",
                    git_account=str(account["id"]) if account else "", **extra)  # fmt: skip


def settle(panel, seconds=10):
    """Czeka, aż skończą się wszystkie wdrożenia i usuwania."""
    deadline = time.time() + seconds
    while time.time() < deadline:
        if not panel.db.fetchall("SELECT id FROM apps WHERE status IN ('new', 'deploying')") and all(j.done for j in panel.jobs._jobs.values()):
            return
        time.sleep(0.05)
    raise AssertionError("zadania nie skończyły się")


def deploys(node):
    return [c[2]["spec"] if "spec" in c[2] else c[2] for c in node.calls if c[0] == "JOB" and c[1] == "/api/apps/deploy"]


def run(admin, function, *args, **kwargs):
    """Uruchamia korutynę w pętli panelu, bo tam żyją jego zadania."""
    return admin.portal.call(lambda: function(*args, **kwargs))


def hook(admin, app, payload, event="push", secret=None, **headers):
    panel, body = admin.app.state.panel, json.dumps(payload).encode()
    secret = secret or panel.sealer.unseal(app["webhook_secret"])
    signature = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return admin.post(f"/hooks/git/{app['id']}", content=body, headers={"X-GitHub-Event": event, "X-Hub-Signature-256": signature, **headers})


# --- konta ---------------------------------------------------------------------------------------------------


def test_account_is_checked_and_sealed(admin, hub, account):
    panel = admin.app.state.panel
    assert account["login"] == "ada" and account["base_url"] == "https://github.com" and "dobry-token" not in account["token"]
    page = admin.get("/settings/git").text
    assert "ada" in page and "dobry-token" not in page
    assert admin.post("/settings/git", data={"provider": "github", "token": "zly"}).status_code == 400
    for bad in ({"provider": "gitea"}, {"provider": "gitea", "base_url": "file:///etc"}, {"provider": "svn"}, {"provider": "github", "token": ""}):
        assert admin.post("/settings/git", data={"token": "dobry-token", **bad}).status_code == 400
    assert panel.db.fetchone("SELECT COUNT(*) AS n FROM git_accounts")["n"] == 1
    found = admin.get("/git/repos", params={"account": account["id"]}).json()
    assert [r["name"] for r in found] == ["ada/blog", "ada/sklep"] and found[1]["private"]
    assert [r["name"] for r in admin.get("/git/repos", params={"account": account["id"], "q": "SKL"}).json()] == ["ada/sklep"]


@pytest.mark.parametrize("base, url, repo", [
    ("https://github.com", REPO, "ada/sklep"), ("https://github.com", "git@github.com:ada/sklep.git", "ada/sklep"),
    ("https://github.com", "https://github.com.evil.example/ada/sklep.git", None), ("https://github.com", "https://evil.example/ada/sklep", None),
    ("https://github.com", "http://github.com/ada/sklep", None), ("https://github.com", "https://github.com:8443/ada/sklep", None),
    ("https://git.example.com/gitea", "https://git.example.com/gitea/ada/sklep.git", "ada/sklep"), ("https://git.example.com/gitea", "https://git.example.com/ada/sklep", None),
    ("https://gitlab.com", "https://gitlab.com/firma/zespol/sklep.git", "firma/zespol/sklep"), ("https://github.com", "https://github.com/ada/../x", None),
])  # fmt: skip
def test_token_goes_only_to_its_own_server(base, url, repo):
    assert git_accounts.repo_of({"base_url": base}, url) == repo


# --- Git bez Dockerfile -------------------------------------------------------------------------------------------


def test_runtime_from_repository(admin, nodes, hub, account):  # noqa: F811
    panel = admin.app.state.panel
    app = git_app(admin, nodes, account, build_context="sklep", start_command="node start.js", install_command="npm ci")
    spec, _ = deploy.load(panel, app)
    assert (app["kind"], spec.source.kind, spec.source.runtime, spec.source.git_url, spec.source.build_context) == ("runtime", "runtime", "node-web", REPO, "sklep")
    sent = deploys(nodes[1])[-1]["source"]
    assert sent["git_token"] == "dobry-token" and sent["start_command"] == "node start.js"  # token konta dołożony dopiero przy wysyłce
    assert spec.source.git_token is None
    assert admin.post(f"/apps/{app['id']}/upload", files={"file": ("a.zip", b"PK")}).status_code == 400
    page = admin.get(f"/apps/{app['id']}/edit").text
    assert "kind: 'git', gmode: 'runtime'" in page and 'name="kind" value="git"' in page
    data = {"kind": "git", "git_mode": "static", "git_url": REPO, "git_branch": "main", "git_static_dir": "public", "name": "Web", "domains": "web.example.com", "decision": "save"}
    assert admin.post(f"/apps/{app['id']}/edit", data=data).status_code in (200, 204)
    app = panel.db.get("apps", app["id"])
    assert app["kind"] == "git" and deploy.load(panel, app)[0].source.git_static_dir == "public"


def test_old_node_is_not_sent_a_repository(admin, nodes, hub):  # noqa: F811
    panel = admin.app.state.panel
    app = git_app(admin, nodes)
    ready(panel, "5.1.0")
    before = len(deploys(nodes[1]))
    job = wait_job(panel, job_of(admin.post(f"/apps/{app['id']}/deploy")))
    assert job.status == "error" and "5.2.0" in "\n".join(map(str, job.lines)) + str(job.error) and len(deploys(nodes[1])) == before


def test_inspect_uses_the_stored_token_only_for_the_same_repository(admin, nodes, hub, account):  # noqa: F811
    panel = admin.app.state.panel
    app = git_app(admin, nodes, None, git_token="wlasny")
    asked = []

    async def post(path, json=None, **_):
        asked.append((path, json))
        return {"branch": "main", "branches": ["main"], "found": None}

    nodes[1].post = post
    base = {"node_id": "1", "git_branch": "main", "app_id": str(app["id"])}
    assert admin.post("/git/inspect", data={**base, "git_url": REPO}).json()["branches"] == ["main"]
    admin.post("/git/inspect", data={**base, "git_url": "https://evil.example/ada/sklep.git", "git_account": str(account["id"])})
    admin.post("/git/inspect", data={"node_id": "1", "git_url": REPO, "git_account": str(account["id"])})
    assert [a[1]["git_token"] for a in asked] == ["wlasny", None, "dobry-token"]
    assert admin.post("/git/inspect", data={**base, "git_url": "--upload-pack=x"}).status_code == 400
    ready(panel, "5.1.0")
    assert "5.2.0" in admin.post("/git/inspect", data={**base, "git_url": REPO}).json()["error"]


# --- automatyczne wdrażanie ------------------------------------------------------------------------------------------


def test_connecting_creates_the_webhook(admin, nodes, hub, account):  # noqa: F811
    panel = admin.app.state.panel
    app = git_app(admin, nodes, account, git_auto="1")
    run(admin, git_deploy.connect, panel, app["id"])
    assert len(hub.hooks) == 1  # drugie podłączenie poprawia ten sam webhook
    made = hub.hooks[1]
    assert made["config"]["url"] == f"https://deploy.example.com/hooks/git/{app['id']}" and made["config"]["secret"] == panel.sealer.unseal(app["webhook_secret"])
    assert "pull_request" in made["events"]
    card = admin.get(f"/apps/{app['id']}/git").text
    assert "dobry-token" not in card and REPO in card
    assert admin.post(f"/apps/{app['id']}/git", data={"git_account": str(account["id"])}).status_code == 200  # wyłączone: webhook znika
    assert not hub.hooks and git_deploy.settings(panel.db.get("apps", app["id"]))["auto"] is False


def test_push_deploys_only_the_right_branch(admin, nodes, hub, account):  # noqa: F811
    panel = admin.app.state.panel
    app = git_app(admin, nodes, account, git_auto="1")
    settle(panel)
    count = len(deploys(nodes[1]))
    assert hook(admin, app, {"ref": "refs/heads/main", "after": B}, secret="inny").status_code == 403
    assert hook(admin, app, {}, "ping").json()["pong"]
    for payload in ({"ref": "refs/heads/inna", "after": B}, {"ref": "refs/heads/main", "after": "0" * 40}):
        assert "ignored" in hook(admin, app, payload).json()
    assert len(deploys(nodes[1])) == count
    assert hook(admin, app, {"ref": "refs/heads/main", "after": B}).status_code == 202
    settle(panel)
    conf = git_deploy.settings(panel.db.get("apps", app["id"]))
    assert len(deploys(nodes[1])) == count + 1 and conf["sha"] == B and conf["hook_ok_at"]
    git_deploy.update(panel, app["id"], auto=False)
    assert "ignored" in hook(admin, app, {"ref": "refs/heads/main", "after": C}).json()


def test_gitlab_push(admin, nodes, hub):  # noqa: F811
    panel = admin.app.state.panel
    app = git_app(admin, nodes, git_auto="1")
    settle(panel)
    secret = panel.sealer.unseal(app["webhook_secret"])
    send = lambda token: admin.post(f"/hooks/git/{app['id']}", json={"ref": "refs/heads/main", "after": B}, headers={"X-Gitlab-Token": token, "X-Gitlab-Event": "Push Hook"})  # noqa: E731
    assert send("zly").status_code == 403 and send(secret).status_code == 202
    settle(panel)


def test_polling_finds_new_commits(admin, nodes, hub, account):  # noqa: F811
    panel = admin.app.state.panel
    app = git_app(admin, nodes, account, git_auto="1")
    settle(panel)

    def look():
        git_deploy.update(panel, app["id"], checked_at=0)
        run(admin, git_deploy.check, panel, panel.db.get("apps", app["id"]))
        settle(panel)
        return git_deploy.settings(panel.db.get("apps", app["id"]))

    count = len(deploys(nodes[1]))
    assert look()["sha"] == A and len(deploys(nodes[1])) == count  # pierwszy odczyt tylko zapamiętuje
    hub.heads["main"] = B
    assert look()["sha"] == B and len(deploys(nodes[1])) == count + 1
    hub.down = True
    assert look()["poll_error"] and len(deploys(nodes[1])) == count + 1
    hub.down, hub.heads = False, {}
    assert look()["poll_error"] is None and len(deploys(nodes[1])) == count + 1  # skasowana gałąź niczego nie wdraża


def test_push_during_deploy_waits_its_turn(admin, nodes, hub, account, monkeypatch):  # noqa: F811
    panel = admin.app.state.panel
    app = git_app(admin, nodes, account, git_auto="1")
    settle(panel)
    count = len(deploys(nodes[1]))
    monkeypatch.setattr(git_deploy, "_busy", lambda *_: True)
    assert hook(admin, app, {"ref": "refs/heads/main", "after": B}).json()["queued"]
    assert git_deploy.settings(panel.db.get("apps", app["id"]))["pending"] == B and len(deploys(nodes[1])) == count
    monkeypatch.setattr(git_deploy, "_busy", lambda *_: False)
    run(admin, git_deploy.tick, panel)
    settle(panel)
    conf = git_deploy.settings(panel.db.get("apps", app["id"]))
    assert len(deploys(nodes[1])) == count + 1 and conf["sha"] == B and not conf["pending"]


def test_old_apps_keep_their_webhook(admin, nodes, hub):  # noqa: F811
    panel = admin.app.state.panel
    app = git_app(admin, nodes)
    panel.db.update("apps", app["id"], git=None)
    count = len(deploys(nodes[1]))
    assert hook(admin, app, {"ref": "refs/heads/main", "after": B}).json()["job"]
    settle(panel)
    assert len(deploys(nodes[1])) == count + 1 and panel.db.get("apps", app["id"])["git"] is None


# --- podgląd pull requestów -----------------------------------------------------------------------------------------------


@pytest.fixture
def previewed(admin, nodes, hub, account):  # noqa: F811
    panel = admin.app.state.panel
    app = git_app(admin, nodes, account, env="URL=https://web.example.com/api\nHASLO=prawdziwe\nPOCZTA=a@notweb.example.com", volumes="dane:/app/dane")
    panel.db.update("sites", app["site_id"], guard={"countries": ["PL"], "mode": "allow"})
    data = {"git_account": str(account["id"]), "previews": "1", "domain": "*.example.com", "env": "HASLO=testowe"}
    assert admin.post(f"/apps/{app['id']}/git", data=data).status_code == 200
    settle(panel)
    return app


def sync(admin, app):
    run(admin, git_deploy.sync_previews, admin.app.state.panel, app["id"])
    settle(admin.app.state.panel)
    return git_deploy.previews(admin.app.state.panel, app["id"])


def test_preview_appears_updates_and_disappears(admin, nodes, hub, previewed):  # noqa: F811
    panel = admin.app.state.panel
    hub.pull(7, "nowy-koszyk", B)
    hub.pull(8, "obcy", C, repo="mallory/sklep")
    rows = sync(admin, previewed)
    assert [(r["slug"], r["domains"]) for r in rows] == [("web-pr7", ["web-pr7.example.com"])]  # forka nie uruchamiamy
    spec, _ = deploy.load(panel, rows[0])
    assert spec.source.git_branch == "nowy-koszyk" and spec.volumes == [] and spec.env["DEPLOYRA_PREVIEW"] == "7"
    assert spec.env["HASLO"] == "testowe" and spec.env["URL"] == "https://web-pr7.example.com/api" and spec.env["POCZTA"] == "a@notweb.example.com"
    site = panel.db.get("sites", rows[0]["site_id"])
    assert site["guard"] == {"countries": ["PL"], "mode": "allow"} and rows[0]["sleep"]["mode"] == "on"
    assert deploys(nodes[1])[-1]["source"]["git_token"] == "dobry-token"
    count = len(deploys(nodes[1]))
    assert len(sync(admin, previewed)) == 1 and len(deploys(nodes[1])) == count  # bez zmian = bez wdrożenia
    hub.pulls[0]["head"]["sha"] = C
    assert sync(admin, previewed)[0]["preview"]["sha"] == C and len(deploys(nodes[1])) == count + 1
    assert "web-pr7.example.com" in admin.get(f"/apps/{previewed['id']}/git").text and admin.get(f"/apps/{rows[0]['id']}/git").status_code == 200
    hub.pulls.clear()
    assert sync(admin, previewed) == [] and not panel.db.get("sites", site["id"])


def test_broken_api_does_not_remove_previews(admin, nodes, hub, previewed):  # noqa: F811
    hub.pull(7, "nowy", B)
    assert len(sync(admin, previewed)) == 1
    hub.down = True
    with pytest.raises(git_accounts.GitError):
        run(admin, git_deploy.sync_previews, admin.app.state.panel, previewed["id"])
    assert len(git_deploy.previews(admin.app.state.panel, previewed["id"])) == 1


def test_preview_limit_and_removal_with_the_app(admin, nodes, hub, previewed):  # noqa: F811
    panel = admin.app.state.panel
    for number in range(1, 9):
        hub.pull(number, f"zmiana-{number}", B)
    rows = sync(admin, previewed)
    assert len(rows) == git_deploy.MAX_PREVIEWS and {r["preview"]["number"] for r in rows} == {4, 5, 6, 7, 8}
    assert hub.hooks
    response = admin.post(f"/apps/{previewed['id']}/remove", data={"delete_data": "1"})
    assert wait_job(panel, response.headers["HX-Redirect"].rsplit("/", 1)[1]).status == "ok"
    assert not hub.hooks and not panel.db.fetchall("SELECT id FROM apps")


def test_previews_need_an_account_and_a_domain(admin, nodes, hub, account):  # noqa: F811
    panel = admin.app.state.panel
    app = git_app(admin, nodes)
    assert admin.post(f"/apps/{app['id']}/git", data={"previews": "1", "domain": "example.com"}).status_code == 400
    assert admin.post(f"/apps/{app['id']}/git", data={"previews": "1", "domain": "../x", "git_account": str(account["id"])}).status_code == 400
    other = panel.db.insert("git_accounts", name="Inne", provider="gitea", base_url="https://git.example.com", token=panel.sealer.seal("x"), login="x", created_at="")
    assert admin.post(f"/apps/{app['id']}/git", data={"auto": "1", "git_account": str(other)}).status_code == 400
    assert not git_deploy.settings(panel.db.get("apps", app["id"]))["previews"]


# --- konta znajomych -------------------------------------------------------------------------------------------------------


def test_friend_cannot_reach_git_accounts(admin, friend, nodes, hub, account):  # noqa: F811
    client, _ = friend
    ready(admin.app.state.panel)
    before = len(hub.calls)
    for response in (client.get("/settings/git"), client.get("/git/repos", params={"account": account["id"]}), client.post("/git/inspect", data={"node_id": "1", "git_url": REPO}),
                     client.post("/settings/git", data={"provider": "github", "token": "dobry-token"})):  # fmt: skip
        assert (response.status_code == 403 or response.headers.get("HX-Redirect") == "/servers") and "ada" not in response.text
    assert len(hub.calls) == before


def test_friend_runs_a_repository_without_dockerfile(admin, friend, nodes, hub):  # noqa: F811
    client, _ = friend
    panel = admin.app.state.panel
    ready(panel)
    form = {"name": "Sklep", "kind": "git", "git_mode": "runtime", "runtime": "node-web", "container_port": "3000", "git_url": REPO, "git_branch": "main", "label": "sklep", "zone": "example.com"}
    assert client.post("/servers/new", data={**form, "git_url": "http://10.0.0.1/x.git"}).status_code == 400  # ta sama kontrola adresu
    response = client.post("/servers/new", data=form)
    assert response.status_code == 204, response.headers
    settle(panel)
    app = panel.db.fetchone("SELECT * FROM apps")
    spec, _ = deploy.load(panel, app)
    assert app["kind"] == "runtime" and spec.source.git_url == REPO and spec.network

