"""Historia wersji aplikacji: każde udane wdrożenie zapisuje, co dokładnie poszło, i można do niego wrócić.

„Co dokładnie” to suma kontrolna obrazu albo commit, bo tag (`nginx:latest`) i gałąź wskazują za każdym razem coś innego.
Powrót przypina tamtą wersję (`options["pinned"]`): dopóki trwa, nowe commity i nowe obrazy nie wdrażają się same.
Ustawienia leżą w bazie zaszyfrowane, tak jak przy aplikacji, bo są w nich zmienne z hasłami.
"""

from __future__ import annotations

import time
from typing import Any

from deployra_common.jobs import Job, JobFailed
from deployra_common.schemas import AppSpec

from ..i18n import t
from . import deploy

SINCE = (6, 0, 0)  # węzeł: obraz po sumie kontrolnej i wdrożenie wskazanego commita
KEEP = 15
OWN = ("slug", "endpoint", "host_port", "domains", "network", "internal", "vpn")  # zostają bieżące także przy powrocie z ustawieniami
QUIET = {"slug", "endpoint", "host_port", "network", "internal", "vpn", "source", "env", "env_scopes", "refresh_image", "verify", "cold", "takeover", "cleanup"}


# --- przypięcie ----------------------------------------------------------------------------------------


def pinned(spec: AppSpec, options: dict[str, Any]) -> dict[str, Any] | None:
    """Do której wersji aplikacja jest przypięta. Zmiana obrazu albo repozytorium w edycji kończy przypięcie."""
    pin = options.get("pinned")
    if not pin:
        return None
    held = pin.get("commit") == spec.source.git_commit if spec.source.git_url else bool(pin.get("ref")) and pin["ref"] == spec.source.image
    return pin if held else None


def is_pinned(panel: Any, app: dict) -> bool:
    return pinned(*deploy.load(panel, app)) is not None


def loose(spec: AppSpec, options: dict[str, Any]) -> AppSpec:
    """Ustawienia bez przypięcia: tag i gałąź zamiast sumy kontrolnej i commita."""
    pin = pinned(spec, options)
    changes: dict[str, Any] = {"git_commit": None}
    if pin and pin.get("image"):
        changes["image"] = pin["image"]
    return spec.model_copy(update={"source": spec.source.model_copy(update=changes)})


# --- zapis ----------------------------------------------------------------------------------------------


def _load(panel: Any, row: dict) -> tuple[AppSpec, dict[str, Any]]:
    return deploy.load(panel, row)


def _artifact(spec: AppSpec, result: dict[str, Any]) -> str | None:
    if spec.source.git_url:
        return result.get("sha")
    if spec.source.kind == "image" and result.get("digest") and result.get("repo"):
        return f"{result['repo']}@{result['digest']}"
    return None


def _recordable(spec: AppSpec) -> bool:
    """Wgranych plików strony nie da się cofnąć, bo ich poprzednia wersja nigdzie nie leży."""
    return spec.source.kind in ("image", "compose") or bool(spec.source.git_url)


def _same(a: AppSpec, b: AppSpec) -> bool:
    drop = {"host_port", "vpn"}
    return a.model_dump(exclude=drop) == b.model_dump(exclude=drop)


def record(panel: Any, app_id: int, stored: str, result: dict[str, Any], job_id: str) -> None:
    """Po udanym wdrożeniu. Ta sama wersja wdrożona jeszcze raz (także po powrocie) tylko wraca na górę listy."""
    spec, options = _load(panel, {"spec": stored})
    if not _recordable(spec):
        return
    plain, artifact, moment = loose(spec, options), _artifact(spec, result), time.time()
    subject = str(result.get("subject") or "")[:150] or None
    for row in _rows(panel, app_id):
        if row["artifact"] == artifact and _same(_load(panel, row)[0], plain):
            panel.db.update("app_versions", row["id"], deployed_at=moment, job_id=job_id, subject=subject or row["subject"])
            return
    panel.db.insert("app_versions", app_id=app_id, spec=deploy.store(panel, plain, {}), artifact=artifact, subject=subject, job_id=job_id,
                    created_at=moment, deployed_at=moment)  # fmt: skip
    for row in _rows(panel, app_id)[KEEP:]:
        panel.db.delete("app_versions", row["id"])


def _rows(panel: Any, app_id: int) -> list[dict[str, Any]]:
    return panel.db.fetchall("SELECT * FROM app_versions WHERE app_id = ? ORDER BY deployed_at DESC, id DESC", [app_id])


def forget(panel: Any, app_id: int) -> None:
    panel.db.execute("DELETE FROM app_versions WHERE app_id = ?", [app_id])


# --- lista ----------------------------------------------------------------------------------------------


def versions(panel: Any, app: dict) -> list[dict[str, Any]]:
    """Od ostatnio wdrożonej; `changes` mówi, czym wersja różni się od wcześniejszej (ze zmiennych tylko nazwy)."""
    rows = [(row, _load(panel, row)[0]) for row in _rows(panel, app["id"])]
    out = []
    for index, (row, spec) in enumerate(rows):
        older = rows[index + 1] if index + 1 < len(rows) else None
        commit = row["artifact"] if spec.source.git_url else None
        out.append({
            "id": row["id"], "at": row["deployed_at"], "current": index == 0, "job_id": row["job_id"],
            "title": row["subject"] if commit else spec.source.image if spec.source.kind == "image" else "docker-compose.yml",
            "ref": (commit or "")[:8] or (row["artifact"] or "").rpartition(":")[2][:12],
            "exact": bool(row["artifact"]) or spec.source.kind == "compose",
            "changes": _changes(older[1], spec, older[0]["artifact"], row["artifact"]) if older else [],
        })  # fmt: skip
    return out


def _changes(old: AppSpec, new: AppSpec, old_artifact: str | None, artifact: str | None) -> list[str]:
    a, b = old.model_dump(), new.model_dump()
    out = [t(f"apps.change.f.{k}") for k in a["source"] if a["source"][k] != b["source"][k] and k not in ("kind", "git_commit")]
    if artifact != old_artifact and not new.source.git_url and new.source.image == old.source.image:
        out.append(t("versions.new_build"))
    names = sorted(k for k in old.env.keys() | new.env.keys() if old.env.get(k) != new.env.get(k))
    if names:
        out.append(f"{t('apps.change.f.env')}: {', '.join(names[:6])}{'…' if len(names) > 6 else ''}")
    out += [t(f"apps.change.f.{k}") for k in a if k not in QUIET and a[k] != b[k]]
    return list(dict.fromkeys(out))


# --- powrót ---------------------------------------------------------------------------------------------


def target(panel: Any, app: dict, version_id: int, with_settings: bool) -> tuple[AppSpec, dict[str, Any]]:
    """Ustawienia aplikacji po powrocie do wersji. LookupError, gdy nie ma takiej wersji."""
    row = panel.db.get("app_versions", version_id)
    if not row or row["app_id"] != app["id"]:
        raise LookupError(t("versions.missing"))
    then, _ = _load(panel, row)
    spec, options = deploy.load(panel, app)
    if then.source.kind != spec.source.kind and not with_settings:
        raise ValueError(t("versions.other_kind"))
    source = then.source
    if source.git_url and source.git_url == spec.source.git_url:  # token mógł się od tamtej pory zmienić
        source = source.model_copy(update={"git_token": spec.source.git_token, "git_ssh_key": spec.source.git_ssh_key})
    pin: dict[str, Any] = {"version": row["id"], "at": time.time(), "label": row["subject"] or source.image}
    if source.git_url and row["artifact"]:
        source = source.model_copy(update={"git_commit": row["artifact"]})
        pin["commit"] = row["artifact"]
    elif source.kind == "image" and row["artifact"]:
        pin.update(image=source.image, ref=row["artifact"])
        source = source.model_copy(update={"image": row["artifact"]})
    base = then.model_copy(update={k: getattr(spec, k) for k in OWN}) if with_settings else spec
    options = {k: v for k, v in options.items() if k != "pinned"}
    if pin.get("commit") or pin.get("ref"):
        options["pinned"] = pin
    return AppSpec.model_validate({**base.model_dump(), "source": source.model_dump()}), options


def _start(panel: Any, app: dict, spec: AppSpec, options: dict[str, Any], title: str) -> Job:
    before = {k: app[k] for k in ("spec", "kind", "zero_downtime", "health_path")}
    sealed = deploy.store(panel, spec, options)

    async def work(job: Job) -> Any:
        panel.db.update("apps", app["id"], spec=sealed, kind=spec.source.kind, **deploy.strategy_columns(spec))
        try:
            return await deploy.run(panel, job, app["id"], verify=True)
        except BaseException:  # węzeł zostawił działającą wersję, więc ustawienia też mają ją opisywać
            if (panel.db.get("apps", app["id"]) or {}).get("spec") == sealed:
                panel.db.update("apps", app["id"], **before)
            raise

    panel.db.execute("DELETE FROM app_updates WHERE app_id = ?", [app["id"]])  # dotyczyły innego obrazu
    panel.__dict__.pop("_app_badges", None)
    job = panel.jobs.start("rollback", title, work)
    panel.db.update("apps", app["id"], last_job=job.id)
    return job


def restore(panel: Any, app: dict, version_id: int, with_settings: bool) -> Job:
    spec, options = target(panel, app, version_id, with_settings)
    node = panel.node(app["node_id"])
    if options.get("pinned") and not deploy.node_since(node or {}, SINCE):
        raise ValueError(t("guest.old_node", version=".".join(map(str, SINCE))))
    return _start(panel, app, spec, options, t("versions.job", name=app["name"]))


def unpin(panel: Any, app: dict) -> Job:
    """Powrót do najnowszej: tag i gałąź znowu decydują, co się wdraża."""
    spec, options = deploy.load(panel, app)
    if not pinned(spec, options):
        raise ValueError(t("versions.not_pinned"))
    return _start(panel, app, loose(spec, options), {k: v for k, v in options.items() if k != "pinned"}, t("versions.latest_job", name=app["name"]))


def check_node(node: dict[str, Any], spec: AppSpec, options: dict[str, Any]) -> None:
    if pinned(spec, options) and not deploy.node_since(node, SINCE):  # starszy wdrożyłby po cichu najnowszą wersję
        raise JobFailed(t("guest.old_node", version=".".join(map(str, SINCE))))
