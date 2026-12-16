"""Bramka, która siedzi w sieci cudzego kontenera (`network_mode: container:wg-easy`), dostaje sieć hosta i NET_ADMIN.

Tak ustawiona bramka nie może być serwerem WireGuard: port i adres trzyma kontener, z którym dzieli sieć, a jego
zatrzymanie odcina też bramkę. Węzeł przestawia więc naraz wszystkie kontenery z tej sieci (bramka, nginx…) na sieć
hosta — jak w oficjalnym stacku — i zatrzymuje właściciela sieci. Panel może w tym czasie stracić łączność (łączy się
często właśnie przez ten VPN), dlatego całość, razem ze sprawdzeniem i cofnięciem, robi sam węzeł.

Stare kontenery czekają pod nazwą `<nazwa>-pre-host`, aż nowe wstaną, interfejs WireGuard ruszy i wróci choć jeden
klient, który był połączony. Inaczej wszystko wraca na swoje miejsce.
"""

from __future__ import annotations

import time
from typing import Any

from deployra_common.errors import CodedError
from deployra_common.i18n import tr
from deployra_common.jobs import Job, JobFailed

from . import docker_svc, inplace

BACKUP_SUFFIX = "-pre-host"
GATEWAY_IMAGE = "deployra-wg"
NODE_IMAGE = "deployra-backend"
ONLINE = 180  # s od ostatniego handshake'u
CODE = "DPL-HOST-NETWORK"


def _name(info: dict) -> str:
    return info["Name"].lstrip("/")


def _exec(client: Any, cid: str, cmd: list[str]) -> tuple[int, str]:
    try:
        eid = client.api.exec_create(cid, cmd)["Id"]
        out = client.api.exec_start(eid)
        return int(client.api.exec_inspect(eid).get("ExitCode") or 0), out.decode(errors="replace")
    except Exception as exc:  # noqa: BLE001 — kontener jeszcze wstaje albo nie ma w nim `wg`
        return 1, str(exc)


def handshakes(client: Any, cid: str, iface: str) -> dict[str, int] | None:
    """Klucz klienta → czas ostatniego handshake'u; None, gdy interfejs nie działa."""
    code, out = _exec(client, cid, ["wg", "show", iface, "latest-handshakes"])
    if code:
        return None
    found = {}
    for line in out.splitlines():
        cols = line.split()[-2:]  # `wg show all …` dokłada z przodu nazwę interfejsu
        if len(cols) == 2 and cols[1].isdigit():
            found[cols[0]] = int(cols[1])
    return found


def host_config(client: Any, info: dict, net_admin: bool) -> dict:
    """Ten sam kontener w sieci hosta. Opcje sieciowe z trybu `container:` (porty, nazwa hosta) nie mają tu sensu."""
    ref, image_id = info["Config"]["Image"], info["Image"]
    try:
        if client.api.inspect_image(ref)["Id"] != image_id:  # tag wskazuje już nowszy obraz — nie aktualizujemy przy okazji
            ref = image_id
    except Exception:  # noqa: BLE001 — tag usunięty, obraz nadal jest
        ref = image_id
    try:
        base = client.api.inspect_image(image_id).get("Config")
    except Exception:  # noqa: BLE001
        base = None
    config, _ = inplace.new_config(info, base, ref)
    for key in ("Hostname", "Domainname", "ExposedPorts"):
        config.pop(key, None)
    host = {**config["HostConfig"], "NetworkMode": "host"}
    for key in ("PortBindings", "PublishAllPorts", "Links", "Sysctls"):
        host.pop(key, None)
    if net_admin:
        host["CapAdd"] = [*[c for c in host.get("CapAdd") or [] if c.removeprefix("CAP_") != "NET_ADMIN"], "NET_ADMIN"]
    return {**config, "HostConfig": host}


def plan(client: Any, container: str, port: int) -> tuple[dict, dict, list[dict]]:
    """(bramka, właściciel sieci, pozostałe działające kontenery w tej sieci) — albo błąd, zanim cokolwiek ruszymy."""
    gateway = client.api.inspect_container(container)
    if GATEWAY_IMAGE not in gateway["Config"]["Image"]:
        raise CodedError(tr("node.hostnet.not_gateway", name=_name(gateway)), code=CODE, container=_name(gateway))
    mode = (gateway.get("HostConfig") or {}).get("NetworkMode") or ""
    if not mode.startswith("container:"):
        raise CodedError(tr("node.hostnet.not_shared", name=_name(gateway)), code=CODE, container=_name(gateway))
    owner = client.api.inspect_container(mode.removeprefix("container:"))
    modes = {f"container:{owner['Id']}", f"container:{_name(owner)}", f"container:{owner['Id'][:12]}"}
    others = []
    for summary in client.api.containers():
        if summary["Id"] in (gateway["Id"], owner["Id"]):
            continue
        info = client.api.inspect_container(summary["Id"])
        if (info.get("HostConfig") or {}).get("NetworkMode") in modes:
            others.append(info)
    for info in others:
        if NODE_IMAGE in info["Config"]["Image"]:  # podmieniłby sam siebie w połowie pracy
            raise CodedError(tr("node.hostnet.node_inside", name=_name(info)), code=CODE, container=_name(info))
    published = ((owner.get("HostConfig") or {}).get("PortBindings") or {}).get(f"{port}/udp") or []
    if published and not any(str(b.get("HostPort")) == str(port) for b in published):
        raise CodedError(tr("node.hostnet.port_mapped", port=port, host=published[0].get("HostPort")), code=CODE, container=_name(owner))
    return gateway, owner, others


def _policy(info: dict) -> dict:
    restart = (info.get("HostConfig") or {}).get("RestartPolicy") or {"Name": "no"}
    return {k: v for k, v in restart.items() if k in ("Name", "MaximumRetryCount")}


def _verify(client: Any, job: Job, gateway: str, others: list[str], iface: str, watch: set[str], since: int, wait: float) -> None:
    """Nowe kontenery działają, interfejs stoi i wrócił ktoś z połączonych wcześniej (gdy nikogo nie było — wystarczy interfejs)."""
    job.log(tr("node.hostnet.waiting", seconds=int(wait), count=len(watch)))
    deadline, seen_up = time.monotonic() + wait, False
    while True:
        dead = [c for c in [gateway, *others] if not client.api.inspect_container(c)["State"].get("Running")]
        live = None if dead else handshakes(client, gateway, iface)
        if live is not None:
            seen_up = True
            back = {key for key, at in live.items() if at >= since} & watch
            if back or not watch:
                job.log(tr("node.hostnet.back", count=len(back), total=len(watch)))
                return
        if time.monotonic() >= deadline:
            break
        time.sleep(min(3.0, wait / 10))
    if dead:
        raise JobFailed(tr("node.hostnet.dead", names=", ".join(_name(client.api.inspect_container(c)) for c in dead)))
    raise JobFailed(tr("node.hostnet.nobody", count=len(watch)) if seen_up else tr("node.hostnet.iface_down", iface=iface))


def switch(ctx: Any, job: Job, container: str, port: int, iface: str = "wgsrv0", wait: float = 120) -> dict:
    client = ctx.docker
    gateway, owner, others = plan(client, container, port)
    moved = [gateway, *others]
    now = int(time.time())
    watch = {key for key, at in (handshakes(client, owner["Id"], "all") or {}).items() if at and now - at < ONLINE}
    job.log(tr("node.hostnet.start", gateway=_name(gateway), owner=_name(owner), names=", ".join(_name(i) for i in moved), online=len(watch)))
    bodies = [(info, host_config(client, info, net_admin=info is gateway)) for info in moved]

    created: list[str] = []
    try:
        for info in moved:
            backup = _name(info) + BACKUP_SUFFIX
            stale = docker_svc.find_container(client, backup)
            if stale:
                client.api.remove_container(stale["Id"], force=True)
            client.api.rename(info["Id"], backup)
        for info, body in bodies:
            created.append(client.api.create_container_from_config(body, name=_name(info))["Id"])
        for info in [*moved, owner]:  # kopie nie mogą wstać same po restarcie serwera i zająć portów
            client.api.update_container(info["Id"], restart_policy={"Name": "no"})
        job.log(tr("node.hostnet.swapping", owner=_name(owner)))
        for info in [*moved, owner]:
            client.api.stop(info["Id"])
        since = int(time.time())
        for cid in created:
            client.api.start(cid)
        _verify(client, job, created[0], created[1:], iface, watch, since, wait)
    except BaseException as exc:
        job.log(tr("node.hostnet.restoring", owner=_name(owner), reason=exc))
        if created:
            logs = client.api.logs(created[0], tail=30)
            job.log(logs.decode(errors="replace").rstrip() if isinstance(logs, bytes) else "")
        _restore(client, job, created, moved, owner)
        raise

    for info in moved:
        try:
            client.api.remove_container(info["Id"], force=True)
        except Exception as exc:  # noqa: BLE001 — zostaje zatrzymana kopia, niczego nie blokuje
            job.log(tr("node.adopt.restore_failed", error=exc))
    stack = (gateway["Config"].get("Labels") or {}).get("com.docker.compose.project")
    if stack:
        job.log("⚠ " + tr("node.hostnet.stack_note", stack=stack, owner=_name(owner)))
    job.log(tr("node.hostnet.done", owner=_name(owner)))
    return {"gateway": _name(gateway), "stopped": _name(owner), "moved": [_name(i) for i in moved]}


def _restore(client: Any, job: Job, created: list[str], moved: list[dict], owner: dict) -> None:
    """Każdy krok osobno: błąd przy jednym kontenerze nie może zostawić wyłączonego VPN-u."""

    def step(action: Any, *args: Any, **kwargs: Any) -> None:
        try:
            action(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001
            job.log(tr("node.adopt.restore_failed", error=exc))

    for cid in created:
        step(client.api.remove_container, cid, force=True)
    for info in [owner, *moved]:  # właściciel sieci pierwszy — reszta do niej dołącza
        if _name(client.api.inspect_container(info["Id"])) != _name(info):
            step(client.api.rename, info["Id"], _name(info))
        step(client.api.update_container, info["Id"], restart_policy=_policy(info))
    for info in [owner, *moved]:
        if (info.get("State") or {}).get("Running") and not client.api.inspect_container(info["Id"])["State"].get("Running"):
            step(client.api.start, info["Id"])
        if info is owner:  # VPN właściciela ma wstać pierwszy — bramka w tej samej sieci nie może zająć mu portu
            for _ in range(20):
                if handshakes(client, owner["Id"], "all"):
                    break
                time.sleep(1)
    job.log(tr("node.hostnet.restored"))


def run(ctx: Any, job: Job, container: str, port: int, iface: str = "wgsrv0", wait: float = 120) -> dict:
    lock = ctx.deploy_lock("host-network")
    if not lock.acquire(blocking=False):
        raise JobFailed(tr("node.app.busy"))
    try:
        return switch(ctx, job, container, port, iface, wait)
    finally:
        lock.release()
