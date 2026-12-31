"""Stack z repozytorium Git: pliki z commita trafiają do katalogu stacka, a wskazany plik staje się jego compose.yml.

Układ na dysku: `<stack>/compose.yml` (kopia wybranego pliku), `<stack>/src/` (pliki repozytorium) i `<stack>/.deployra-git.json`.
Compose liczy ścieżki względne od katalogu, w którym plik leży w repozytorium, więc `build: .`, `./conf` i `../wspolne` działają
tak samo jak po zwykłym `git clone`. W `src/` lądują też dane kontenerów (`./dane:/data`), dlatego pliki kopiujemy i usuwamy
pojedynczo: ruszamy tylko to, co jest albo było w repozytorium.
"""

from __future__ import annotations

import filecmp
import json
import os
import shutil
import stat
from pathlib import Path
from typing import Any

import yaml

from deployra_common import hostaccess
from deployra_common.i18n import tr
from deployra_common.jobs import Job, JobFailed
from deployra_common.schemas import StackGitSpec, StackSpec

from . import compose, git_build, stack_uploads, stacks


def source_dir(endpoint: str, name: str) -> str:
    """Nazwa katalogu klona; identyfikator aplikacji nie zaczyna się od „_”, więc się z nim nie pomyli."""
    return f"_stack-{endpoint}-{name}"


def info(stack_dir: Path) -> dict[str, Any]:
    try:
        data = json.loads((stack_dir / compose.GIT_FILE).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _parent_ok(root: Path, relative: str) -> bool:
    """Czy po drodze nie ma dowiązania: kontener ze swoim `./dane` nie może wskazać nam pliku hosta."""
    folder = root
    for part in relative.split("/")[:-1]:
        folder = folder / part
        if folder.is_symlink() or not folder.is_dir():
            return False
    return True


def sync(job: Job, repo: Path, target: Path, before: list[str]) -> tuple[list[str], set[str]]:
    """Pliki commita → `target`. Zwraca (pliki z repozytorium, zmienione ścieżki)."""
    if target.is_symlink():
        target.unlink()
    target.mkdir(parents=True, exist_ok=True)
    base, wanted, changed = repo.resolve(), {}, set()
    for name in git_build.tracked(repo):
        source = repo / name
        try:
            mode = source.lstat().st_mode
        except OSError:
            continue
        if stat.S_ISDIR(mode):  # podmoduł: w repozytorium jest sam wskaźnik
            job.log(tr("node.stackgit.submodule", name=name))
        elif stat.S_ISLNK(mode) and not (source.resolve().is_relative_to(base) and source.exists()):
            job.log(tr("node.stackgit.bad_link", name=name))
        else:
            wanted[name] = mode
    changed |= {name for name in set(before) - set(wanted) if _drop(target, name)}  # najpierw: plik mógł się zmienić w katalog
    changed |= {name for name, mode in wanted.items() if _place(repo / name, target, name, mode)}
    return list(wanted), changed


def _drop(target: Path, name: str) -> bool:
    if not _parent_ok(target, name):
        return False
    old = target / name
    gone = old.is_symlink() or old.is_file()
    if gone:
        old.unlink()
    for folder in [p for p in old.relative_to(target).parents if p.name]:
        try:
            (target / folder).rmdir()  # tylko pusty
        except OSError:
            break
    return gone


def _place(source: Path, target: Path, name: str, mode: int) -> bool:
    """Kopiuje plik, jeśli się różni. Czy coś zmienił."""
    place = stack_uploads.open_target(target, tuple(name.split("/")), keep_link=True)
    if stat.S_ISLNK(mode):
        link = os.readlink(source)
        if place.is_symlink() and os.readlink(place) == link:
            return False
        place.unlink(missing_ok=True)
        place.symlink_to(link)
        return True
    if place.is_symlink():
        place.unlink()
    executable = bool(mode & 0o100)
    if place.exists() and filecmp.cmp(source, place, shallow=False) and bool(place.stat().st_mode & 0o100) == executable:
        return False
    with open(source, "rb") as src, open(place, "wb") as dst:  # ten sam plik, nie nowy: kontener ma go zamontowanego
        shutil.copyfileobj(src, dst, 1 << 20)
    os.chmod(place, 0o755 if executable else 0o644)
    return True


def mounted(text: str, folder: str) -> set[str]:
    """Ścieżki w repozytorium, które kontenery montują wprost (konfiguracja): ich zmianę zobaczy dopiero nowy kontener."""
    try:
        data = compose.parse_compose(text)
    except ValueError:
        return set()
    sources = []
    for service in data["services"].values():
        for volume in (service.get("volumes") or []) if isinstance(service, dict) else []:
            sources.append(str(volume.get("source") or "") if isinstance(volume, dict) else str(volume).partition(":")[0])
    for kind in ("configs", "secrets"):
        for item in (data.get(kind) or {}).values() if isinstance(data.get(kind), dict) else []:
            sources.append(str(item.get("file") or "") if isinstance(item, dict) else "")
    out = set()
    for source in sources:
        if source.startswith("."):
            path = os.path.normpath(os.path.join(folder, source)).replace(os.sep, "/")
            if not path.startswith(".."):
                out.add("" if path == "." else path)
    return out


def _touches(changed: set[str], paths: set[str]) -> bool:
    return any(not p or c == p or c.startswith(p + "/") for p in paths for c in changed)


def _write_info(stack_dir: Path, data: dict[str, Any]) -> None:
    temp = stack_dir / f"{compose.GIT_FILE}.tmp"
    temp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(temp, stack_dir / compose.GIT_FILE)


def _lay(job: Job, stack_dir: Path, repo: Path, sha: str, spec: StackGitSpec, text: str) -> None:
    """Układa pliki commita w katalogu stacka i zapisuje, z czego powstały."""
    known = info(stack_dir)
    listed, changed = sync(job, repo, stack_dir / compose.SOURCE_DIR, known.get("files") or [])
    folder = spec.path.rpartition("/")[0]
    _write_info(stack_dir, {"dir": folder, "path": spec.path, "sha": sha, "files": listed})
    if known and _touches(changed, mounted(text, folder)):
        (stack_dir / compose.CHANGED_FILE).touch()
    job.log(tr("node.stackgit.files", count=len(listed), changed=len(changed)))


def _compose_text(repo: Path, path: str) -> str:
    file = git_build.inside(repo, path)
    if not file.is_file():
        raise JobFailed(tr("node.stackgit.no_file", path=path))
    if file.stat().st_size > git_build.MAX_COMPOSE:
        raise JobFailed(tr("node.stackgit.too_big", path=path))
    try:
        text = file.read_text(encoding="utf-8").replace("\r\n", "\n")
        compose.parse_compose(text)
    except (ValueError, yaml.YAMLError) as exc:
        raise JobFailed(f"{path}: {exc}") from exc
    return text


def deploy(job: Job, cfg: Any, root: Path, name: str, spec: StackGitSpec, *, endpoint: str = "local", env: dict[str, str] | None = None,
           client: Any = None) -> dict[str, Any]:  # fmt: skip
    """Pobiera commit i wdraża go jak każdą zmianę stacka: pod obserwacją, z historią i powrotem, gdy nowa wersja nie wstaje."""
    stack_dir = root / compose.check_name(name)
    before = info(stack_dir)
    try:
        current = compose.read_stack(root, name)
    except FileNotFoundError:
        current = {"env": {}}
    else:
        if not before:  # zwykły stack: jego `./dane` leżą gdzie indziej, więc po cichu zacząłby od pustych
            raise JobFailed(tr("node.stackgit.exists", name=name))
    folder = source_dir(endpoint, name)

    def get(commit: str | None) -> tuple[Path, str]:
        return git_build.checkout(job, cfg.builds_dir, cfg.data_dir, folder, spec.git_url, spec.git_branch, spec.git_token, spec.git_ssh_key, commit)

    repo, sha = get(spec.git_commit)
    text, subject = _compose_text(repo, spec.path), git_build.subject(repo)
    values = current["env"] if spec.env is None else spec.env
    if spec.strict:
        own = compose.read_env(git_build.inside(repo, spec.path).parent / compose.ENV_FILE)  # compose też go czyta
        if problems := hostaccess.compose_problems(text, {**own, **values}):
            raise JobFailed(tr("node.stackgit.host_access", problems="; ".join(problems)))

    def lay() -> None:
        stack_dir.mkdir(parents=True, exist_ok=True)
        _lay(job, stack_dir, repo, sha, spec, text)

    def undo() -> None:
        old, old_sha = get(before["sha"])
        _lay(job, stack_dir, old, old_sha, spec.model_copy(update={"path": before.get("path") or spec.path}), text)

    plain = StackSpec(compose=text, env=values, note=spec.note or subject, rollback=spec.rollback)
    stacks.deploy(job, root, name, plain, pull=spec.pull, env=env, client=client, lay=lay, undo=undo if before.get("sha") else None,
                  about={"sha": sha, "subject": subject, "path": spec.path})  # fmt: skip
    return {"sha": sha, "subject": subject}


def forget(cfg: Any, endpoint: str, name: str) -> None:
    shutil.rmtree(cfg.builds_dir / source_dir(endpoint, compose.check_name(name)), ignore_errors=True)
