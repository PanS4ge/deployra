"""Kontenery odcięte od sieci: `network_mode: container:X` dzieli sieć z X tylko do jego restartu.

Docker podpina taki kontener do przestrzeni sieciowej właściciela raz, przy starcie. Gdy właściciel (np. VPN)
zrestartuje się albo powstanie na nowo, podpięty kontener zostaje w martwej przestrzeni: ma stan „running”,
a nic do niego nie dociera. Naprawa to restart podpiętego kontenera; gdy właściciel powstał na nowo (ma inne ID),
kontener trzeba odtworzyć, bo w konfiguracji ma stare.
"""

from __future__ import annotations

from typing import Any

from deployra_common.errors import CodedError
from deployra_common.i18n import tr
from deployra_common.jobs import Job, JobFailed

from . import docker_svc, inplace

BACKUP_SUFFIX = "-pre-net"
OWNERS = "net_owners"  # state.json: ID właściciela → nazwa; po jego usunięciu tylko stąd wiadomo, kto nim był
CODE = "DPL-CUT-OFF"


def _name(info: dict) -> str:
    return info["Name"].lstrip("/")


def owner_ref(info: dict) -> str | None:
    """ID (albo nazwa) kontenera, z którym ten dzieli sieć; działa na `inspect` i na pozycji listy kontenerów."""
    mode = (info.get("HostConfig") or {}).get("NetworkMode") or ""
    return mode.removeprefix("container:") if mode.startswith("container:") else None


def _moment(stamp: Any) -> tuple[str, str]:
    """Czas z Dockera do porównań: ułamek sekundy ma różną długość (zera na końcu są ucinane)."""
    base, _, fraction = str(stamp or "").rstrip("Z").partition(".")
    return base, fraction.ljust(9, "0")


def _inspect(client: Any, ref: str) -> dict | None:
    import docker.errors

    try:
        return client.api.inspect_container(ref)
    except docker.errors.NotFound:
        return None


def reason(info: dict, owner: dict | None) -> str | None:
    """Dlaczego działający kontener nie ma sieci: gone / stopped / restarted; None = wszystko w porządku."""
    if not (info.get("State") or {}).get("Running"):
        return None
    if owner is None:
        return "gone"
    state = owner.get("State") or {}
    if not state.get("Running"):
        return "stopped"
    mine = (info.get("State") or {}).get("StartedAt")
    if mine and state.get("StartedAt") and _moment(state["StartedAt"]) > _moment(mine):
        return "restarted"
    return None


def cut_off(ctx: Any, summaries: list[dict]) -> list[dict[str, Any]]:
    """Odcięte kontenery z listy `docker ps`; przy okazji zapamiętuje nazwy właścicieli sieci."""
    client = ctx.docker
    known = dict(ctx.state.get(OWNERS) or {})
    owners: dict[str, dict | None] = {}
    out, used = [], {}
    for summary in summaries:
        ref = owner_ref(summary)
        if not ref or summary.get("State") != "running":
            continue
        if ref not in owners:
            owners[ref] = _inspect(client, ref)
        owner = owners[ref]
        if owner:
            used[owner["Id"]] = _name(owner)
        elif ref in known:
            used[ref] = known[ref]
        info = _inspect(client, summary["Id"])
        why = reason(info, owner) if info else None
        if why:
            out.append({"id": summary["Id"], "name": _name(info), "owner": _name(owner) if owner else known.get(ref), "reason": why})
    if used != known:
        ctx.state.update(**{OWNERS: used})
    return out


def _new_owner(ctx: Any, info: dict, ref: str) -> dict:
    """Następca usuniętego właściciela: kontener o tej samej nazwie (zapamiętanej, gdy jeszcze istniał)."""
    name = (ctx.state.get(OWNERS) or {}).get(ref)
    owner = _inspect(ctx.docker, name) if name else None
    if not owner:
        raise CodedError(tr("node.netns.no_owner", name=_name(info), owner=name or ref[:12]), code=CODE, container=_name(info))
    return owner


def _settled(ctx: Any, job: Job, cid: str) -> bool:
    from . import apps

    if apps._wait_running(ctx.docker, cid, ctx.wait_seconds):
        return True
    logs = ctx.docker.api.logs(cid, tail=30)
    job.log(logs.decode(errors="replace").rstrip() if isinstance(logs, bytes) else "")
    return False


def _recreate(ctx: Any, job: Job, info: dict, owner: dict) -> str:
    """Ten sam kontener (obraz, wolumeny, zmienne) w sieci nowego właściciela. Stary wraca, gdy nowy nie wstanie."""
    client, name = ctx.docker, _name(info)
    config = inplace.pinned_config(client, info)
    config["HostConfig"] = {**config["HostConfig"], "NetworkMode": f"container:{owner['Id']}"}
    policy = (info.get("HostConfig") or {}).get("RestartPolicy") or {"Name": "no"}
    backup = f"{name}{BACKUP_SUFFIX}"
    stale = docker_svc.find_container(client, backup)
    if stale:
        client.api.remove_container(stale["Id"], force=True)
    new_id = None
    client.api.rename(info["Id"], backup)
    try:
        new_id = client.api.create_container_from_config(config, name=name)["Id"]
        client.api.update_container(info["Id"], restart_policy={"Name": "no"})
        client.api.stop(info["Id"])
        client.api.start(new_id)
        if not _settled(ctx, job, new_id):
            raise JobFailed(tr("node.netns.failed", name=name))
    except BaseException:
        job.log(tr("node.netns.restoring", name=name))
        for action in (
            lambda: new_id and client.api.remove_container(new_id, force=True),
            lambda: client.api.rename(info["Id"], name),
            lambda: client.api.update_container(info["Id"], restart_policy={k: v for k, v in policy.items() if k in ("Name", "MaximumRetryCount")}),
        ):  # stary i tak nie miał sieci, a Docker nie uruchomi go bez właściciela — wraca jako zatrzymany
            try:
                action()
            except Exception as exc:  # noqa: BLE001 — zgłaszamy pierwotny błąd
                job.log(tr("node.adopt.restore_failed", error=exc))
        raise
    try:
        client.api.remove_container(info["Id"], force=True)
    except Exception as exc:  # noqa: BLE001 — zostaje zatrzymana kopia
        job.log(tr("node.adopt.restore_failed", error=exc))
    return new_id


def reattach(ctx: Any, job: Job, container: str) -> dict:
    client = ctx.docker
    info = client.api.inspect_container(container)
    name, ref = _name(info), owner_ref(info)
    if not ref:
        raise CodedError(tr("node.netns.own_network", name=name), code=CODE, container=name)
    if ((info.get("Config") or {}).get("Labels") or {}).get("deployra.component") == "backend":  # przerwałby własną pracę
        raise CodedError(tr("node.netns.is_node", name=name), code=CODE, container=name)
    owner = _inspect(client, ref)
    replaced = owner is None
    owner = owner or _new_owner(ctx, info, ref)
    if not (owner.get("State") or {}).get("Running"):
        raise CodedError(tr("node.netns.owner_stopped", name=name, owner=_name(owner)), code=CODE, container=_name(owner))
    if replaced:
        job.log(tr("node.netns.recreating", name=name, owner=_name(owner)))
        cid = _recreate(ctx, job, info, owner)
    else:
        job.log(tr("node.netns.restarting", name=name, owner=_name(owner)))
        cid = info["Id"]
        client.api.restart(cid)
        if not _settled(ctx, job, cid):
            raise JobFailed(tr("node.netns.failed", name=name))
    job.log(tr("node.netns.done", name=name, owner=_name(owner)))
    return {"container": cid, "name": name, "owner": _name(owner), "recreated": replaced}


def run(ctx: Any, job: Job, container: str) -> dict:
    lock = ctx.deploy_lock(f"netns:{container}")
    if not lock.acquire(blocking=False):
        raise JobFailed(tr("node.app.busy"))
    try:
        return reattach(ctx, job, container)
    finally:
        lock.release()
