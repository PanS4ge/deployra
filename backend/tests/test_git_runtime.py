"""Git bez Dockerfile: rozpoznawanie aplikacji, wdrożenie środowiska z repozytorium i zepsuty commit."""

import json
import subprocess
from types import SimpleNamespace

import pytest

from deployra_backend.services import git_build
from deployra_common.detect import detect
from deployra_common.jobs import JobFailed
from deployra_common.schemas import AppSpec


def write(root, files):
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text if isinstance(text, str) else json.dumps(text), encoding="utf-8")


def git(repo, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=repo, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "origin"
    root.mkdir()
    git(root, "init", "-q", "-b", "trunk")
    return root


def commit(repo, files, message="x"):
    write(repo, files)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", message)


@pytest.mark.parametrize("files,expected", [
    ({"Dockerfile": "FROM x\nEXPOSE 4000\n", "package.json": {}}, {"mode": "dockerfile", "port": 4000}),
    ({"package.json": {"scripts": {"build": "next build", "start": "next start"}, "dependencies": {"next": "15"}}}, {"runtime": "node-build", "port": 3000}),
    ({"package.json": {"scripts": {"start": "node server.js"}, "dependencies": {"express": "4"}}}, {"runtime": "node-web"}),
    ({"package.json": {"scripts": {"start": "node src/bot.js"}, "dependencies": {"discord.js": "14"}}, "src/bot.js": ""},
     {"runtime": "node-script", "entry": "src/bot.js", "port": None}),
    ({"requirements.txt": "fastapi\nuvicorn\n", "main.py": "app = FastAPI()\n"}, {"runtime": "python-fastapi"}),
    ({"requirements.txt": "Flask==3\ngunicorn\n", "src/app.py": "app = Flask(__name__)\n"}, {"runtime": "python-flask", "entry": "src/app.py"}),
    ({"requirements.txt": "django\ngunicorn", "manage.py": ""}, {"runtime": "python-django"}),
    ({"requirements.txt": "discord.py", "bot.py": ""}, {"runtime": "python-script", "entry": "bot.py", "port": None}),
    ({"index.php": "<?php"}, {"runtime": "php", "port": 80}),
    ({"go.mod": "module x"}, {"runtime": "go"}),
    ({"Cargo.toml": ""}, {"runtime": "rust"}),
    ({"public/index.html": "x"}, {"mode": "static", "static_dir": "public"}),
])  # fmt: skip
def test_repository_is_recognised(tmp_path, files, expected):
    write(tmp_path, files)
    found = detect(tmp_path)
    assert {k: found.get(k) for k in expected} == expected
    if found["mode"] == "runtime":  # wynik musi przejść przez zwykłą walidację aplikacji
        source = {"kind": "runtime", **{k: found[k] for k in ("runtime", "entry", "start_command", "install_command") if found.get(k)}}
        AppSpec.model_validate({"slug": "x", "source": source, "container_port": found["port"]})


def test_missing_server_single_page_app_and_laravel_get_commands(tmp_path):
    write(tmp_path / "flask", {"requirements.txt": "flask\n", "app.py": "api = Flask(__name__)\n"})
    found = detect(tmp_path / "flask")
    assert "gunicorn" in found["install_command"] and "app:api" in found["start_command"]
    write(tmp_path / "spa", {"package.json": {"scripts": {"build": "vite build", "dev": "vite"}, "devDependencies": {"vite": "6"}}})
    assert "serve" in detect(tmp_path / "spa")["start_command"] and "dist" in detect(tmp_path / "spa")["start_command"]
    write(tmp_path / "laravel", {"composer.json": {}, "public/index.php": "<?php", "package.json": {"devDependencies": {"vite": "6"}, "scripts": {"build": "x"}}})
    found = detect(tmp_path / "laravel")
    assert found["runtime"] == "php" and "/var/www/html/public" in found["start_command"]
    (tmp_path / "puste").mkdir()
    write(tmp_path / "puste", {"README.md": "x"})
    assert detect(tmp_path / "puste") is None


def test_inspect_uses_default_branch_and_lists_the_rest(tmp_path, repo):
    commit(repo, {"site/index.php": "<?php"})
    git(repo, "branch", "nowe")
    source = SimpleNamespace(git_url=repo.as_uri(), git_branch="main", git_token=None, git_ssh_key=None, build_context="site")
    result = git_build.inspect(tmp_path, tmp_path / "builds", source)
    assert result["branch"] == "trunk" and result["branches"] == ["nowe", "trunk"] and result["found"]["runtime"] == "php"
    assert not list((tmp_path / "builds").iterdir())  # nic nie zostaje na dysku
    heads = git_build.remote_heads(tmp_path, tmp_path / "builds", repo.as_uri(), None, None)
    assert len(heads["branches"]["trunk"]) == 40
    source.build_context = "brak"
    with pytest.raises(JobFailed):
        git_build.inspect(tmp_path, tmp_path / "builds", source)


def test_unreachable_repository_is_a_readable_error(api, tmp_path):
    with pytest.raises(JobFailed) as exc:
        git_build.remote_heads(tmp_path, tmp_path / "builds", (tmp_path / "nie-ma").as_uri(), None, None)
    assert "fatal" in str(exc.value)
    assert api.request("POST", "/api/git/inspect", json={"kind": "git", "git_url": "file:///etc"}).status_code == 422


def deploy(api, spec):
    return api.wait_job(api.request("POST", "/api/apps/deploy", json=spec).json()["job"]["id"])


def test_deploy_from_git_keeps_data_and_survives_a_broken_commit(api, ctx, repo, monkeypatch):
    real = git_build.checkout
    monkeypatch.setattr(git_build, "checkout", lambda job, b, d, slug, url, branch, *rest: real(job, b, d, slug, repo.as_uri(), "trunk", *rest))
    commit(repo, {"app.py": "app = 1\n", "requirements.txt": "flask\n", "old.py": "", "data/seed.txt": "z repozytorium"})
    spec = {"slug": "web", "source": {"kind": "runtime", "runtime": "python-flask", "git_url": "https://example.com/r.git", "git_branch": "trunk"}}
    result = deploy(api, spec)
    assert result["job"]["status"] == "ok", result["lines"]
    root = ctx.config.sites_dir / "web"
    assert (root / "app.py").read_text() == "app = 1\n" and not (root / ".git").exists()
    record = ctx.state.get("apps")["web"]
    assert record["kind"] == "runtime" and len(record["sha"]) == 40
    # instalacja działa w plikach nowej wersji, ale na trwałych danych aplikacji
    binds = ctx.docker.api.oneoff_runs[0]["binds"]
    assert binds[str(root / "data")]["bind"] == "/app/data" and str(root) not in binds

    (root / "data" / "seed.txt").write_text("dane użytkownika", encoding="utf-8")
    (repo / "old.py").unlink()
    commit(repo, {"app.py": "app = 2\n"})
    assert deploy(api, spec)["job"]["status"] == "ok"
    assert (root / "app.py").read_text() == "app = 2\n" and not (root / "old.py").exists()
    assert (root / "data" / "seed.txt").read_text(encoding="utf-8") == "dane użytkownika"

    commit(repo, {"app.py": "app = 3\n"})
    monkeypatch.setattr(ctx.docker.api, "wait", lambda *a, **k: {"StatusCode": 1})
    assert deploy(api, spec)["job"]["status"] == "error"
    assert (root / "app.py").read_text() == "app = 2\n"  # działająca wersja zostaje
    assert not [p.name for p in ctx.config.sites_dir.iterdir() if p.name.startswith((".new-", ".old-"))]


def test_composer_runs_only_when_the_repository_needs_it(api, ctx, repo, monkeypatch):
    real = git_build.checkout
    monkeypatch.setattr(git_build, "checkout", lambda job, b, d, slug, url, branch, *rest: real(job, b, d, slug, repo.as_uri(), "trunk", *rest))
    commit(repo, {"index.php": "<?php"})
    spec = {"slug": "shop", "source": {"kind": "runtime", "runtime": "php", "git_url": "https://example.com/r.git", "git_branch": "trunk"}}
    assert deploy(api, spec)["job"]["status"] == "ok" and not ctx.docker.api.oneoff_runs
    commit(repo, {"composer.json": "{}"})
    assert deploy(api, spec)["job"]["status"] == "ok"
    assert ctx.docker.api.oneoff_runs[0]["image"] == "composer:2"


def test_return_to_an_earlier_commit(api, ctx, repo, monkeypatch):
    real = git_build.checkout
    monkeypatch.setattr(git_build, "checkout", lambda job, b, d, slug, url, branch, *rest: real(job, b, d, slug, repo.as_uri(), "trunk", *rest))
    commit(repo, {"app.py": "app = 1\n"})
    source = {"kind": "runtime", "runtime": "python-script", "git_url": "https://example.com/r.git", "git_branch": "trunk"}
    first = deploy(api, {"slug": "bot", "source": source})["job"]["result"]
    assert len(first["sha"]) == 40 and first["subject"]
    commit(repo, {"app.py": "app = 2\n"})
    second = deploy(api, {"slug": "bot", "source": source})["job"]["result"]
    assert second["sha"] != first["sha"]
    back = deploy(api, {"slug": "bot", "source": {**source, "git_commit": first["sha"]}})
    assert back["job"]["result"]["sha"] == first["sha"], back["lines"]
    assert (ctx.config.sites_dir / "bot" / "app.py").read_text() == "app = 1\n"
    assert api.request("POST", "/api/apps/deploy", json={"slug": "bot", "source": {**source, "git_commit": "--upload-pack=x"}}).status_code == 422
