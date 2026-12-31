"""Deploy z Gita: klon/aktualizacja repozytorium i build obrazu (`docker build`, BuildKit)."""

from __future__ import annotations

import base64
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from deployra_common.detect import detect
from deployra_common.i18n import tr
from deployra_common.jobs import Job, JobFailed

from .compose import run_streaming


REMOTE_TIMEOUT = 90
HISTORY_DEPTH = 1000  # commitów, gdy serwer nie wydaje pojedynczego
MAX_COMPOSE = 512_000
MAX_FOUND = 40
STANDARD = ("compose.yml", "compose.yaml", "docker-compose.yml", "docker-compose.yaml")


def _auth_env(token: str | None) -> dict[str, str]:
    """Token przez zmienne środowiskowe gita (GIT_CONFIG_*), nie w argumentach — linię poleceń widzi każdy w `ps`."""
    if not token:
        return {}
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.extraHeader", "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}"}


def _ssh_env(work: Path, data_dir: Path, ssh_key: str | None) -> dict[str, str]:
    if not ssh_key:
        return {}
    key_path = work / "deploy_key"
    key_path.write_text(ssh_key.strip() + "\n", encoding="utf-8")
    os.chmod(key_path, 0o600)
    known = data_dir / "known_hosts"
    return {
        "GIT_SSH_COMMAND": f"ssh -i {key_path} -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new "
        f"-o UserKnownHostsFile={known}"
    }


def _git(job: Job, args: list[str], cwd: Path | None, env: dict[str, str], token: str | None, shown: str) -> None:
    cmd = ["git", *args]
    run_streaming(job, cmd, cwd=cwd, env={"GIT_TERMINAL_PROMPT": "0", **_auth_env(token), **env}, shown=shown)


def checkout(job: Job, builds_dir: Path, data_dir: Path, slug: str, url: str, branch: str, token: str | None, ssh_key: str | None,
             commit: str | None = None) -> tuple[Path, str]:  # fmt: skip
    """Zwraca (katalog repozytorium, sha). Klon płytki (--depth 1); `commit` — wcześniejsza wersja zamiast końca gałęzi."""
    work = builds_dir / slug
    work.mkdir(parents=True, exist_ok=True)
    repo = work / "repo"
    env = _ssh_env(work, data_dir, ssh_key)
    if (repo / ".git").exists():
        # adres repozytorium mógł się zmienić w ustawieniach aplikacji, a `fetch` bierze go z katalogu
        _git(job, ["remote", "set-url", "origin", url], repo, env, None, f"git remote set-url origin {_safe_url(url)}")
        _git(job, ["fetch", "--depth", "1", "origin", branch], repo, env, token, f"git fetch origin {branch}")
        _git(job, ["checkout", "--force", "FETCH_HEAD"], repo, env, None, "git checkout FETCH_HEAD")
        _git(job, ["clean", "-fdx"], repo, env, None, "git clean -fdx")
    else:
        shutil.rmtree(repo, ignore_errors=True)
        _git(job, ["clone", "--depth", "1", "--branch", branch, url, str(repo)], None, env, token, f"git clone {_safe_url(url)} ({branch})")
    if commit:
        _go_to(job, repo, env, token, branch, commit)
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=False).stdout.strip()
    if not sha:
        raise JobFailed(tr("node.git.no_commit"))
    job.log(f"Commit {sha[:12]}")
    return repo, sha


def _go_to(job: Job, repo: Path, env: dict[str, str], token: str | None, branch: str, commit: str) -> None:
    """Przełącza pobrane repozytorium na wskazany commit. Nie każdy serwer Gita wydaje pojedynczy commit, wtedy pobieramy historię gałęzi."""

    def here() -> bool:
        return subprocess.run(["git", "cat-file", "-e", f"{commit}^{{commit}}"], cwd=repo, capture_output=True, check=False).returncode == 0

    if not here():
        try:
            _git(job, ["fetch", "--depth", "1", "origin", commit], repo, env, token, f"git fetch origin {commit[:12]}")
        except JobFailed:
            _git(job, ["fetch", "--depth", str(HISTORY_DEPTH), "origin", branch], repo, env, token, f"git fetch origin {branch}")
        if not here():
            raise JobFailed(tr("node.git.commit_gone", commit=commit[:12]))
    _git(job, ["checkout", "--force", commit], repo, env, None, f"git checkout {commit[:12]}")
    _git(job, ["clean", "-fdx"], repo, env, None, "git clean -fdx")


def subject(repo: Path) -> str:
    """Pierwsza linia opisu commita, do historii wersji."""
    done = subprocess.run(["git", "log", "-1", "--format=%s"], cwd=repo, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    return done.stdout.strip()[:150] if done.returncode == 0 else ""


def tracked(repo: Path) -> list[str]:
    done = subprocess.run(["git", "ls-files", "-z"], cwd=repo, capture_output=True, check=True)
    return [name for name in done.stdout.decode("utf-8", errors="surrogateescape").split("\0") if name]


def remote_heads(data_dir: Path, builds_dir: Path, url: str, token: str | None, ssh_key: str | None) -> dict[str, Any]:
    """Domyślna gałąź i commity wszystkich gałęzi, bez pobierania plików. Sprawdza też, czy węzeł ma dostęp do repozytorium."""
    with tempfile.TemporaryDirectory(dir=_made(builds_dir), prefix=".git-") as tmp:
        out = _quiet(["ls-remote", "--symref", url, "HEAD", "refs/heads/*"], None, {**_auth_env(token), **_ssh_env(Path(tmp), data_dir, ssh_key)})
    default, branches = None, {}
    for line in out.splitlines():
        left, _, ref = line.partition("\t")
        if left.startswith("ref: refs/heads/") and ref == "HEAD":
            default = left.removeprefix("ref: refs/heads/")
        elif ref.startswith("refs/heads/") and len(branches) < 1000:
            branches[ref.removeprefix("refs/heads/")] = left
    return {"default": default or next(iter(branches), None), "branches": branches}


def inspect(data_dir: Path, builds_dir: Path, source: Any) -> dict[str, Any]:
    """Co jest w repozytorium i jak to uruchomić (`deployra_common.detect`). Klon trafia do katalogu tymczasowego."""
    heads = remote_heads(data_dir, builds_dir, source.git_url, source.git_token, source.git_ssh_key)
    branch = source.git_branch if source.git_branch in heads["branches"] else heads["default"]
    if not branch:
        raise JobFailed(tr("node.git.empty_repo"))
    with tempfile.TemporaryDirectory(dir=_made(builds_dir), prefix=".git-", ignore_cleanup_errors=True) as tmp:
        repo = Path(tmp) / "repo"
        _quiet(["clone", "--quiet", "--depth", "1", "--branch", branch, source.git_url, str(repo)], None,
               {"GIT_LFS_SKIP_SMUDGE": "1", **_auth_env(source.git_token), **_ssh_env(Path(tmp), data_dir, source.git_ssh_key)})  # fmt: skip
        folder = inside(repo, source.build_context)
        if not folder.is_dir():
            raise JobFailed(tr("node.git.no_folder", folder=source.build_context))
        return {"branch": branch, "branches": sorted(heads["branches"]), "found": detect(folder)}


def composes(data_dir: Path, builds_dir: Path, source: Any) -> dict[str, Any]:
    """Pliki compose w repozytorium (bywa ich kilka: produkcja, testy, przykłady) — człowiek wybiera, który wdrożyć."""
    heads = remote_heads(data_dir, builds_dir, source.git_url, source.git_token, source.git_ssh_key)
    branch = source.git_branch if source.git_branch in heads["branches"] else heads["default"]
    if not branch:
        raise JobFailed(tr("node.git.empty_repo"))
    with tempfile.TemporaryDirectory(dir=_made(builds_dir), prefix=".git-", ignore_cleanup_errors=True) as tmp:
        repo = Path(tmp) / "repo"
        _quiet(["clone", "--quiet", "--depth", "1", "--branch", branch, source.git_url, str(repo)], None,
               {"GIT_LFS_SKIP_SMUDGE": "1", **_auth_env(source.git_token), **_ssh_env(Path(tmp), data_dir, source.git_ssh_key)})  # fmt: skip
        return {"branch": branch, "branches": sorted(heads["branches"]), "sha": heads["branches"].get(branch), "files": _compose_files(repo)}


def _compose_files(repo: Path) -> list[dict[str, Any]]:
    from .compose import parse_compose

    names = [n for n in tracked(repo) if n.lower().endswith((".yml", ".yaml")) and "node_modules" not in n.split("/")]
    names.sort(key=lambda n: (n.count("/"), STANDARD.index(n.rsplit("/", 1)[-1]) if n.rsplit("/", 1)[-1] in STANDARD else len(STANDARD), n))
    found: list[dict[str, Any]] = []
    for name in names:
        text = _text(repo, name, MAX_COMPOSE)
        if text is None or "services" not in text:
            continue
        try:
            services = parse_compose(text)["services"]
        except ValueError:
            continue
        if not any(isinstance(s, dict) and (s.get("image") or s.get("build") or s.get("extends")) for s in services.values()):
            continue
        folder = name.rpartition("/")[0]
        beside = [f"{folder}/{n}".lstrip("/") for n in (".env.example", ".env.sample", ".env.dist", "env.example")]
        example = next((sample for sample in (_text(repo, n, 64_000) for n in beside) if sample is not None), "")
        found.append({"path": name, "compose": text, "services": [str(s) for s in services], "example": example})
        if len(found) >= MAX_FOUND:
            break
    return found


def _text(repo: Path, name: str, limit: int) -> str | None:
    path = repo / name
    try:
        if not path.resolve().is_relative_to(repo.resolve()) or not path.is_file() or path.stat().st_size > limit:
            return None
        return path.read_text(encoding="utf-8").replace("\r\n", "\n")
    except (OSError, UnicodeDecodeError):
        return None


def _made(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def _quiet(args: list[str], cwd: Path | None, env: dict[str, str]) -> str:
    """Git bez zadania i logu; błąd z ostatnią linią komunikatu gita (token jest w zmiennych, więc się w nim nie pojawi)."""
    try:
        done = subprocess.run(["git", *args], cwd=cwd, env={**os.environ, "GIT_TERMINAL_PROMPT": "0", **env}, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=REMOTE_TIMEOUT, check=False)  # fmt: skip
    except subprocess.TimeoutExpired:
        raise JobFailed(tr("node.git.timeout")) from None
    if done.returncode:
        lines = [line for line in done.stderr.strip().splitlines() if line.strip()] or ["git"]
        reason = next((line for line in lines if line.startswith(("fatal:", "remote:", "ERROR:"))), lines[-1])
        raise JobFailed(tr("node.git.unreachable", error=re.sub(r"(https?://)[^/@\s]+@", r"\1", reason)[:300]))
    return done.stdout


def _safe_url(url: str) -> str:
    if "@" in url and url.startswith("https://"):
        return "https://" + url.split("@", 1)[1]
    return url


def inside(repo: Path, relative: str) -> Path:
    path = (repo / relative).resolve()
    if path != repo.resolve() and repo.resolve() not in path.parents:
        raise JobFailed(tr("node.git.path_escape", path=repr(relative)))
    return path


def build(
    job: Job, repo: Path, dockerfile: str, context: str, tag: str, env: dict[str, str] | None = None, build_args: dict[str, str] | None = None,
    pull: bool = False,
) -> None:
    dockerfile_path = inside(repo, dockerfile)
    context_path = inside(repo, context)
    if not dockerfile_path.is_file():
        raise JobFailed(tr("node.git.no_dockerfile", file=dockerfile))
    cmd = ["docker", "build", "--progress=plain", *(["--pull"] if pull else []), "-t", tag, "-f", str(dockerfile_path), str(context_path)]
    shown = list(cmd)
    for key, value in (build_args or {}).items():  # wartości trafiają do polecenia, ale nie do logu zadania
        cmd += ["--build-arg", f"{key}={value}"]
        shown += ["--build-arg", f"{key}=***"]
    if build_args:
        job.log(tr("node.git.build_args", names=", ".join(build_args)))
    run_streaming(job, cmd, env={"DOCKER_BUILDKIT": "1", **(env or {})}, shown=" ".join(shown))
