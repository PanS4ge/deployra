"""Wdrażanie aplikacji na węźle (obraz / compose / statyczna / Git / z plików) z rollbackiem.

Aplikacja może trafić na Docker hosta (`local`) albo — na Proxmoxie — do
wybranego kontenera LXC (`ct-<vmid>`). Wtedy bramka łączy się z IP tego CT.

Wdrożenie bez przestojów (`zero_downtime`): nowy kontener startuje obok starego na
nowym porcie i czeka na test zdrowia. Węzeł zwraca wynik z `handover=True`; panel
przełącza bramkę na nowy port, a dopiero potem wywołuje `commit_handover` (stary
kontener znika po chwili, nowy przejmuje nazwę). Gdy test się nie uda, `abort`/błąd
zostawia stary kontener bez zmian.
"""

from __future__ import annotations

import http.client
import shutil
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any

from deployra_common.i18n import tr
from deployra_common.jobs import Job, JobFailed
from deployra_common.netstat import parse_listening
from deployra_common.schemas import AppSpec, ContainerSpec, PortMap, VolumeMount, check_slug

from . import compose, docker_svc, git_build, ports, runtime, stackify, static_sites, vpn

KEEP_BUILDS = 3


def container_name(slug: str) -> str:
    return f"app-{check_slug(slug)}"


def next_name(slug: str) -> str:
    """Tymczasowa nazwa nowej wersji podczas wdrożenia bez przestojów."""
    return f"{container_name(slug)}-next"


def http_status(url: str) -> int | None:
    """Kod odpowiedzi HTTP spod adresu z węzła; None, gdy nic nie odpowiada."""
    try:
        with urllib.request.urlopen(url, timeout=5) as response:  # noqa: S310 — adres budujemy z własnego portu
            return response.status
    except urllib.error.HTTPError as exc:
        return exc.code
    except (OSError, ValueError, http.client.HTTPException):
        return None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _record(ctx: Any, slug: str, **info: Any) -> dict:
    def change(apps: dict) -> dict:
        kept = {k: v for k, v in apps.get(slug, {}).items() if k != "handover"}  # oczekujące przełączenie już załatwione
        apps[slug] = {**kept, **info, "deployed_at": _now()}
        return apps

    return ctx.state.mutate("apps", change)[slug]


def _wait_running(client: Any, cid: str, seconds: float = 6.0) -> bool:
    """Czeka kilka sekund: kontener, który padł albo się restartuje, uznajemy za nieudany."""
    deadline = time.time() + seconds
    while True:
        state = client.api.inspect_container(cid)["State"]
        if state.get("Status") in ("exited", "dead") or state.get("Restarting"):
            return False
        if time.time() >= deadline:
            return bool(state.get("Running"))
        time.sleep(0.5)


def _container_spec(
    ctx: Any,
    spec: AppSpec,
    image: str,
    host_port: int | None,
    name: str | None = None,
    existing_info: dict | None = None,
) -> ContainerSpec:
    extra = runtime.container_extras(ctx.config, spec) if spec.source.kind == "runtime" else {}

    # Auto-detekcja wolumenów z istniejącego kontenera, jeśli specyfikacja nie ma własnych
    volumes = list(extra.get("volumes", spec.volumes) or [])
    if not volumes and existing_info:
        for m in existing_info.get("Mounts") or []:
            src, dst, rw = m.get("Source"), m.get("Destination"), m.get("RW", True)
            if src and dst and not dst.startswith("/run/deployra"):
                mode = not rw
                if m.get("Type") == "volume" and m.get("Name"):
                    volumes.append(VolumeMount(source=m["Name"], target=dst, read_only=mode))
                elif m.get("Type") == "bind" and not src.startswith("/var/lib/docker/volumes/"):
                    volumes.append(VolumeMount(source=src, target=dst, read_only=mode))

    # Podstawowa sieć kontenera
    network = ctx.config.docker_network
    if existing_info:
        nets = list((existing_info.get("NetworkSettings") or {}).get("Networks", {}).keys())
        non_def = [n for n in nets if n not in ("bridge", "host", "none")]
        if non_def and non_def[0] in ("deployra", ctx.config.docker_network):
            network = non_def[0]

    command = extra.get("command") or (spec.source.command if spec.source.kind == "image" else None)
    if not command and existing_info and spec.source.kind == "image":
        existing_cmd = (existing_info.get("Config") or {}).get("Cmd")
        if existing_cmd and isinstance(existing_cmd, list):
            command = existing_cmd

    working_dir = extra.get("working_dir")
    if not working_dir and existing_info:
        working_dir = (existing_info.get("Config") or {}).get("WorkingDir") or None

    return ContainerSpec(
        name=name or container_name(spec.slug),
        image=image,
        command=command,
        working_dir=working_dir,
        env=extra.get("env", spec.runtime_env()),
        ports=[PortMap(container=spec.container_port, host=host_port)] if host_port and spec.container_port else [],
        volumes=volumes,
        labels={docker_svc.APP_LABEL: spec.slug},
        memory_mb=spec.memory_mb,
        cpus=spec.cpus,
        network=spec.network or network,
        confined=bool(spec.network),
    )


PARKED_SUFFIX = "-previous"
FAILED_SUFFIX = ".failed"  # kropki nie ma w żadnej nazwie aplikacji, więc nie pomyli się z inną
LISTEN_WAIT = 15.0  # ile sekund czekać, aż aplikacja w kontenerze zacznie słuchać
PREFERRED_PORTS = (80, 8080, 3000, 8000, 5000, 443)


def listening_ports(client: Any, cid: str) -> dict[int, bool] | None:
    """Na czym naprawdę słucha aplikacja w kontenerze; None, gdy nie da się sprawdzić (obraz bez `cat`, distroless)."""
    try:
        eid = client.api.exec_create(cid, ["cat", "/proc/net/tcp", "/proc/net/tcp6"])["Id"]
        raw = client.api.exec_start(eid)
    except Exception:  # noqa: BLE001
        return None
    text = raw.decode(errors="replace") if isinstance(raw, bytes) else str(raw or "")
    if "local_address" not in text:
        return None
    return parse_listening(text)


def check_listen_port(ctx: Any, job: Job, client: Any, cid: str, port: int | None) -> int | None:
    """Po starcie: czy aplikacja słucha na porcie, na który kierujemy ruch. Zwraca port, na który trzeba przepiąć
    (gdy słucha gdzie indziej), albo None, gdy wszystko gra lub nie da się tego stwierdzić."""
    if not port:
        return None
    deadline = time.time() + getattr(ctx, "listen_wait", LISTEN_WAIT)
    found: dict[int, bool] | None = None
    while True:
        found = listening_ports(client, cid)
        if found is None:
            return None
        if found.get(port):
            job.log(tr("node.app.listen_ok", port=port))
            return None
        if time.time() >= deadline:
            break
        time.sleep(1.0)
    if port in found:  # słucha, ale tylko na 127.0.0.1 — z zewnątrz kontenera nic się nie połączy
        job.log(tr("node.app.listen_loopback", port=port))
        return None
    public = sorted(p for p, any_addr in found.items() if any_addr)
    if not public:
        job.log(tr("node.app.listen_none", port=port))
        return None
    better = next((p for p in PREFERRED_PORTS if p in public), public[0])
    job.log(tr("node.app.listen_moved", port=port, real=better, ports=", ".join(map(str, public))))
    return better


def bound_port(client: Any, name: str, host_port: int | None) -> int | None:
    """Port w kontenerze, na który działający kontener aplikacji kieruje port hosta — z Dockera, nie z ustawień."""
    if not host_port:
        return None
    # 1. Sprawdź kontener po nazwie
    existing = docker_svc.find_container(client, name)
    # 2. Sprawdź zaparkowany kontener
    if not existing:
        existing = docker_svc.find_container(client, name + PARKED_SUFFIX)
    # 3. Sprawdź dowolny kontener publikujący ten port hosta
    if not existing:
        try:
            for c in client.api.containers(all=True):
                for p in c.get("Ports") or []:
                    if p.get("PublicPort") == host_port or p.get("host") == host_port:
                        existing = c
                        break
                if existing:
                    break
        except Exception:
            pass
    if not existing:
        return None
    bindings = (client.api.inspect_container(existing["Id"]).get("HostConfig") or {}).get("PortBindings") or {}
    for key, targets in bindings.items():
        if key.endswith("/udp"):
            continue
        if any(str((t or {}).get("HostPort")) == str(host_port) for t in targets or []):
            try:
                return int(key.split("/")[0])
            except ValueError:
                return None
    return None


def detect_image_port(client: Any, image: str, current_port: int | None, host_port: int | None) -> int | None:
    """Wykrywa port kontenera z ExposedPorts obrazu Docker, gdy port w kontenerze jest równy portowi hosta lub nieustawiony."""
    if current_port and current_port != host_port:
        return current_port
    try:
        img_info = client.api.inspect_image(image)
        exposed = (img_info.get("Config") or {}).get("ExposedPorts") or {}
        tcp_ports = []
        for p in exposed.keys():
            parts = p.split("/")
            if len(parts) == 1 or parts[1] == "tcp":
                try:
                    tcp_ports.append(int(parts[0]))
                except ValueError:
                    pass
        if not tcp_ports:
            return current_port
        if 80 in tcp_ports:
            return 80
        return tcp_ports[0]
    except Exception:
        pass
    return current_port


def real_port(client: Any, job: Job, spec: AppSpec, host_port: int | None) -> AppSpec:
    """Zmiana wersji (naprawa, aktualizacja obrazu) nie zmienia portów: gdy ustawienia mówią co innego niż działający
    kontener (np. 20000 zamiast 80 po dopisaniu aplikacji), nowa wersja dostaje port z działającego kontenera lub obrazu."""
    if not (spec.verify or spec.refresh_image) or not spec.container_port:
        return spec
    real = bound_port(client, container_name(spec.slug), host_port)
    if not real and spec.source.kind == "image":
        real = detect_image_port(client, spec.source.image, spec.container_port, host_port)
    if real and real != spec.container_port:
        job.log(tr("node.app.port_from_container", port=real, configured=spec.container_port))
        return spec.model_copy(update={"container_port": real})
    return spec


def _park(client: Any, name: str) -> dict | None:
    """Poprzednia wersja schodzi na bok (zatrzymana, inna nazwa, bez restartu), zamiast znikać — przy błędzie wraca 1:1."""
    existing = docker_svc.find_container(client, name)
    if not existing:
        return None
    info = client.api.inspect_container(existing["Id"])
    parked = {"id": info["Id"], "image": info["Config"]["Image"], "running": bool((info.get("State") or {}).get("Running")),
              "restart": (info.get("HostConfig") or {}).get("RestartPolicy") or {"Name": "no"}}  # fmt: skip
    stale = docker_svc.find_container(client, name + PARKED_SUFFIX)
    if stale:  # resztka po przerwanym wdrożeniu
        client.api.remove_container(stale["Id"], force=True)
    if parked["running"]:
        client.api.stop(parked["id"])
    client.api.rename(parked["id"], name + PARKED_SUFFIX)
    client.api.update_container(parked["id"], restart_policy={"Name": "no"})
    return parked


def _unpark(client: Any, job: Job, parked: dict, name: str) -> None:
    job.log(tr("node.app.restoring", image=parked["image"]))
    try:
        client.api.rename(parked["id"], name)
        client.api.update_container(parked["id"], restart_policy={k: v for k, v in parked["restart"].items() if k in ("Name", "MaximumRetryCount")})
        if parked["running"]:
            client.api.start(parked["id"])
    except Exception as exc:  # noqa: BLE001 — zgłaszamy pierwotny błąd, ślad zostaje w logu
        job.log(tr("node.adopt.restore_failed", error=exc))


def failed_name(slug: str) -> str:
    """Kontener aplikacji, która jeszcze nigdy nie wstała. Zostaje zatrzymany, żeby dało się wejść w jego pliki i je poprawić;
    osobna nazwa sprawia, że następne wdrożenie niczego z niego nie dziedziczy (polecenia, portu, wolumenów)."""
    return container_name(slug) + FAILED_SUFFIX


def drop_failed(client: Any, slug: str) -> None:
    found = docker_svc.find_container(client, failed_name(slug))
    if found:
        client.api.remove_container(found["Id"], force=True)


def _keep_failed(client: Any, job: Job, slug: str, cid: str) -> None:
    """Kontener, który nie wstał, a nie ma poprzedniej wersji: zatrzymujemy go zamiast usuwać."""
    try:
        drop_failed(client, slug)  # po poprzedniej nieudanej próbie
        client.api.stop(cid)
        client.api.rename(cid, failed_name(slug))
        job.log(tr("node.app.failed_kept"))
    except Exception:  # noqa: BLE001 — nie udało się zachować, więc sprzątamy jak zwykle
        try:
            client.api.remove_container(cid, force=True)
        except Exception:  # noqa: BLE001 — już go nie ma
            pass


def _settle_failed(client: Any, slug: str) -> None:
    """Przed wdrożeniem: kontener naprawiony w plikach i uruchomiony ręcznie staje się zwykłą poprzednią wersją (wróci,
    gdy nowa nie wstanie), a taki w pętli restartów zatrzymujemy, żeby nie trzymał portu."""
    found = docker_svc.find_container(client, failed_name(slug))
    if not found:
        return
    if found.get("State") == "running" and not docker_svc.find_container(client, container_name(slug)):
        client.api.rename(found["Id"], container_name(slug))
    elif found.get("State") in ("running", "restarting", "paused"):
        client.api.stop(found["Id"])


def _prepare_runtime(ctx: Any, job: Job, spec: AppSpec, client: Any) -> tuple[str, str | None]:
    """`runtime.prepare`; gdy instalacja zależności się nie uda, a aplikacja nie ma jeszcze kontenera, zostaje nieuruchomiony
    kontener z jej plikami — bez niego nie dałoby się poprawić np. package.json w przeglądarce plików."""
    try:
        return runtime.prepare(ctx, job, spec, client)
    except JobFailed:
        if not spec.source.git_url and not any(docker_svc.find_container(client, name) for name in (container_name(spec.slug), failed_name(spec.slug))):
            try:
                box = _container_spec(ctx, spec, runtime.runtime_of(spec).run_image(), None, name=failed_name(spec.slug))
                docker_svc.run_container(client, box, start=False)
                job.log(tr("node.app.failed_kept"))
            except Exception:  # noqa: BLE001 — np. obrazu jeszcze nie ma; pliki można wgrać ZIP-em
                pass
        raise


def _other_networks(info: dict | None, own: str | None) -> list[str]:
    """Dodatkowe sieci, w których był poprzedni kontener (np. compose stack)."""
    nets = ((info or {}).get("NetworkSettings") or {}).get("Networks") or {}
    return [n for n in nets if n not in ("bridge", "host", "none", own)]


def _asleep(spec: AppSpec) -> bool:
    """Zimna kopia procesu bez portu (bot): nie uruchamiamy jej nawet na próbę, bo dwa takie same boty odpowiadałyby naraz."""
    return spec.cold and (spec.background or not spec.container_port)


def _launch(ctx: Any, job: Job, client: Any, spec: AppSpec, container: ContainerSpec, extra: list[str]) -> str:
    """Uruchamia kontener aplikacji; z `spec.vpn` najpierw tunel, który przejmuje jej sieci i port hosta."""
    if spec.vpn:
        tunnel = vpn.start(ctx, job, client, spec.slug, spec.vpn, container.network or ctx.config.docker_network, extra, container.ports,
                           container_name(spec.slug))  # fmt: skip
        return docker_svc.run_container(client, container.model_copy(update={"network": f"container:{tunnel}", "ports": []}), log=job.log)
    cid = docker_svc.run_container(client, container, start=not _asleep(spec), log=job.log)
    for name in extra:
        try:
            client.api.connect_container_to_network(cid, name)
        except Exception:  # noqa: BLE001 — sieci mogło już nie być
            pass
    return cid


def replace_container(ctx: Any, job: Job, spec: AppSpec, image: str, host_port: int | None, report: dict | None = None) -> str:
    """Zastępuje kontener aplikacji nowym. Poprzedni czeka zatrzymany obok; jeśli nowy nie wstanie (albo nie przejdzie
    testu HTTP), wraca dokładnie poprzedni kontener — z jego portami, zmiennymi i wolumenami, nie odtworzony z ustawień.
    Tak samo poprzedni tunel WireGuard, jeśli aplikacja go miała."""
    client = ctx.docker_for(spec.endpoint)
    name = container_name(spec.slug)
    existing = docker_svc.find_container(client, name)
    old_tunnel = docker_svc.find_container(client, vpn.container_name(spec.slug))
    existing_info = None
    if existing:
        try:
            existing_info = client.api.inspect_container(existing["Id"])
        except Exception:
            pass
    elif host_port and not spec.network:
        try:
            for c in client.api.containers(all=True):
                for p in c.get("Ports") or []:
                    if p.get("PublicPort") == host_port or p.get("host") == host_port:
                        existing_info = client.api.inspect_container(c["Id"])
                        break
                if existing_info:
                    break
        except Exception:
            pass

    with_networks = client.api.inspect_container(old_tunnel["Id"]) if old_tunnel else existing_info  # z tunelem sieci trzyma on
    parked = parked_tunnel = None
    if existing:
        job.log(tr("node.app.stopping_previous", image=client.api.inspect_container(existing["Id"])["Config"]["Image"]))
        parked = _park(client, name)
    cid = None
    try:
        parked_tunnel = _park(client, vpn.container_name(spec.slug))  # trzyma port hosta, więc schodzi przed startem nowej wersji
        container_spec = _container_spec(ctx, spec, image, host_port, existing_info=existing_info)
        if host_port:
            job.log(tr("node.app.starting", name=name, image=image, host_port=host_port, port=container_spec.ports[0].container if container_spec.ports else spec.container_port))
        else:
            job.log(tr("node.app.starting_worker", name=name, image=image))
        extra = [] if spec.network else _other_networks(with_networks, container_spec.network)
        cid = _launch(ctx, job, client, spec, container_spec, extra)
        if _asleep(spec) or _wait_running(client, cid, ctx.wait_seconds):
            real = None if _asleep(spec) else check_listen_port(ctx, job, client, cid, container_spec.ports[0].container if container_spec.ports else None)
            if real and container_spec.ports:  # zły port w ustawieniach — kontener od nowa, z portem, na którym aplikacja słucha
                client.api.remove_container(cid, force=True)
                cid = None
                vpn.remove(client, spec.slug)
                spec = spec.model_copy(update={"container_port": real})
                container_spec = _container_spec(ctx, spec, image, host_port, existing_info=existing_info)
                job.log(tr("node.app.starting", name=name, image=image, host_port=host_port, port=real))
                cid = _launch(ctx, job, client, spec, container_spec, extra)
                if report is not None:
                    report["container_port"] = real
                if not _wait_running(client, cid, ctx.wait_seconds):
                    job.log(tr("node.app.crashed"))
                    logs = client.api.logs(cid, tail=40).decode(errors="replace")
                    job.log(logs.rstrip() or tr("node.app.no_logs"))
                    raise JobFailed(tr("node.app.failed"))
            if _verified(ctx, job, spec, client, cid, host_port):
                if spec.cold and not _asleep(spec):  # wstała, więc zadziała też w potrzebie
                    client.api.stop(cid)
                job.log(tr("node.app.copy_ready" if spec.cold else "node.app.running"))
                if parked_tunnel:
                    client.api.remove_container(parked_tunnel["id"], force=True)
                if parked:
                    client.api.remove_container(parked["id"], force=True)
                    if spec.cleanup and parked["image"] != image:
                        _drop_image(client, job, parked["image"])
                return cid
            job.log(tr("node.app.verify_failed"))
        else:
            job.log(tr("node.app.crashed"))
        logs = client.api.logs(cid, tail=40).decode(errors="replace")
        job.log(logs.rstrip() or tr("node.app.no_logs"))
        raise JobFailed(tr("node.app.failed"))
    except BaseException as exc:
        if not cid:  # kontener powstał, ale nie dał się uruchomić (np. nie ma takiego polecenia) — poprzedni czeka już pod inną nazwą
            try:
                cid = (docker_svc.find_container(client, name) or {}).get("Id")
            except Exception:  # noqa: BLE001 — Docker nie odpowiada; poprzednia wersja i tak ma wrócić
                pass
        if cid and not parked and isinstance(exc, Exception):
            _keep_failed(client, job, spec.slug, cid)
        elif cid:
            try:
                client.api.remove_container(cid, force=True)
            except Exception:  # noqa: BLE001 — już go nie ma
                pass
        try:
            vpn.remove(client, spec.slug)  # nowy tunel; poprzedni czeka pod inną nazwą
        except Exception as exc:  # noqa: BLE001 — poprzednia wersja ma wrócić mimo wszystko
            job.log(tr("node.adopt.restore_failed", error=exc))
        if parked_tunnel:  # pierwszy, bo aplikacja korzysta z jego sieci
            _unpark(client, job, parked_tunnel, vpn.container_name(spec.slug))
            if parked_tunnel["running"]:
                vpn.armed(client, parked_tunnel["id"])
        if parked:
            _unpark(client, job, parked, name)
        raise


def _verified(ctx: Any, job: Job, spec: AppSpec, client: Any, cid: str, host_port: int | None) -> bool:
    """`spec.verify` (zmiana wersji przy naprawie/aktualizacji): aplikacja musi odpowiedzieć kodem < 500, nie tylko działać."""
    if not spec.verify or not host_port or not spec.container_port:
        return True
    domain = spec.domains[0] if spec.domains else None
    url = _health_url(ctx.endpoints.get(spec.endpoint), host_port, spec.health_path or "/", domain=domain)
    return _wait_healthy(ctx, job, url, lambda: client.api.inspect_container(cid)["State"])


def _drop_image(client: Any, job: Job, image: str) -> None:
    """Stary obraz po zmianie wersji — tylko gdy nikt go już nie używa (Docker sam odmówi, jeśli używa)."""
    try:
        client.api.remove_image(image)
        job.log(tr("node.app.image_removed", image=image))
    except Exception:  # noqa: BLE001 — obraz używa inny kontener albo już go nie ma
        pass


def _health_url(endpoint: Any, host_port: int, path: str, domain: str | None = None) -> str:
    """Adres testu zdrowia od strony węzła.

    Jeśli podano domenę (wyciągniętą z AppSpec.domains), sprawdza przez nią na porcie 80 —
    przydatne gdy bramka jest już przestawiona i aplikacja odpowiada tylko po domenie.
    W przeciwnym razie: kontener LXC → IP CT, Docker hosta → localhost.
    """
    if domain:
        return f"http://{domain}{path}"
    host = (endpoint.ip or "127.0.0.1") if endpoint.kind == "lxc" else "127.0.0.1"
    return f"http://{host}:{host_port}{path}"


def _wait_healthy(ctx: Any, job: Job, url: str, check: Any) -> bool:
    """Co sekundę pyta adres testu zdrowia, aż odpowie kodem < 500 albo minie limit czasu."""
    job.log(tr("node.app.health_wait", url=url))
    deadline = time.time() + ctx.health_timeout
    last: int | None = None
    while True:
        state = check()
        if state.get("Status") in ("exited", "dead") or state.get("Restarting"):
            return False
        if state.get("Running"):
            last = http_status(url)
            if last is not None and last < 500:
                job.log(tr("node.app.health_ok", status=last))
                return True
        if time.time() >= deadline:
            job.log(tr("node.app.health_timeout", url=url, timeout=int(ctx.health_timeout),
                       last=last if last is not None else tr("node.app.health_no_answer")))  # fmt: skip
            return False
        time.sleep(ctx.health_interval)


def git_image(ctx: Any, job: Job, spec: AppSpec) -> tuple[str, str]:
    """Klon repozytorium i obraz z Dockerfile; zwraca (tag obrazu, sha commita)."""
    if spec.prebuilt:  # zbudował go inny węzeł, tu wystarczy wczytać
        from . import image_transfer

        return image_transfer.load(ctx, job, ctx.docker_for(spec.endpoint), spec.prebuilt)
    cfg = ctx.config
    repo, sha = git_build.checkout(
        job, cfg.builds_dir, cfg.data_dir, spec.slug, spec.source.git_url, spec.source.git_branch,
        spec.source.git_token, spec.source.git_ssh_key, spec.source.git_commit,
    )  # fmt: skip
    tag = f"deployra/{spec.slug}:{sha[:12]}"
    if spec.source.git_commit and not spec.refresh_image and built(ctx.docker_for(spec.endpoint), tag):  # powrót: dokładnie ten sam obraz co wtedy
        job.log(tr("node.app.build_reused", image=tag))
        return tag, sha
    git_build.build(job, repo, spec.source.dockerfile, spec.source.build_context, tag, env=ctx.endpoints.docker_host_env(spec.endpoint),
                    build_args=spec.build_env(), pull=spec.refresh_image)  # fmt: skip
    return tag, sha


def built(client: Any, tag: str) -> bool:
    try:
        return any(tag in (image.get("RepoTags") or []) for image in client.api.images(name=tag.partition(":")[0]))
    except Exception:  # noqa: BLE001 — bez tej wiedzy po prostu budujemy od nowa
        return False


def _identity(ctx: Any, client: Any, spec: AppSpec) -> dict[str, Any]:
    """Co dokładnie zostało wdrożone — panel zapisuje to w historii, żeby dało się wrócić do tej samej wersji."""
    try:
        if spec.prebuilt:
            return {"subject": spec.prebuilt.subject}
        if spec.source.git_url:
            return {"subject": git_build.subject(ctx.config.builds_dir / spec.slug / "repo")}
        if spec.source.kind == "image":
            repo = (spec.source.image or "").partition("@")[0]
            repo = repo.rpartition(":")[0] if ":" in repo.rpartition("/")[2] else repo
            digests = client.api.inspect_image(spec.source.image).get("RepoDigests") or []
            return {"digest": next((d.partition("@")[2] for d in digests if d.partition("@")[0].endswith(repo.rpartition("/")[2])), None), "repo": repo}
    except Exception as exc:  # noqa: BLE001 — wdrożenie się udało, najwyżej nie będzie do czego wrócić
        return {"identity_error": str(exc)[:200]}
    return {}


def _handover_deploy(ctx: Any, job: Job, spec: AppSpec, base: dict, previous: dict) -> dict:
    """Wdrożenie bez przestojów, krok 1: nowa wersja obok starej, na nowym porcie, po teście zdrowia.

    Stara wersja działa dalej bez zmian. Zapisujemy oczekujące przełączenie; bramkę przełącza panel,
    a potem `commit_handover`. Błąd po stronie węzła zostawia stary kontener i zwalnia nowy.
    """
    cfg, kind = ctx.config, spec.source.kind
    client = ctx.docker_for(spec.endpoint)
    endpoint = ctx.endpoints.get(spec.endpoint)
    if kind == "runtime":
        image, sha = _prepare_runtime(ctx, job, spec, client)
        extra = {"runtime": spec.source.runtime, "sha": sha}
    elif kind == "image":
        image = docker_svc.pull_image(client, job, spec.source.image)
        extra = {"previous_image": previous.get("image")}
        spec = real_port(client, job, spec, previous.get("host_port"))
    else:
        image, sha = git_image(ctx, job, spec)
        extra = {"previous_image": previous.get("image"), "sha": sha}

    stale = docker_svc.find_container(client, next_name(spec.slug))  # pozostałość po przerwanym wdrożeniu
    if stale:
        job.log(tr("node.app.handover_stale", name=next_name(spec.slug)))
        client.api.remove_container(stale["Id"], force=True)
    host_port = ports.allocate_spare(ctx.state, client, spec.slug, cfg.port_pool, check_host=endpoint.kind == "host")
    job.log(tr("node.app.handover_starting", name=next_name(spec.slug), image=image, host_port=host_port, port=spec.container_port))
    try:
        cid = docker_svc.run_container(client, _container_spec(ctx, spec, image, host_port, name=next_name(spec.slug)), log=job.log)
    except Exception:
        ports.release_spare(ctx.state, spec.slug)
        raise

    if not _wait_running(client, cid, ctx.wait_seconds):
        healthy = False
        job.log(tr("node.app.crashed"))
    elif spec.health_path:
        healthy = _wait_healthy(ctx, job, _health_url(endpoint, host_port, spec.health_path),
                                lambda: client.api.inspect_container(cid)["State"])  # fmt: skip
    else:
        healthy = True
        job.log(tr("node.app.health_running"))
    if not healthy:
        job.log(client.api.logs(cid, tail=40).decode(errors="replace").rstrip() or tr("node.app.no_logs"))
        if docker_svc.find_container(client, container_name(spec.slug)):
            client.api.remove_container(cid, force=True)
            job.log(tr("node.app.handover_kept"))
        else:  # pierwsze wdrożenie — nie ma starej wersji
            _keep_failed(client, job, spec.slug, cid)
        ports.release_spare(ctx.state, spec.slug)
        raise JobFailed(tr("node.app.failed"))

    if kind == "git":
        prune_builds(client, spec.slug, keep={image, previous.get("image")}, job=job)
    record = {**base, **extra, "image": image, "host_port": host_port, "container": cid}
    ctx.state.mutate("apps", lambda apps: {**apps, spec.slug: {**apps.get(spec.slug, {}), "handover": record}})
    job.log(tr("node.app.handover_ready", host_port=host_port))
    return {"host_port": host_port, "upstream_host": base["upstream_host"], "handover": True, "container_port": spec.container_port,
            "sha": extra.get("sha")}  # fmt: skip


def commit_handover(ctx: Any, job: Job, slug: str) -> dict:
    """Wdrożenie bez przestojów, krok 2: bramka już ma nowy port — stara wersja znika, nowa przejmuje nazwę."""
    lock = ctx.deploy_lock(slug)
    if not lock.acquire(blocking=False):
        raise JobFailed(tr("node.app.busy"))
    try:
        record = (ctx.state.get("apps", {}).get(slug) or {}).get("handover")
        if not record:
            raise JobFailed(tr("node.app.no_handover"))
        client = ctx.docker_for(record["endpoint"])
        name = container_name(slug)
        old = docker_svc.find_container(client, name)
        ports.commit_spare(ctx.state, slug)
        _record(ctx, slug, **record)
        if old:
            job.log(tr("node.app.handover_grace", seconds=int(ctx.handover_grace)))
            time.sleep(ctx.handover_grace)
            client.api.remove_container(old["Id"], force=True)
            job.log(tr("node.app.container_removed", name=name))
        client.api.rename(record["container"], name)
        drop_failed(client, slug)
        job.log(tr("node.app.handover_done", host_port=record["host_port"]))
        return {"host_port": record["host_port"]}
    finally:
        lock.release()


def abort_handover(ctx: Any, job: Job, slug: str) -> dict:
    """Wycofanie przed przełączeniem bramki: usuwa nową wersję, stara zostaje nietknięta."""
    lock = ctx.deploy_lock(slug)
    if not lock.acquire(blocking=False):
        raise JobFailed(tr("node.app.busy"))
    try:
        info = ctx.state.get("apps", {}).get(slug) or {}
        record = info.get("handover")
        if record:
            try:
                client = ctx.docker_for(record["endpoint"])
                client.api.remove_container(record["container"], force=True)
            except Exception:  # noqa: BLE001 — kontenera mogło już nie być, a stan i tak sprzątamy
                pass
            job.log(tr("node.app.handover_aborted"))
        ports.release_spare(ctx.state, slug)
        _drop_handover(ctx, slug)
        return {"host_port": info.get("host_port")}
    finally:
        lock.release()


def _drop_handover(ctx: Any, slug: str) -> None:
    def change(apps: dict) -> dict:
        if slug in apps:
            apps[slug] = {k: v for k, v in apps[slug].items() if k != "handover"}
        return apps

    ctx.state.mutate("apps", change)


def deploy(ctx: Any, job: Job, spec: AppSpec) -> dict:
    lock = ctx.deploy_lock(spec.slug)
    if not lock.acquire(blocking=False):
        raise JobFailed(tr("node.app.busy"))
    try:
        client = ctx.docker_for(spec.endpoint)
        _settle_failed(client, spec.slug)
        result = _deploy(ctx, job, spec)
        if not result.get("handover"):  # przy przełączaniu ruchu robi to `commit_handover`
            drop_failed(client, spec.slug)
        return {**result, **_identity(ctx, client, spec)}
    finally:
        lock.release()


def _deploy(ctx: Any, job: Job, spec: AppSpec) -> dict:
    cfg, kind = ctx.config, spec.source.kind
    endpoint = ctx.endpoints.get(spec.endpoint)
    client = ctx.docker_for(spec.endpoint)
    docker_env = ctx.endpoints.docker_host_env(spec.endpoint)
    previous = ctx.state.get("apps", {}).get(spec.slug, {})
    if previous.get("endpoint", "local") != spec.endpoint and previous.get("host_port"):
        raise JobFailed(tr("node.app.other_endpoint"))
    base = {"kind": kind, "endpoint": spec.endpoint, "upstream_host": endpoint.ip if endpoint.kind == "lxc" else None,
            "vpn": vpn.record(spec.vpn)}  # fmt: skip
    if spec.network:  # wolumeny konta z przydziałem znikają razem z aplikacją
        base["own_volumes"] = [v.source for v in spec.volumes if v.source.startswith(f"{spec.network}-{spec.slug}-")]
    if endpoint.kind == "lxc":
        job.log(tr("node.app.target", name=endpoint.name, vmid=endpoint.vmid, ip=endpoint.ip or "?"))

    if kind == "static" or (kind == "git" and spec.source.git_static_dir):
        static_sites.ensure_site_dir(cfg.sites_dir, spec.slug)
        sha = None
        if kind == "git":
            repo, sha = git_build.checkout(
                job, cfg.builds_dir, cfg.data_dir, spec.slug, spec.source.git_url, spec.source.git_branch,
                spec.source.git_token, spec.source.git_ssh_key, spec.source.git_commit,
            )  # fmt: skip
            source = git_build.inside(repo, spec.source.git_static_dir or ".")
            static_sites.publish_dir(cfg.sites_dir, spec.slug, source, strict=bool(spec.network))
            job.log(tr("node.app.site_updated"))
        port = static_sites.apply_site(ctx, spec.slug, spec.domains, job)
        job.log(tr("node.app.static_ready", port=port))
        return _record(ctx, spec.slug, **base, host_port=port, sha=sha, domains=spec.domains)

    if kind == "compose":
        check_stack_free(ctx, client, spec)
    if kind == "image" and spec.background:
        ports.release(ctx.state, spec.slug)
        image = _image(client, job, spec)
        cid = replace_container(ctx, job, spec, image, None)
        return _record(ctx, spec.slug, **base, host_port=None, image=image, previous_image=previous.get("image"), container=cid)

    if kind == "runtime" and not spec.container_port:  # proces w tle (bot, skrypt) — bez portu i domeny
        ports.release(ctx.state, spec.slug)
        image, sha = _prepare_runtime(ctx, job, spec, client)
        cid = replace_container(ctx, job, spec, image, None)
        return _record(ctx, spec.slug, **base, host_port=None, image=image, runtime=spec.source.runtime, sha=sha, container=cid)

    internal = spec.internal  # bez portu hosta dosięgną jej tylko aplikacje z tej samej sieci (konta albo wspólnej)
    if internal:
        spec = spec.model_copy(update={"zero_downtime": False, "host_port": None})
        ports.release(ctx.state, spec.slug)
    if spec.zero_downtime and (spec.vpn or previous.get("vpn")):  # dwa tunele z tym samym kluczem przerywałyby sobie połączenie
        job.log(tr("node.vpn.no_handover"))
        spec = spec.model_copy(update={"zero_downtime": False})
    if spec.zero_downtime and kind in ("image", "git", "runtime"):  # z portem (bez portu — wyżej)
        return _handover_deploy(ctx, job, spec, base, previous)

    service, host_network = None, False
    if kind == "compose":
        services = compose.parse_compose(spec.source.compose, spec.source.expose_service)["services"]
        service = spec.source.expose_service or next(iter(services))
        host_network = (services[service] or {}).get("network_mode") == "host"
    if spec.background or host_network:  # w sieci hosta usługa sama zajmuje swój port, nie ma czego przydzielać
        ports.release(ctx.state, spec.slug)
        internal = True
    wanted = None if internal else spec.host_port or previous.get("host_port")
    host_port = None if internal else ports.allocate(ctx.state, client, spec.slug, cfg.port_pool, wanted, check_host=endpoint.kind == "host",
                                                     fallback=not spec.host_port)  # fmt: skip
    if wanted and host_port and host_port != wanted:  # zapamiętany port ktoś zajął — aplikacja dostaje inny, panel przepnie bramkę
        job.log(tr("node.port_moved", old=wanted, port=host_port))

    report: dict = {}
    if kind == "runtime":
        image, sha = _prepare_runtime(ctx, job, spec, client)
        cid = replace_container(ctx, job, spec, image, host_port, report)
        return {**_record(ctx, spec.slug, **base, host_port=host_port, image=image, runtime=spec.source.runtime, sha=sha, container=cid),
                **report}

    if kind == "image":
        image = _image(client, job, spec)
        spec = real_port(client, job, spec, host_port)
        cid = replace_container(ctx, job, spec, image, host_port, report)
        return {**_record(ctx, spec.slug, **base, host_port=host_port, image=image, previous_image=previous.get("image"), container=cid),
                "container_port": report.get("container_port", spec.container_port)}

    if kind == "compose":
        override = compose.expose_override(service, host_port, spec.container_port, spec.slug)
        root = compose.stacks_root(cfg.stacks_dir, spec.endpoint)
        compose.write_stack(root, spec.slug, spec.source.compose, spec.runtime_env(), override)
        compose.up(job, root, spec.slug, pull=not spec.takeover, env=docker_env, client=client)
        if spec.network:
            _join_network(client, spec, service)
        return _record(ctx, spec.slug, **base, host_port=spec.container_port if host_network else host_port, service=service)

    if kind == "git":
        tag, sha = git_image(ctx, job, spec)
        cid = replace_container(ctx, job, spec, tag, host_port, report)
        prune_builds(client, spec.slug, keep={tag, previous.get("image")}, job=job)
        return {**_record(
            ctx, spec.slug, **base, host_port=host_port, image=tag, previous_image=previous.get("image"), sha=sha, container=cid
        ), **report}

    raise JobFailed(tr("node.app.unknown_kind", kind=kind))


def _image(client: Any, job: Job, spec: AppSpec) -> str:
    """Obraz aplikacji. Przy zamianie działającego kontenera zostaje ten, na którym działał: nowszy mógłby nie otworzyć starych danych."""
    if spec.takeover:
        try:
            client.api.inspect_image(spec.source.image)
            job.log(tr("node.app.image_kept", image=spec.source.image))
            return spec.source.image or ""
        except Exception:  # noqa: BLE001 — nie ma go lokalnie, więc pobieramy
            pass
    return docker_svc.pull_image(client, job, spec.source.image)


def check_stack_free(ctx: Any, client: Any, spec: AppSpec) -> None:
    """Aplikacja compose dzieli nazwę z projektem, więc nie może po cichu nadpisać zwykłego stacka, który już tak się nazywa."""
    slug = spec.slug
    if spec.takeover or slug in ctx.state.get("apps", {}):
        return
    folder = compose.stacks_root(ctx.config.stacks_dir, spec.endpoint) / slug
    running = [c.get("Labels") or {} for c in client.api.containers(all=True, filters={"label": f"{stackify.PROJECT}={slug}"})]
    running = [labels for labels in running if labels.get(stackify.PROJECT) == slug]
    if any(labels.get(docker_svc.APP_LABEL) == slug for labels in running) or (folder / compose.OVERRIDE_FILE).exists():
        return  # nasza aplikacja: przeniesiona z innego węzła albo po utracie danych węzła
    if running or (folder / compose.COMPOSE_FILE).exists():
        raise JobFailed(tr("node.compose.taken", name=slug))


def _join_network(client: Any, spec: AppSpec, service: str) -> None:
    """Stack konta z przydziałem ma własną sieć; jego główny kontener dołącza też do sieci konta jako `app-<slug>`,
    więc inne aplikacje tego samego konta (i tylko jego) widzą np. bazę."""
    docker_svc.ensure_network(client, spec.network or "")
    labels = [f"com.docker.compose.project={spec.slug}", f"com.docker.compose.service={service}"]
    for c in client.api.containers(all=True, filters={"label": labels}):
        if spec.network not in ((c.get("NetworkSettings") or {}).get("Networks") or {}):
            client.api.connect_container_to_network(c["Id"], spec.network, aliases=[container_name(spec.slug)])


def prune_builds(client: Any, slug: str, keep: set, job: Job) -> None:
    images = [i for i in client.api.images(name=f"deployra/{slug}") if i.get("RepoTags")]
    images.sort(key=lambda i: i.get("Created", 0), reverse=True)
    for img in images[KEEP_BUILDS:]:
        if not keep.intersection(img["RepoTags"]):
            try:
                client.api.remove_image(img["Id"], force=False)
                job.log(tr("node.app.old_build_removed", tags=", ".join(img["RepoTags"])))
            except Exception:  # noqa: BLE001 — obraz w użyciu, zostawiamy
                pass


def rollback(ctx: Any, job: Job, slug: str, spec: AppSpec) -> dict:
    info = ctx.state.get("apps", {}).get(slug) or {}
    previous = info.get("previous_image")
    if info.get("kind") not in ("image", "git") or not previous:
        raise JobFailed(tr("node.app.no_previous"))
    cid = replace_container(ctx, job, spec, previous, info["host_port"])
    return _record(ctx, slug, image=previous, previous_image=info.get("image"), container=cid, vpn=vpn.record(spec.vpn))


def remove(ctx: Any, job: Job, slug: str, delete_data: bool) -> None:
    cfg = ctx.config
    info = ctx.state.get("apps", {}).get(slug) or {}
    endpoint = info.get("endpoint", "local")
    kind = info.get("kind")
    try:
        client = ctx.docker_for(endpoint)
        docker_env = ctx.endpoints.docker_host_env(endpoint)
    except LookupError:
        job.log(tr("node.app.endpoint_down", endpoint=endpoint))
        client, docker_env = None, {}
    root = compose.stacks_root(cfg.stacks_dir, endpoint)
    if client and (kind == "compose" or (root / slug / compose.COMPOSE_FILE).exists()):
        compose.remove(job, root, slug, volumes=delete_data, env=docker_env)
        if delete_data:  # w pliku odtworzonym z kontenerów wolumeny są zewnętrzne, więc `down -v` ich nie rusza
            compose.remove_volumes(client, job, slug)
    existing = docker_svc.find_container(client, container_name(slug)) if client else None
    if existing:
        client.api.remove_container(existing["Id"], force=True, v=delete_data)
        job.log(tr("node.app.container_removed", name=container_name(slug)))
    for name in (next_name(slug), failed_name(slug)) if client else ():  # wdrożenie bez przestojów w toku i takie, które nie wstało
        leftover = docker_svc.find_container(client, name)
        if leftover:
            client.api.remove_container(leftover["Id"], force=True, v=delete_data)
            job.log(tr("node.app.container_removed", name=name))
    if client and vpn.remove(client, slug):
        job.log(tr("node.app.container_removed", name=vpn.container_name(slug)))
    ports.release_spare(ctx.state, slug)
    if kind == "static" or (kind == "git" and info.get("host_port") == ctx.state.get("static_port")):
        static_sites.remove_site(ctx, slug, delete_files=delete_data)
        job.log(tr("node.app.site_conf_removed"))
    if kind == "runtime" and delete_data:
        shutil.rmtree(static_sites.site_dir(cfg.sites_dir, slug), ignore_errors=True)
    if delete_data:
        shutil.rmtree(cfg.builds_dir / slug, ignore_errors=True)
        for volume in info.get("own_volumes") or [] if client else []:
            try:
                client.api.remove_volume(volume)
            except Exception as exc:  # noqa: BLE001 — już go nie ma albo ktoś go jeszcze używa
                job.log(f"  {volume}: {exc}")
    ports.release(ctx.state, slug)
    ctx.state.mutate("apps", lambda apps: {k: v for k, v in apps.items() if k != slug})
    job.log(tr("node.app.removed", slug=slug))
