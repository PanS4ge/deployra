"""Stacki docker-compose (przez `docker compose` CLI — Engine API nie ma compose)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import yaml

from deployra_common.errors import CodedError
from deployra_common.i18n import tr
from deployra_common.jobs import Job, JobFailed

from . import limits

_STACK_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
COMPOSE_FILE = "compose.yml"
OVERRIDE_FILE = "deployra.override.yml"
ENV_FILE = ".env"
FITTED_FILE = ".deployra.compose.yml"  # kopia bez limitów, których serwer nie obsługuje; oryginał zostaje nietknięty
CHANGED_FILE = ".deployra-files"  # znacznik: od ostatniego startu doszły pliki użytkownika
OFF_FILE = ".deployra-profiles-off"  # profile wyłączone od ostatniego startu: ich kontenery trzeba jeszcze usunąć
GIT_FILE = ".deployra-git.json"  # stack z repozytorium: skąd są pliki i od którego katalogu liczyć ścieżki (`stack_git`)
SOURCE_DIR = "src"  # pliki repozytorium
PROFILES_VAR = "COMPOSE_PROFILES"  # włączone profile siedzą w .env, tak jak czyta je samo compose


def check_name(name: str) -> str:
    if not _STACK_NAME.match(name):
        raise ValueError(tr("node.compose.bad_name"))
    return name


def parse_compose(text: str, expose_service: str | None = None) -> dict:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ValueError(tr("node.compose.bad_yaml", error=exc)) from exc
    if not isinstance(data, dict) or not isinstance(data.get("services"), dict) or not data["services"]:
        raise ValueError(tr("node.compose.no_services"))
    if expose_service and expose_service not in data["services"]:
        raise ValueError(tr("node.compose.no_service", name=repr(expose_service)))
    return data


def service_profiles(text: str) -> dict[str, list[str]]:
    """Usługi, które startują tylko z profilem: nazwa → profile. Zepsuty plik = brak profili (składnię sprawdza `parse_compose`)."""
    try:
        services = parse_compose(text)["services"]
    except ValueError:
        return {}
    out = {}
    for name, svc in services.items():
        listed = svc.get("profiles") if isinstance(svc, dict) else None
        if names := [str(p) for p in listed or [] if str(p)] if isinstance(listed, list) else []:
            out[str(name)] = names
    return out


def split_profiles(value: str | None) -> list[str]:
    return [p for p in dict.fromkeys(part.strip() for part in (value or "").split(",")) if p]


def active_profiles(stack_dir: Path) -> list[str]:
    return split_profiles(read_env(stack_dir / ENV_FILE).get(PROFILES_VAR))


def every_profile(stack_dir: Path) -> list[str]:
    """Wszystkie profile z pliku i te włączone: `down` bez nich zostawiłby działające kontenery z profili."""
    try:
        listed = service_profiles((stack_dir / COMPOSE_FILE).read_text(encoding="utf-8")).values()
    except OSError:
        listed = []
    return list(dict.fromkeys([p for names in listed for p in names] + active_profiles(stack_dir)))


def _env_line(key: str, value: str) -> str:
    if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", key):
        raise ValueError(tr("node.compose.bad_var", key=repr(key)))
    if "\n" in value or "\r" in value:
        raise ValueError(tr("node.compose.var_newline", key=key))
    if "'" not in value:
        return f"{key}='{value}'"
    return f'{key}="' + value.replace("\\", "\\\\").replace('"', '\\"').replace("$", "$$") + '"'


def write_stack(
    stacks_dir: Path, name: str, compose: str, env: dict[str, str] | None = None, override: dict | None = None
) -> Path:
    check_name(name)
    parse_compose(compose)
    stack_dir = stacks_dir / name
    stack_dir.mkdir(parents=True, exist_ok=True)
    before = set(active_profiles(stack_dir)) | _switched_off(stack_dir)
    (stack_dir / COMPOSE_FILE).write_text(compose, encoding="utf-8")
    env_path = stack_dir / ENV_FILE
    if env:
        env_path.write_text("\n".join(_env_line(k, v) for k, v in env.items()) + "\n", encoding="utf-8")
        os.chmod(env_path, 0o600)
    elif env_path.exists():
        env_path.unlink()
    override_path = stack_dir / OVERRIDE_FILE
    if override:
        override_path.write_text(yaml.safe_dump(override, sort_keys=False), encoding="utf-8")
    elif override_path.exists():
        override_path.unlink()
    if off := before - set(active_profiles(stack_dir)):
        (stack_dir / OFF_FILE).write_text(",".join(sorted(off)), encoding="utf-8")
    else:
        (stack_dir / OFF_FILE).unlink(missing_ok=True)
    return stack_dir


def _switched_off(stack_dir: Path) -> set[str]:
    try:
        return set(split_profiles((stack_dir / OFF_FILE).read_text(encoding="utf-8")))
    except OSError:
        return set()


def expose_override(service: str, host_port: int | None, container_port: int, slug: str) -> dict:
    """Port hosta i etykieta aplikacji; bez portu hosta (aplikacja wewnętrzna) zostaje sama etykieta."""
    extra: dict = {"labels": {"deployra.app": slug}}
    if host_port:
        extra = {"ports": [f"{host_port}:{container_port}"], **extra}
    return {"services": {service: extra}}


def project_dir(stack_dir: Path) -> Path:
    """Katalog, od którego compose liczy ścieżki względne: folder stacka albo, przy stacku z Gita, miejsce pliku w repozytorium."""
    try:
        relative = str(json.loads((stack_dir / GIT_FILE).read_text(encoding="utf-8")).get("dir") or "")
    except (OSError, ValueError, AttributeError):
        return stack_dir
    source = stack_dir / SOURCE_DIR
    folder = source / relative
    return folder if ".." not in relative.split("/") and folder.is_dir() and folder.resolve().is_relative_to(source.resolve()) else stack_dir


def _share_env(stack_dir: Path, text: str) -> None:
    """`env_file: .env` szuka pliku obok compose w repozytorium, a zwykle go tam nie ma (jest w .gitignore), więc dajemy mu nasz."""
    project = project_dir(stack_dir)
    if project == stack_dir or "env_file" not in text:
        return
    info = json.loads((stack_dir / GIT_FILE).read_text(encoding="utf-8"))
    if "/".join(p for p in (info.get("dir"), ENV_FILE) if p) in (info.get("files") or []):
        return
    target, own = project / ENV_FILE, stack_dir / ENV_FILE
    target.unlink(missing_ok=True)
    with os.fdopen(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as fh:
        fh.write(own.read_text(encoding="utf-8") if own.exists() else "")


def compose_cmd(stack_dir: Path, name: str, *args: str, file: str = COMPOSE_FILE, profiles: list[str] | None = None) -> list[str]:
    """`profiles` = None: te, które użytkownik włączył."""
    cmd = ["docker", "compose", "-p", name, "-f", str(stack_dir / file)]
    if (stack_dir / OVERRIDE_FILE).exists():
        cmd += ["-f", str(stack_dir / OVERRIDE_FILE)]
    project = project_dir(stack_dir)
    if project != stack_dir:
        cmd += ["--project-directory", str(project)]
        if (project / ENV_FILE).is_file() and not (project / ENV_FILE).is_symlink():  # .env z repozytorium: to, co wpisano w panelu, ma pierwszeństwo
            cmd += ["--env-file", str(project / ENV_FILE)]
    if (stack_dir / ENV_FILE).exists():
        cmd += ["--env-file", str(stack_dir / ENV_FILE)]
    for profile in active_profiles(stack_dir) if profiles is None else profiles:
        cmd += ["--profile", profile]
    return cmd + list(args)


def run_streaming(job: Job, cmd: list[str], cwd: Path | None = None, env: dict[str, str] | None = None, shown: str | None = None,
                  seen: list[str] | None = None) -> None:  # fmt: skip
    """Uruchamia polecenie i przepisuje wyjście do logu zadania; `seen` zbiera też linie dla wywołującego."""
    job.log(f"$ {shown or ' '.join(cmd)}")
    # zmienne samego węzła (sekrety Deployry) nie mogą trafić do stacka przez ${…} ani przesłonić zmiennych aplikacji
    inherited = {k: v for k, v in os.environ.items() if not k.startswith("DEPLOYRA_")}
    full_env = {**inherited, "COMPOSE_ANSI": "never", "COMPOSE_PROGRESS": "plain", "BUILDKIT_PROGRESS": "plain", **(env or {})}
    try:
        proc = subprocess.Popen(
            cmd, cwd=cwd, env=full_env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace", bufsize=1
        )
    except FileNotFoundError as exc:
        raise JobFailed(tr("node.compose.no_program", name=repr(cmd[0]))) from exc
    assert proc.stdout is not None
    for line in proc.stdout:
        job.log(line.rstrip("\n"))
        if seen is not None:
            seen.append(line)
    code = proc.wait()
    if code != 0:
        raise JobFailed(tr("node.compose.exit_code", code=code))


def stacks_root(base: Path, endpoint: str) -> Path:
    """Stacki CT trzymamy osobno (na Proxmoxie nazwy mogą się powtarzać między CT)."""
    return base if endpoint == "local" else base / "_ep" / endpoint


def _only(text: str, service: str | None) -> list[str]:
    """Nazwa usługi trafia do polecenia, więc musi być jedną z usług z pliku."""
    if not service:
        return []
    parse_compose(text, service)
    return [service]


def up(job: Job, stacks_dir: Path, name: str, pull: bool = False, env: dict[str, str] | None = None, client: Any = None,
       service: str | None = None) -> None:  # fmt: skip
    """Stawia stack albo jedną jego usługę. Gdy serwer nie obsługuje któregoś limitu z pliku, stack rusza z kopii pliku
    bez tego limitu."""
    stack_dir = stacks_dir / check_name(name)
    text = (stack_dir / COMPOSE_FILE).read_text(encoding="utf-8")
    only = _only(text, service)
    services = parse_compose(text)["services"]
    builds = any(isinstance(s, dict) and s.get("build") for key, s in services.items() if not only or key in only)
    changed = stack_dir / CHANGED_FILE
    _share_env(stack_dir, text)
    extra = [] if only else ["--remove-orphans"]
    if builds:
        extra.append("--build")
    if changed.exists():  # zmieniony plik konfiguracji kontener czyta dopiero po utworzeniu od nowa
        extra.append("--force-recreate")
    if only and pull:  # aktualizacja jednej usługi nie rusza bazy, od której zależy
        extra.append("--no-deps")
    if pull:  # obrazu budowanego z plików stacka nie ma w żadnym rejestrze
        run_streaming(job, compose_cmd(stack_dir, name, "pull", *(["--ignore-buildable"] if builds else []), *only), cwd=stack_dir, env=env)
    while True:
        absent = limits.missing(client) if client else frozenset()
        fitted, lost = limits.fit_compose(text, absent, limits.info(client).get("NCPU")) if client else (text, set())
        copy = stack_dir / FITTED_FILE
        if fitted == text:
            copy.unlink(missing_ok=True)
        else:
            copy.write_text(fitted, encoding="utf-8")
        if lost:
            job.log(tr("node.limits.skipped", what=limits.names(lost)))
        lines: list[str] = []
        cmd = compose_cmd(stack_dir, name, "up", "-d", *extra, *only, file=COMPOSE_FILE if fitted == text else FITTED_FILE)
        try:
            run_streaming(job, cmd, cwd=stack_dir, env=env, seen=lines)
            break
        except JobFailed as exc:
            output = "".join(lines)
            fresh = limits.learn(client, output) - absent if client else set()
            if not fresh:
                if hint := limits.explain(output, client):
                    raise CodedError(hint, code="DPL-HOST") from exc
                raise
            job.log(tr("node.limits.retry", what=limits.names(fresh)))
    if not only:  # reszta usług nie widziała jeszcze nowych plików ani wyłączonych profili
        changed.unlink(missing_ok=True)
        _drop_profiles(job, stack_dir, name, text, env)


def _drop_profiles(job: Job, stack_dir: Path, name: str, text: str, env: dict[str, str] | None) -> None:
    """Usuwa kontenery z profili, które użytkownik wyłączył. Compose sam ich nie rusza: to dla niego nie są sieroty."""
    off, active = _switched_off(stack_dir), set(active_profiles(stack_dir))
    gone = [svc for svc, names in service_profiles(text).items()
            if off and "*" not in active and not active & set(names) and ("*" in off or off & set(names))]  # fmt: skip
    if gone:
        job.log(tr("node.stack.profile_off", services=", ".join(gone)))
        run_streaming(job, compose_cmd(stack_dir, name, "rm", "-s", "-f", *gone, profiles=every_profile(stack_dir)), cwd=stack_dir, env=env)
    (stack_dir / OFF_FILE).unlink(missing_ok=True)


ACTIONS = ("down", "restart", "stop", "start", "pull")


def action(job: Job, stacks_dir: Path, name: str, verb: str, env: dict[str, str] | None = None, service: str | None = None) -> None:
    if verb not in ACTIONS or (verb == "down" and service):
        raise ValueError(tr("node.unknown_action", action=verb))
    stack_dir = stacks_dir / check_name(name)
    only = _only((stack_dir / COMPOSE_FILE).read_text(encoding="utf-8"), service) if service else []
    profiles = every_profile(stack_dir) if verb in ("down", "stop") or only else None
    run_streaming(job, compose_cmd(stack_dir, name, verb, *only, profiles=profiles), cwd=stack_dir, env=env)


def remove(job: Job, stacks_dir: Path, name: str, volumes: bool = False, env: dict[str, str] | None = None) -> None:
    stack_dir = stacks_dir / check_name(name)
    if (stack_dir / COMPOSE_FILE).exists():
        run_streaming(
            job, compose_cmd(stack_dir, name, "down", *(["-v"] if volumes else []), "--remove-orphans", profiles=every_profile(stack_dir)),
            cwd=stack_dir, env=env,
        )  # fmt: skip
    shutil.rmtree(stack_dir, ignore_errors=True)
    job.log(tr("node.compose.removed", name=name))


def discard(job: Job, stacks_dir: Path, name: str) -> None:
    """Sprząta stack, który nie wstał (bez wolumenów); kłopot przy sprzątaniu nie może zasłonić pierwotnego błędu."""
    try:
        remove(job, stacks_dir, name)
    except JobFailed:
        shutil.rmtree(stacks_dir / check_name(name), ignore_errors=True)


def remove_volumes(client: Any, job: Job, name: str) -> None:
    """Wolumeny z etykietą tego stacka, które zostały po `down -v`."""
    for volume in client.api.volumes(filters={"label": f"com.docker.compose.project={name}"}).get("Volumes") or []:
        try:
            client.api.remove_volume(volume["Name"])
            job.log(tr("node.compose.volume_removed", name=volume["Name"]))
        except Exception as exc:  # noqa: BLE001 — ktoś go jeszcze używa
            job.log(tr("node.compose.volume_kept", name=volume["Name"], error=exc))


def read_env(env_path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    if not env_path.exists():
        return env
    for line in env_path.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.partition("=")
        if sep:
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
                if line.partition("=")[2].startswith('"'):
                    value = value.replace("$$", "$").replace('\\"', '"').replace("\\\\", "\\")
            env[key] = value
    return env


def _git_info(stack_dir: Path) -> dict[str, Any] | None:
    try:
        found = json.loads((stack_dir / GIT_FILE).read_text(encoding="utf-8"))
        return {k: found.get(k) for k in ("path", "sha")}
    except (OSError, ValueError, AttributeError):
        return None


def read_stack(stacks_dir: Path, name: str) -> dict[str, Any]:
    stack_dir = stacks_dir / check_name(name)
    compose_path = stack_dir / COMPOSE_FILE
    if not compose_path.exists():
        raise FileNotFoundError(name)
    return {"name": name, "compose": compose_path.read_text(encoding="utf-8"), "env": read_env(stack_dir / ENV_FILE), "git": _git_info(stack_dir)}


def list_stacks(client: Any, stacks_dir: Path) -> list[dict]:
    stacks: dict[str, dict] = {}
    for path in sorted(stacks_dir.glob(f"*/{COMPOSE_FILE}")):
        if path.parent.name.startswith("."):  # `.bak-…`: poprzedni folder odłożony przy przywracaniu kopii, nie stack
            continue
        listed = service_profiles(path.read_text(encoding="utf-8", errors="replace"))
        stacks[path.parent.name] = {"name": path.parent.name, "managed": True, "containers": [], "running": 0,
                                    "profiles": sorted({p for names in listed.values() for p in names}),
                                    "active": active_profiles(path.parent)}  # fmt: skip
    for c in client.api.containers(all=True):
        project = (c.get("Labels") or {}).get("com.docker.compose.project")
        if not project:
            continue
        entry = stacks.setdefault(project, {"name": project, "managed": False, "containers": [], "running": 0})
        entry["containers"].append(
            {
                "id": c["Id"],
                "name": (c.get("Names") or ["/?"])[0].lstrip("/"),
                "service": (c.get("Labels") or {}).get("com.docker.compose.service"),
                "state": c.get("State"),
                "status": c.get("Status"),
            }
        )
        if c.get("State") == "running":
            entry["running"] += 1
    return list(stacks.values())
