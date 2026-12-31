"""Wdrażanie stacków: historia wersji, pilnowanie startu i powrót do działającej wersji.

`docker compose up -d` kończy się sukcesem także wtedy, gdy kontener pada sekundę później. Dlatego po starcie patrzymy
na usługi jeszcze przez chwilę, a gdy któraś nie wstaje, zadanie pokazuje jej ostatnie logi i kończy się błędem.

Historia leży poza katalogiem stacka (`_history/<stack>/`): są w niej wartości z .env, a katalog stacka bywa kontekstem
budowania i bywa montowany do kontenerów.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from loguru import logger

from deployra_common.i18n import tr
from deployra_common.jobs import Job, JobFailed
from deployra_common.schemas import StackSpec

from . import compose

HISTORY = "_history"  # nazwa stacka nie może zaczynać się od „_”
KEEP = 20
VERSION_ID = re.compile(r"^\d{13}$")

POLL = 2.0
CALM = 12.0  # tyle obserwujemy zawsze
LIMIT = 90.0  # aplikacja potrafi restartować się, dopóki baza obok nie skończy pierwszego startu
WARMUP = 180.0  # healthcheck z długim `start_period`
LOG_LINES = 15


# --- historia ---------------------------------------------------------------------------------


def _folder(root: Path, name: str) -> Path:
    return root / HISTORY / compose.check_name(name)


def _load(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _save(path: Path, entry: dict[str, Any]) -> None:
    """Od razu z prawami tylko dla właściciela — w środku są hasła z .env."""
    temp = path.with_suffix(".tmp")
    temp.unlink(missing_ok=True)
    with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as fh:
        json.dump(entry, fh, ensure_ascii=False)
    os.replace(temp, path)


def _paths(root: Path, name: str) -> list[Path]:
    """Od najnowszej."""
    return sorted((p for p in _folder(root, name).glob("*.json") if VERSION_ID.match(p.stem)), reverse=True)


def versions(root: Path, name: str) -> list[dict[str, Any]]:
    """Lista wersji bez zawartości plików i bez wartości zmiennych. `current` — ta, która leży teraz na dysku."""
    try:
        now = compose.read_stack(root, name)
    except FileNotFoundError:
        now = {}
    out: list[dict[str, Any]] = []
    for path in _paths(root, name):
        if entry := _load(path):
            out.append({"id": path.stem, "at": int(path.stem) / 1000, "note": entry.get("note") or "", "ok": entry.get("ok"), "sha": entry.get("sha"),
                        "current": not any(v["current"] for v in out) and entry.get("compose") == now.get("compose") and entry.get("env") == now.get("env")
                        and entry.get("sha") == (now.get("git") or {}).get("sha"),
                        "profiles": compose.split_profiles((entry.get("env") or {}).get(compose.PROFILES_VAR))})  # fmt: skip
    return out


def version(root: Path, name: str, version_id: str) -> dict[str, Any]:
    entry = _load(_folder(root, name) / f"{version_id}.json") if VERSION_ID.match(version_id) else None
    if not entry:
        raise FileNotFoundError(version_id)
    return {"id": version_id, "at": int(version_id) / 1000, **entry}


def remember(root: Path, name: str, text: str, env: dict[str, str], note: str = "", ok: bool | None = None, about: dict[str, Any] | None = None) -> Path:
    """Dopisuje wersję; ponowne wdrożenie tego samego nie robi kolejnego wpisu. `about` — commit, gdy stack jest z Gita."""
    folder = _folder(root, name)
    folder.mkdir(parents=True, exist_ok=True)
    os.chmod(folder, 0o700)
    known = _paths(root, name)
    if known and (last := _load(known[0])) and last.get("compose") == text and last.get("env") == env \
            and last.get("sha") == (about or {}).get("sha"):  # fmt: skip
        _save(known[0], {**last, "note": note or last.get("note") or "", "ok": ok})
        return known[0]
    stamp = max(int(time.time() * 1000), int(known[0].stem) + 1 if known else 0)
    path = folder / f"{stamp}.json"
    _save(path, {"compose": text, "env": env, "note": note, "ok": ok, **(about or {})})
    for old in _paths(root, name)[KEEP:]:
        old.unlink(missing_ok=True)
    return path


def _mark(path: Path, ok: bool) -> None:
    if entry := _load(path):
        _save(path, {**entry, "ok": ok})


def forget(root: Path, name: str) -> None:
    shutil.rmtree(_folder(root, name), ignore_errors=True)


# --- pilnowanie startu ------------------------------------------------------------------------


def _containers(client: Any, name: str, service: str | None = None) -> list[dict[str, Any]]:
    labels = [f"com.docker.compose.project={name}"] + ([f"com.docker.compose.service={service}"] if service else [])
    found = client.api.containers(all=True, filters={"label": labels})
    return [c for c in found if (c.get("Labels") or {}).get("com.docker.compose.oneoff") != "True"]


def _service(container: dict[str, Any]) -> str:
    return (container.get("Labels") or {}).get("com.docker.compose.service") or (container.get("Names") or ["/?"])[0].lstrip("/")


def _trouble(container: dict[str, Any]) -> str | None:
    """Co jest nie tak z kontenerem; None = działa albo skończył swoją robotę (kod 0)."""
    state, status = container.get("State"), container.get("Status") or ""
    if state == "restarting":
        return "restarting"
    if state == "dead" or (state == "exited" and not status.startswith("Exited (0)")):
        return "exited"
    return "unhealthy" if "(unhealthy)" in status else None


def healthy(client: Any, name: str, service: str | None = None) -> bool:
    items = _containers(client, name, service)
    return any(c.get("State") == "running" for c in items) and not any(_trouble(c) for c in items)


def _restarts(client: Any, items: list[dict[str, Any]]) -> dict[str, int]:
    out = {}
    for c in items:
        try:
            out[c["Id"]] = int(client.api.inspect_container(c["Id"]).get("RestartCount") or 0)
        except Exception:  # noqa: BLE001 — kontener właśnie zniknął
            continue
    return out


def watch(job: Job, client: Any, name: str, service: str | None = None) -> None:
    """Czeka, aż usługi będą działać spokojnie. JobFailed, gdy któraś pada, jest chora albo restartuje się w kółko."""
    job.log(tr("node.stack.watching"))
    started = steady = time.monotonic()
    first: dict[str, int] = {}
    last: dict[str, int] | None = None
    while True:
        items = _containers(client, name, service)
        counts = _restarts(client, items)
        first = {**counts, **first}
        bad = {c["Id"]: why for c in items if (why := _trouble(c))}
        now = time.monotonic()
        if bad or counts != last:
            steady = now
        last = counts
        warming = any("health: starting" in (c.get("Status") or "") for c in items)
        passed, calm = now - started, now - steady
        if not bad and not warming and passed >= CALM and calm >= CALM / 2:
            job.log(tr("node.stack.fine"))
            return
        recovers = calm < CALM / 2 if not bad else set(bad.values()) != {"exited"}
        if passed >= (WARMUP if warming and not bad else LIMIT if recovers else CALM):
            break
        time.sleep(POLL)
    for cid, count in counts.items():
        if count - first.get(cid, 0) >= 3:
            bad.setdefault(cid, "restarting")
    if not bad:
        job.log(tr("node.stack.slow"))
        return
    names = {c["Id"]: _service(c) for c in items}
    for cid in bad:
        _show_logs(job, client, cid, names[cid])
    raise JobFailed(tr("node.stack.unwell", services=", ".join(sorted(f"{names[cid]} ({tr('node.stack.' + why)})" for cid, why in bad.items()))))


def _show_logs(job: Job, client: Any, cid: str, service: str) -> None:
    try:
        lines = client.api.logs(cid, tail=LOG_LINES).decode(errors="replace").splitlines()
    except Exception:  # noqa: BLE001 — bez logów błąd dalej jest czytelny
        return
    job.log(tr("node.stack.last_logs", service=service))
    for line in lines[-LOG_LINES:]:
        job.log(f"  {line}")


# --- wdrożenie --------------------------------------------------------------------------------


def _images(client: Any, name: str) -> dict[str, str]:
    """Tag → ID obrazu, na którym teraz działa stack; po pobraniu nowego buildu stary obraz zostaje bez nazwy."""
    return {c["Image"]: c["ImageID"] for c in _containers(client, name)
            if c.get("ImageID") and c.get("Image") and "@" not in c["Image"] and not c["Image"].startswith("sha256:")}  # fmt: skip


def _retag(client: Any, images: dict[str, str]) -> None:
    for ref, image_id in images.items():
        repo, _, tag = ref.rpartition(":")
        if not repo or "/" in tag:
            repo, tag = ref, "latest"
        try:
            client.api.tag(image_id, repo, tag, force=True)
        except Exception as exc:  # noqa: BLE001 — obraz usunięty: compose użyje tego, co jest pod tagiem
            logger.warning(f"{ref}: {exc}")


def _guarded(job: Job, client: Any, name: str, start: Callable[[], None], back: Callable[[], None] | None, service: str | None = None) -> None:
    """Start pod obserwacją. `back` przywraca poprzedni stan, ale tylko gdy stack wcześniej działał: inaczej cofałby
    też kolejne próby naprawy zepsutego stacka."""
    images = _images(client, name) if back and healthy(client, name, service) else None
    try:
        start()
        watch(job, client, name, service)
    except JobFailed as exc:
        if back is None or images is None:
            raise
        job.log(f"✖ {exc}")
        job.log(tr("node.stack.going_back"))
        try:
            _retag(client, images)
            back()
            watch(job, client, name, service)
        except JobFailed as second:
            raise JobFailed(tr("node.stack.back_failed", error=exc, second=second)) from exc
        raise JobFailed(tr("node.stack.went_back", error=exc)) from exc


def deploy(job: Job, root: Path, name: str, spec: StackSpec, *, pull: bool = False, env: dict[str, str] | None = None, client: Any = None,
           lay: Callable[[], None] | None = None, undo: Callable[[], None] | None = None, about: dict[str, Any] | None = None) -> None:  # fmt: skip
    """Nowa zawartość stacka. Z `spec.rollback` nieudane wdrożenie działającego stacka wraca do poprzedniej wersji.

    `lay` układa pliki stacka z Gita, `undo` cofa je do poprzedniego commita, `about` trafia do historii."""
    try:
        before = compose.read_stack(root, name)
    except FileNotFoundError:
        before = None
    if before and not _paths(root, name):  # stack sprzed historii: bez tego pierwsza zmiana nie miałaby do czego wrócić
        remember(root, name, before["compose"], before["env"], about={"sha": sha} if (sha := (before["git"] or {}).get("sha")) else None)

    entry: list[Path] = []

    def start() -> None:
        if lay:
            lay()
        compose.write_stack(root, name, spec.compose, spec.env)
        entry.append(remember(root, name, spec.compose, spec.env, spec.note, about=about))
        compose.up(job, root, name, pull=pull, env=env, client=client)

    def back() -> None:
        if undo:
            undo()
        compose.write_stack(root, name, before["compose"], before["env"])
        compose.up(job, root, name, env=env, client=client)

    try:
        _guarded(job, client, name, start, back if before and spec.rollback else None)
    except JobFailed:
        for path in entry:
            _mark(path, False)
        raise
    for path in entry:
        _mark(path, True)


def update(job: Job, root: Path, name: str, service: str | None = None, *, env: dict[str, str] | None = None, client: Any = None) -> None:
    """Nowe obrazy i od razu podmiana kontenerów. Gdy nowy obraz nie wstaje, stack wraca na poprzedni."""

    def start(pull: bool = True) -> None:
        compose.up(job, root, name, pull=pull, env=env, client=client, service=service)

    _guarded(job, client, name, start, lambda: start(pull=False), service)


def run(job: Job, root: Path, name: str, verb: str, service: str | None = None, *, env: dict[str, str] | None = None, client: Any = None) -> None:
    """Przyciski stacka i jego usług."""
    if verb == "up":
        compose.up(job, root, name, env=env, client=client, service=service)
        watch(job, client, name, service)
    elif verb == "update":
        update(job, root, name, service, env=env, client=client)
    else:
        compose.action(job, root, name, verb, env, service)
