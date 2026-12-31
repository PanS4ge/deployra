"""Stacki z Gita: wybór pliku compose, układ plików, aktualizacja bez ruszania danych, powrót do poprzedniego commita."""

import os
import subprocess

import pytest

from deployra_backend.services import compose, git_build, stack_git, stacks
from deployra_common.jobs import Job, JobFailed
from deployra_common.schemas import AppSource, StackGitSpec
from test_stacks import Cli, running

WEB = "services:\n  web:\n    image: nginx:1.27\n    volumes: ['./conf:/etc/nginx/conf.d:ro', './dane:/dane']\n"


def git(repo, *args):
    done = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=repo, check=True, capture_output=True, text=True)
    return done.stdout.strip()


def commit(repo, files, subject):
    for name, text in files.items():
        path = repo / name
        if text is None:
            path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8", newline="\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", subject)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "origin"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    commit(root, {"prod/compose.yml": WEB, "prod/conf/a.conf": "jeden", "prod/.env.example": "HASLO=\n", "README.md": "x",
                  "docker-compose.dev.yml": "services:\n  dev:\n    build: .\n", "ci.yml": "jobs: {}\n", "values.yaml": "services: tekst\n"}, "Pierwsza")
    return root


@pytest.fixture
def cli(ctx, monkeypatch):
    fake = Cli(ctx)
    monkeypatch.setattr(compose, "run_streaming", fake)
    for key, value in (("CALM", 0.0), ("LIMIT", 0.05), ("POLL", 0.01)):
        monkeypatch.setattr(stacks, key, value)
    monkeypatch.setattr(StackGitSpec.model_fields["git_url"], "metadata", [])
    return fake


def deploy(ctx, repo, **values):
    job = Job("stack", "x")
    spec = StackGitSpec.model_construct(**{**StackGitSpec(git_url="https://example.com/x", path="prod/compose.yml").model_dump(), "git_url": repo.as_uri(), **values})
    result = stack_git.deploy(job, ctx.config, ctx.config.stacks_dir, "sklep", spec, client=ctx.docker)
    return result, job


def test_finds_every_compose_file_and_its_example_env(ctx, repo):
    source = AppSource.model_construct(git_url=repo.as_uri(), git_branch="nie-ma", git_token=None, git_ssh_key=None)
    found = git_build.composes(ctx.config.data_dir, ctx.config.builds_dir, source)
    assert found["branch"] == "main" and found["branches"] == ["main"] and len(found["sha"]) == 40
    assert [(f["path"], f["services"], f["example"]) for f in found["files"]] == [("docker-compose.dev.yml", ["dev"], ""), ("prod/compose.yml", ["web"], "HASLO=\n")]
    assert "dev:" in found["files"][0]["compose"] and found["files"][1]["compose"] == WEB  # treść pliku, a nie przykładowych zmiennych


def test_files_env_and_paths(ctx, cli, repo):
    result, job = deploy(ctx, repo, env={"HASLO": "a"})
    stack = ctx.config.stacks_dir / "sklep"
    assert result["subject"] == "Pierwsza" and running(ctx) == ["web"]
    assert (stack / "src/prod/conf/a.conf").read_text() == "jeden" and (stack / "compose.yml").read_text() == WEB
    cmd = compose.compose_cmd(stack, "sklep", "ps")
    assert cmd[cmd.index("--project-directory") + 1] == str(stack / "src" / "prod")
    read = compose.read_stack(ctx.config.stacks_dir, "sklep")
    assert read["env"] == {"HASLO": "a"} and read["git"] == {"path": "prod/compose.yml", "sha": result["sha"]}
    assert stacks.versions(ctx.config.stacks_dir, "sklep")[0]["sha"] == result["sha"]


def test_update_keeps_data_and_env(ctx, cli, repo):
    deploy(ctx, repo, env={"HASLO": "a"})
    stack = ctx.config.stacks_dir / "sklep"
    (stack / "src/prod/dane").mkdir()
    (stack / "src/prod/dane/baza.db").write_text("ważne", encoding="utf-8")
    commit(repo, {"prod/conf/a.conf": None, "prod/conf/b.conf": "dwa", "README.md": None}, "Druga")
    result, _ = deploy(ctx, repo)
    assert (stack / "src/prod/dane/baza.db").read_text(encoding="utf-8") == "ważne"
    assert not (stack / "src/prod/conf/a.conf").exists() and (stack / "src/prod/conf/b.conf").exists() and not (stack / "src/README.md").exists()
    assert compose.read_stack(ctx.config.stacks_dir, "sklep")["env"] == {"HASLO": "a"}
    assert "--force-recreate" in cli.calls[-1]  # konfigurację z ./conf kontener czyta dopiero po utworzeniu od nowa
    assert [v["note"] for v in stacks.versions(ctx.config.stacks_dir, "sklep")] == ["Druga", "Pierwsza"]


def test_file_can_become_a_folder(ctx, cli, repo):
    commit(repo, {"prod/x": "plik"}, "Plik")
    deploy(ctx, repo)
    commit(repo, {"prod/x": None}, "Usunięty")
    commit(repo, {"prod/x/y": "katalog"}, "Katalog")
    deploy(ctx, repo)
    assert (ctx.config.stacks_dir / "sklep/src/prod/x/y").read_text() == "katalog"


def test_broken_commit_goes_back_with_its_files(ctx, cli, repo):
    first, _ = deploy(ctx, repo)
    cli.dead.add("zepsuty:1")
    commit(repo, {"prod/compose.yml": WEB.replace("nginx:1.27", "zepsuty:1"), "prod/conf/a.conf": "zły"}, "Zepsuta")
    with pytest.raises(JobFailed):
        deploy(ctx, repo)
    stack = ctx.config.stacks_dir / "sklep"
    assert (stack / "src/prod/conf/a.conf").read_text() == "jeden" and stack_git.info(stack)["sha"] == first["sha"]
    assert compose.read_stack(ctx.config.stacks_dir, "sklep")["compose"] == WEB and running(ctx) == ["web"]


def test_chosen_commit_and_missing_one(ctx, cli, repo):
    first, _ = deploy(ctx, repo)
    commit(repo, {"prod/conf/a.conf": "dwa"}, "Druga")
    deploy(ctx, repo)
    again, _ = deploy(ctx, repo, git_commit=first["sha"])
    assert again == first and (ctx.config.stacks_dir / "sklep/src/prod/conf/a.conf").read_text() == "jeden"
    with pytest.raises(JobFailed, match="0123456789ab"):
        deploy(ctx, repo, git_commit="0123456789abcdef0123456789abcdef01234567")


def test_strict_stack_cannot_reach_the_host(ctx, cli, repo):
    bad = "services:\n  web:\n    image: nginx\n    volumes: ['${KATALOG:-./x}:/x']\n"
    commit(repo, {"prod/compose.yml": bad}, "Zmienna")
    deploy(ctx, repo, strict=True)
    with pytest.raises(JobFailed):
        deploy(ctx, repo, strict=True, env={"KATALOG": "/etc"})
    commit(repo, {"prod/.env": "KATALOG=/root\n"}, "Zmienna w repozytorium")
    count = len(cli.calls)
    with pytest.raises(JobFailed):
        deploy(ctx, repo, strict=True)
    assert len(cli.calls) == count


def test_plain_stack_is_not_replaced_and_missing_file(ctx, cli, repo):
    with pytest.raises(JobFailed, match="nie/ma.yml"):
        deploy(ctx, repo, path="nie/ma.yml")
    compose.write_stack(ctx.config.stacks_dir, "sklep", WEB, {})
    with pytest.raises(JobFailed):
        deploy(ctx, repo)


def test_env_file_next_to_compose_gets_our_variables(ctx, cli, repo):
    commit(repo, {"prod/compose.yml": WEB + "    env_file: .env\n"}, "env_file")
    deploy(ctx, repo, env={"HASLO": "tajne"})
    assert "tajne" in (ctx.config.stacks_dir / "sklep/src/prod/.env").read_text()


@pytest.mark.skipif(os.name == "nt", reason="dowiązania na Windowsie wymagają uprawnień")
def test_links_never_lead_outside(ctx, cli, repo, tmp_path):
    (repo / "prod/zly").symlink_to("/etc/passwd")
    (repo / "prod/dobry").symlink_to("conf/a.conf")
    commit(repo, {}, "Dowiązania")
    deploy(ctx, repo)
    src = ctx.config.stacks_dir / "sklep/src/prod"
    assert not (src / "zly").is_symlink() and (src / "dobry").is_symlink()
    outside = tmp_path / "host"
    outside.mkdir()
    (outside / "a.conf").write_text("host")
    (src / "conf/a.conf").unlink()
    (src / "conf").rmdir()
    (src / "conf").symlink_to(outside)  # podstawione przez kontener
    commit(repo, {"prod/conf/a.conf": "nowe"}, "Zmiana")
    with pytest.raises(JobFailed):
        deploy(ctx, repo)
    assert (outside / "a.conf").read_text() == "host"


@pytest.mark.parametrize("path", ["../x.yml", "/etc/x.yml", "a/../b.yml", "plik.txt", "", "a\\b.yml"])
def test_bad_paths(path):
    with pytest.raises(ValueError):
        StackGitSpec(git_url="https://example.com/x", path=path)
