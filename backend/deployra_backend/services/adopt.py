"""„Przejmij kontener”: kontener postawiony poza Deployrą (ręcznie, Portainerem…) staje się aplikacją.

Plan przejęcia czytamy z `docker inspect`: obraz, polecenie, porty, zmienne (bez domyślnych z obrazu),
wolumeny i limity. Przejęcie: stary kontener staje i dostaje nazwę `<nazwa>-pre-deployra` (zostaje jako
kopia do ręcznego usunięcia), a Deployra stawia `app-<slug>` z tymi samymi wolumenami i portem hosta.
Jeśli nowy kontener nie wstanie, stary wraca pod swoją nazwą i rusza jak wcześniej.
"""

from __future__ import annotations

from typing import Any

from deployra_common.i18n import tr
from deployra_common.jobs import Job
from deployra_common.schemas import AppSpec

from . import apps, compose, docker_svc, stackify

BACKUP_SUFFIX = "-pre-deployra"


def plan(client: Any, cid: str) -> dict[str, Any]:
    info = client.api.inspect_container(cid)
    config, host = info.get("Config") or {}, info.get("HostConfig") or {}
    labels = config.get("Labels") or {}
    name = (info.get("Name") or "").lstrip("/")
    problems = []
    if labels.get(docker_svc.SYSTEM_LABEL):
        problems.append(tr("node.adopt.system"))
    if labels.get(docker_svc.APP_LABEL):
        problems.append(tr("node.adopt.already"))
    if labels.get("com.docker.compose.project"):
        problems.append(tr("node.adopt.compose", project=labels["com.docker.compose.project"]))
    image_env: set[str] = set()
    image_cmd = None
    try:
        image_info = client.api.inspect_image(config.get("Image") or "")
        image_env = set((image_info.get("Config") or {}).get("Env") or [])
        image_cmd = (image_info.get("Config") or {}).get("Cmd")
    except Exception:  # noqa: BLE001 — obrazu już nie ma lokalnie: bierzemy wszystkie zmienne
        pass
    env = {}
    for item in config.get("Env") or []:
        if item in image_env or "=" not in item:
            continue
        key, _, value = item.partition("=")
        env[key] = value
    ports = []
    for key, bindings in sorted((host.get("PortBindings") or {}).items()):
        port, _, proto = key.partition("/")
        if proto != "tcp":
            continue
        for binding in bindings or []:
            if binding.get("HostPort"):  # port tylko dla 127.0.0.1 nie może po cichu stać się publiczny
                public = (binding.get("HostIp") or "") in ("", "0.0.0.0", "::")
                entry = {"container": int(port), "host": int(binding["HostPort"]) if public else None}
                if entry not in ports:
                    ports.append(entry)
    if not ports:  # nic nie wystawione — proponujemy pierwszy port z EXPOSE obrazu/kontenera
        exposed = sorted(int(k.split("/")[0]) for k in (config.get("ExposedPorts") or {}) if k.endswith("/tcp"))
        ports = [{"container": p, "host": None} for p in exposed[:1]]
    volumes = []
    for mount in info.get("Mounts") or []:
        if mount.get("Type") == "volume" and mount.get("Name"):
            volumes.append({"source": mount["Name"], "target": mount["Destination"], "read_only": not mount.get("RW", True)})
        elif mount.get("Type") == "bind" and mount.get("Source"):
            volumes.append({"source": mount["Source"], "target": mount["Destination"], "read_only": not mount.get("RW", True)})
    command = config.get("Cmd")
    try:
        whole = stackify.single(client, info)  # wersja compose: zachowuje też to, czego nie ma w zwykłej aplikacji
    except Exception:  # noqa: BLE001 — nietypowy kontener; zostaje zwykłe przejęcie
        whole = {"compose": None, "service": None, "extras": [], "notes": []}
    return {
        **whole,
        "name": name,
        "image": config.get("Image"),
        "command": command if command and command != image_cmd else None,
        "env": env,
        "ports": ports,
        "volumes": volumes,
        "memory_mb": int(host["Memory"] / 1024 / 1024) if host.get("Memory") else None,
        "cpus": round(host["NanoCpus"] / 1e9, 2) if host.get("NanoCpus") else None,
        "networks": sorted((info.get("NetworkSettings") or {}).get("Networks") or {}),
        "state": (info.get("State") or {}).get("Status"),
        "problems": problems,
    }


def adopt(ctx: Any, job: Job, cid: str, spec: AppSpec) -> dict[str, Any]:
    client = ctx.docker
    current = plan(client, cid)
    if current["problems"]:
        raise ValueError(current["problems"][0])
    if spec.source.kind == "compose":
        apps.check_stack_free(ctx, client, spec.model_copy(update={"takeover": False}))
    return _swap(ctx, job, client, [client.api.inspect_container(cid)], spec)


def adopt_stack(ctx: Any, job: Job, project: str, spec: AppSpec) -> dict[str, Any]:
    """Stack, którego nazwa nie może być identyfikatorem aplikacji (np. z „_”), staje na nowo pod innym projektem."""
    client = ctx.docker_for(spec.endpoint)
    infos = [info for _, info in stackify.stack_containers(client, project)]
    if not infos:
        raise ValueError(tr("node.stack_unmanaged"))
    if any(((info.get("Config") or {}).get("Labels") or {}).get(docker_svc.SYSTEM_LABEL) for info in infos):
        raise ValueError(tr("node.adopt.system"))
    apps.check_stack_free(ctx, client, spec.model_copy(update={"takeover": False}))
    return _swap(ctx, job, client, infos, spec)


def _swap(ctx: Any, job: Job, client: Any, infos: list[dict[str, Any]], spec: AppSpec) -> dict[str, Any]:
    """Odkłada stare kontenery jako kopie i stawia aplikację; gdy nie wstanie, wszystkie wracają pod swoje nazwy."""
    # kontener korzystający z sieci innego kontenera wstaje po nim
    infos = sorted(infos, key=lambda i: str((i.get("HostConfig") or {}).get("NetworkMode") or "").startswith("container:"))
    old = [{"id": info["Id"], "name": info["Name"].lstrip("/"), "backup": f"{info['Name'].lstrip('/')}{BACKUP_SUFFIX}"[:120],
            "restart": (info.get("HostConfig") or {}).get("RestartPolicy") or {"Name": "no"},
            "running": bool((info.get("State") or {}).get("Running"))} for info in infos]  # fmt: skip
    # dalej po ID — po zmianie nazwy stara nazwa już nic nie znaczy
    parked: list[dict[str, Any]] = []
    try:
        for box in reversed(old):
            job.log(tr("node.adopt.stopping", name=box["name"], backup=box["backup"]))
            parked.append(box)
            if box["running"]:
                client.api.stop(box["id"])
            client.api.rename(box["id"], box["backup"])
            client.api.update_container(box["id"], restart_policy={"Name": "no"})  # kopia nie wstaje sama po restarcie serwera
        result = apps.deploy(ctx, job, spec)
    except BaseException:
        apps.drop_failed(client, spec.slug)  # wraca oryginał, więc nieudana kopia nie jest potrzebna
        if spec.source.kind == "compose":
            compose.discard(job, compose.stacks_root(ctx.config.stacks_dir, spec.endpoint), spec.slug)
        for box in reversed(parked):
            _restore(client, job, box)
        raise
    if spec.cleanup:  # nowa wersja działa (i przeszła test, jeśli był) — stara kopia nie jest potrzebna
        try:
            for box in old:
                client.api.remove_container(box["id"], force=True)
                job.log(tr("node.adopt.backup_removed", backup=box["backup"]))
            return {**result, "backup": None}
        except Exception as exc:  # noqa: BLE001 — zostaje jako kopia
            job.log(tr("node.adopt.restore_failed", error=exc))
    backup = ", ".join(box["backup"] for box in old)
    job.log(tr("node.adopt.done", backup=backup))
    return {**result, "backup": backup}


def _restore(client: Any, job: Job, box: dict[str, Any]) -> None:
    job.log(tr("node.adopt.restoring", name=box["name"]))
    try:
        if client.api.inspect_container(box["id"])["Name"].lstrip("/") != box["name"]:
            client.api.rename(box["id"], box["name"])
        client.api.update_container(box["id"], restart_policy={k: v for k, v in box["restart"].items() if k in ("Name", "MaximumRetryCount")})
        if box["running"]:
            client.api.start(box["id"])
    except Exception as exc:  # noqa: BLE001 — zgłaszamy pierwotny błąd, ale zostawiamy ślad
        job.log(tr("node.adopt.restore_failed", error=exc))
