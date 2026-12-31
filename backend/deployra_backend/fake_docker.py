"""Atrapa Dockera do testów i trybu deweloperskiego (`DEPLOYRA_FAKE_DOCKER=1`).

Udaje niskopoziomowe API docker-py w zakresie, którego używa backend: listy,
inspect, tworzenie/start/usuwanie kontenerów, logi (także strumień), statystyki.
Nie wykonuje niczego naprawdę — pozwala obejrzeć panel bez Dockera (np. na Windowsie).
"""

from __future__ import annotations

import hashlib
import io
import itertools
import json
import os
import random
import tarfile
import threading
import time
from typing import Any


class NotFound(Exception):
    explanation = "nie znaleziono"


try:  # w obrazie jest prawdziwe docker-py — używamy jego wyjątków, żeby działały handlery API
    import docker.errors

    NotFound = docker.errors.NotFound  # type: ignore[misc]
except ImportError:  # pragma: no cover
    pass


def _conflict(message: str) -> Exception:
    """Konflikt nazwy kontenera (409), jak w docker-py."""
    try:
        import docker.errors

        return docker.errors.APIError(message)
    except ImportError:  # pragma: no cover
        return RuntimeError(message)


class _LogStream:
    def __init__(self, name: str, tail: int, follow: bool, timestamps: bool = False, lines: list[str] | None = None) -> None:
        self.name, self.tail, self.follow, self.timestamps, self.lines = name, tail, follow, timestamps, lines
        self._closed = threading.Event()

    def _stamp(self, line: str, ago: float = 0) -> str:
        if not self.timestamps:
            return line
        return time.strftime("%Y-%m-%dT%H:%M:%S.000000000Z ", time.gmtime(time.time() - ago)) + line

    def __iter__(self):
        lines = self.lines or [f"[{self.name}] start serwera…", f"[{self.name}] nasłuchuję na :80", f"[{self.name}] GET / 200 1.2ms",
                               f"[{self.name}] ERROR połączenie z bazą odrzucone"]  # fmt: skip
        lines = lines[-self.tail :] if self.tail else lines
        for index, line in enumerate(lines):
            yield (self._stamp(line, (len(lines) - index) * 60) + "\n").encode()
        while self.follow and not self._closed.wait(1.5):
            path = random.choice(["/", "/api/status", "/favicon.ico", "/login", "/assets/app.js"])
            code = random.choice([200, 200, 200, 304, 404])
            yield (self._stamp(f"[{self.name}] GET {path} {code} {random.uniform(0.3, 40):.1f}ms") + "\n").encode()

    def close(self) -> None:
        self._closed.set()


def _fake_tar(container: dict) -> None:
    """`tar czf /out/x.tar.gz …` w kontenerze pomocniczym → mały, poprawny plik w katalogu hosta zamontowanym jako /out."""
    import re

    command = re.search(r"tar czf (/\S+)", " ".join(container.get("command") or []))
    if not command:
        return
    import io
    import tarfile
    from pathlib import Path

    for source, bind in (container["host_config"].get("binds") or {}).items():
        prefix = bind["bind"].rstrip("/") + "/"
        if command[1].startswith(prefix):
            with tarfile.open(Path(source) / command[1][len(prefix) :], "w:gz") as tar:
                data = f"atrapa wolumenu {list(container['host_config']['binds'])[0]}\n".encode()
                info = tarfile.TarInfo("README.txt")
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))


# metadane obrazów jak w oficjalnych obrazach (spis oprogramowania do skanowania podatności); klucz — repozytorium bez tagu
IMAGE_ENV = {
    "ghost": ["NODE_VERSION=18.20.4", "GHOST_VERSION=5.96.0"],
    "nextcloud": ["PHP_VERSION=8.2.23", "NEXTCLOUD_VERSION=29.0.7"],
    "mariadb": ["MARIADB_VERSION=1:11.4.3+maria~ubu2404"],
    "nginx": ["NGINX_VERSION=1.26.2"],
    "redis": ["REDIS_VERSION=7.2.5"],
    "php": ["PHP_VERSION=8.3.12"],
    "deployra/rt-php": ["PHP_VERSION=8.3.12"],
    "python": ["PYTHON_VERSION=3.13.0"],
    "node": ["NODE_VERSION=22.9.0"],
}
REGISTRY_ENV = {"php": ["PHP_VERSION=8.3.36"]}  # co jest teraz w rejestrze — `pull` podmienia lokalną kopię


def _repo(ref: str) -> str:
    return ref.rsplit(":", 1)[0] if ":" in ref.rsplit("/", 1)[-1] else ref


def _bytes(limit: Any) -> int:
    """"256m" → bajty (jak HostConfig.Memory w Dockerze; 0 = bez limitu)."""
    if not limit:
        return 0
    text = str(limit).lower()
    units = {"k": 1024, "m": 1024**2, "g": 1024**3}
    return int(float(text[:-1]) * units[text[-1]]) if text[-1] in units else int(text)


IMAGE_LISTING = b"dir\t0\tvar\ndir\t0\tetc\nfile\t120\tindex.html\nfile\t45\tconfig.json\n"


class FakeAPI:
    def __init__(self, demo: bool = False) -> None:
        self._ids = itertools.count(1)
        self.containers_: dict[str, dict] = {}
        self.images_ = [
            {"Id": "sha256:" + "a" * 64, "RepoTags": ["nginx:latest"], "Size": 192_000_000, "Created": 1_750_000_000},
            {"Id": "sha256:" + "b" * 64, "RepoTags": None, "Size": 10_000_000, "Created": 1_740_000_000},
        ]
        self.volumes_ = [{"Name": "dane", "Driver": "local", "Mountpoint": "/var/lib/docker/volumes/dane/_data", "CreatedAt": "2026-09-01T10:00:00Z"}]
        self.pulled: list[str] = []
        self.built: list[str] = []
        self.tagged: list[tuple[str, str]] = []
        self.log_lines: dict[str, list[str]] = {}  # testy: własne linie logów kontenera
        self.oneoff_runs: list[dict] = []
        self.on_oneoff: Any = None  # testy: podgląd/emulacja jednorazowych kontenerów (instalacja, tar wolumenów)
        self.crash_images: set[str] = set()
        self._exec_tty: dict[str, dict] = {}
        self._cpu = 0
        self.image_env = {repo: list(env) for repo, env in IMAGE_ENV.items()}
        self._image_gen: dict[str, int] = {}  # przebudowany obraz dostaje nowe ID, jak w Dockerze
        self.registry_env = {repo: list(env) for repo, env in REGISTRY_ENV.items()}
        self.image_labels: dict[str, dict] = {}
        self._files: dict[str, bytes] = {}
        self._exec_commands: dict[str, Any] = {}
        # testy i podgląd: limity, na których start pada jak u dostawcy bez cgroup („memory”, „cpu”, „pids”)
        self.refused = set(filter(None, os.environ.get("DEPLOYRA_FAKE_NO_LIMITS", "").split(",")))
        self.wg_connected, self.vpn_ip = True, "203.0.113.50"  # tunel aplikacji: handshake i adres widoczny w internecie
        if demo:
            vpn = self.create_container("qmcgaw/gluetun:v3", name="vpn", host_config={})["Id"]
            self.start(vpn)
            torrent = self.create_container("linuxserver/qbittorrent:latest", name="torrent", host_config={"network_mode": f"container:{vpn}"})["Id"]
            self.start(torrent)
            self.containers_[vpn]["started_at"] = "2026-10-11T08:00:00Z"  # właściciel sieci zrestartowany później — torrent jest odcięty
            for name, image, ports, labels in (
                ("app-blog", "ghost:5-alpine", {"2368/tcp": 20001}, {"deployra.app": "blog"}),
                ("nextcloud-app-1", "nextcloud:29-apache", {"80/tcp": 20002}, {"com.docker.compose.project": "nextcloud", "com.docker.compose.service": "app"}),
                ("nextcloud-db-1", "mariadb:11", {}, {"com.docker.compose.project": "nextcloud", "com.docker.compose.service": "db"}),
                ("grafana", "grafana/grafana:11.2.0", {"3000/tcp": 20003}, {}),
                ("deployra-static", "nginx:stable-alpine", {"80/tcp": 20080}, {"deployra.system": "static"}),
            ):  # fmt: skip
                cid = self.create_container(image, name=name, labels=labels, host_config={"port_bindings": ports})["Id"]
                self.start(cid)
            self.containers_[cid]["state"] = "running"
            old = self.create_container("redis:7-alpine", name="stary-redis", host_config={})["Id"]
            self.containers_[old]["state"] = "exited"

    # --- kontenery ---------------------------------------------------------------------

    def _find(self, cid: str) -> dict:
        for c in self.containers_.values():
            if c["id"] == cid or c["id"].startswith(cid) or c["name"] == cid:
                return c
        raise NotFound(f"brak kontenera {cid}")

    def containers(self, all: bool = False, filters: dict | None = None) -> list[dict]:
        out = []
        for c in self.containers_.values():
            if filters and "name" in filters and filters["name"] != f"^/{c['name']}$":
                continue
            wanted = (filters or {}).get("label") or []
            labels = {f"{k}={v}" for k, v in (c["labels"] or {}).items()} | set(c["labels"] or {})
            if not set([wanted] if isinstance(wanted, str) else wanted) <= labels:
                continue
            out.append(
                {
                    "Id": c["id"], "Names": ["/" + c["name"]], "Image": c["image"], "ImageID": self._image_id(c["image"]),
                    "State": c["state"], "Status": "Up 3 hours" if c["state"] == "running" else "Exited (1) 2 days ago",
                    "Created": c["created"],
                    # jak w Dockerze: zatrzymany kontener nie trzyma portu hosta
                    "Ports": [{"IP": "0.0.0.0", "PrivatePort": int(k.split("/")[0]), "PublicPort": v, "Type": "tcp"}
                              for k, v in c["ports"].items()] if c["state"] == "running" else [],
                    "Labels": c["labels"], "Mounts": [],
                    "NetworkSettings": {"Networks": {"deployra": {"NetworkID": "net1"}}},
                    "HostConfig": {"NetworkMode": c["host_config"].get("network_mode") or "default"},
                }
            )  # fmt: skip
        return out

    def create_host_config(self, **kwargs: Any) -> dict:
        return kwargs

    def create_endpoint_config(self, **kwargs: Any) -> dict:
        return kwargs

    def create_networking_config(self, endpoints: dict) -> dict:
        return endpoints

    def create_container(self, image: str, command: Any = None, name: str | None = None, environment: Any = None,
                         labels: Any = None, ports: Any = None, host_config: Any = None, working_dir: str | None = None,
                         networking_config: Any = None, entrypoint: Any = None, user: str | None = None) -> dict:  # fmt: skip
        if name and any(c["name"] == name for c in self.containers_.values()):  # jak w Dockerze: nazwy są unikalne
            raise _conflict(f'Conflict. The container name "/{name}" is already in use')
        cid = hashlib.sha256(f"{next(self._ids)}-{name}-{time.time()}".encode()).hexdigest()  # losowe jak w Dockerze
        host_config = host_config or {}
        bindings = {k: (v[1] if isinstance(v, tuple) else v) for k, v in (host_config.get("port_bindings") or {}).items()}
        self.containers_[cid] = {
            "id": cid, "name": name or cid[:12], "image": image, "state": "created", "ports": bindings, "labels": labels or {},
            "env": environment, "host_config": host_config, "created": int(time.time()), "command": command, "working_dir": working_dir,
            "oom": False, "restarts": 0, "networking": networking_config,
        }  # fmt: skip
        return {"Id": cid}

    def create_container_from_config(self, config: dict, name: str | None = None) -> dict:
        """Jak `POST /containers/create` z surową konfiguracją (aktualizacja w miejscu); całość zostaje w `raw`."""
        host = config.get("HostConfig") or {}
        env = dict(item.split("=", 1) for item in config.get("Env") or [] if "=" in item)
        bindings = {k: int(v[0]["HostPort"]) for k, v in (host.get("PortBindings") or {}).items() if v and v[0].get("HostPort")}
        cid = self.create_container(config["Image"], command=config.get("Cmd"), name=name, environment=env, labels=config.get("Labels"),
                                    host_config={"restart_policy": host.get("RestartPolicy"), "network_mode": host.get("NetworkMode")})["Id"]  # fmt: skip
        self.containers_[cid].update(ports=bindings, raw=config, networks=list(((config.get("NetworkingConfig") or {}).get("EndpointsConfig") or {})))
        return {"Id": cid}

    def connect_container_to_network(self, cid: str, network: str, aliases: Any = None, **_: Any) -> None:
        self._find(cid).setdefault("networks", []).append(network)

    def start(self, cid: str) -> None:
        c = self._find(cid)
        for key, option, file in (("memory", "mem_limit", "memory.max"), ("cpu", "nano_cpus", "cpu.max"), ("pids", "pids_limit", "pids.max")):
            if key in self.refused and c["host_config"].get(option):
                raise _conflict("OCI runtime create failed: runc create failed: unable to start container process: error during container init: "
                                f"openat2 /sys/fs/cgroup/docker/{c['id']}/{file}: no such file or directory: unknown")  # fmt: skip
        if c["labels"].get("deployra.system") == "files":  # pomocnik menedżera plików: listing podpiętego folderu
            c["state"] = "exited"
            self.oneoff_runs.append({"image": c["image"], "command": c["command"], "volumes_from": c["host_config"].get("volumes_from")})
            script = " ".join(c["command"] or [])
            c["output"] = b"" if "TARGET" not in script else (
                b"dir\t0\tworld\nfile\t12\tserver.properties\n" if c["image"].startswith("alpine:") else IMAGE_LISTING)
            return
        if c["labels"].get("deployra.system") in ("install", "transfer"):  # jednorazowe kontenery kończą się od razu
            c["state"] = "exited"
            self.oneoff_runs.append({"image": c["image"], "command": c["command"], "binds": (c["host_config"].get("binds") or {}), "env": c["env"]})
            if self.on_oneoff:
                self.on_oneoff(c)
            elif c["labels"].get("deployra.system") == "transfer":
                _fake_tar(c)
            return
        c["state"] = "exited" if c["image"] in self.crash_images else "running"

    def wait(self, cid: str, timeout: Any = None) -> dict:
        c = self._find(cid)
        crashed = c["image"] in self.crash_images and c["labels"].get("deployra.system") != "files"
        return {"StatusCode": 1 if crashed else 0}

    def diff(self, cid: str) -> list[dict]:
        self._find(cid)
        return [{"Path": path, "Kind": 1} for path in self._files]

    def build(self, fileobj: Any = None, tag: str | None = None, pull: bool = False, labels: dict | None = None, **_: Any):
        self.built.append(tag or "")
        repo = _repo(tag or "")
        if repo.startswith("deployra/rt-"):  # obraz bazowy dziedziczy zmienne obrazu języka (FROM php:8.3-apache)
            base = repo.removeprefix("deployra/rt-")
            self.image_env[repo] = list(self.image_env.get(base, []))
            self._image_gen[repo] = self._image_gen.get(repo, 0) + 1
        self.image_labels[repo] = dict(labels or {})
        return iter([{"stream": "Step 1/2 : FROM base\n"}, {"stream": f"Successfully tagged {tag}\n"}])

    def stop(self, cid: str) -> None:
        self._find(cid)["state"] = "exited"

    def restart(self, cid: str) -> None:
        self.start(cid)
        self._find(cid)["started_at"] = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + f".{time.time_ns() % 10**9:09d}Z"

    kill = stop

    def pause(self, cid: str) -> None:
        self._find(cid)["state"] = "paused"

    def unpause(self, cid: str) -> None:
        self._find(cid)["state"] = "running"

    def inspect_container(self, cid: str) -> dict:
        c = self._find(cid)
        running = c["state"] == "running"
        return {
            "Id": c["id"], "Name": "/" + c["name"], "Created": "2026-10-10T08:00:00Z", "Image": self._image_id(c["image"]),
            "Config": {"Image": c["image"], "Labels": c["labels"], "Env": [f"{k}={v}" for k, v in (c["env"] or {}).items()] or ["PATH=/usr/bin"],
                       "Cmd": c.get("command") or ["nginx", "-g", "daemon off;"], "Entrypoint": None,
                       "ExposedPorts": {k: {} for k in c["ports"]}},
            "RestartCount": c.get("restarts", 0),
            "State": {"Status": c["state"], "Running": running, "Restarting": False, "StartedAt": c.get("started_at") or "2026-10-10T08:00:00Z",
                      "OOMKilled": c.get("oom", False), "FinishedAt": "2026-10-10T09:00:00Z" if c.get("oom") else "0001-01-01T00:00:00Z"},
            "HostConfig": {"NetworkMode": c["host_config"].get("network_mode") or "default",
                           "RestartPolicy": c["host_config"].get("restart_policy") or {"Name": "unless-stopped"},
                           "Memory": _bytes(c["host_config"].get("mem_limit")),
                           "PortBindings": {k: [{"HostIp": "", "HostPort": str(v)}] for k, v in c["ports"].items()}},
            "NetworkSettings": {"Networks": {"deployra": {"IPAddress": "172.30.0.5"}},
                                "Ports": {k: [{"HostIp": "0.0.0.0", "HostPort": str(v)}] for k, v in c["ports"].items()}},
            "Mounts": [{"Type": "volume", "Name": "dane", "Source": "/var/lib/docker/volumes/dane/_data", "Destination": "/data", "RW": True}],
        }  # fmt: skip

    def rename(self, cid: str, name: str) -> None:
        self._find(cid)["name"] = name

    def update_container(self, cid: str, restart_policy: dict | None = None, mem_limit: int | None = None, **_: Any) -> dict:
        container = self._find(cid)
        if mem_limit is not None:
            container["host_config"] = {**container["host_config"], "mem_limit": mem_limit}
        if restart_policy is not None:
            container["host_config"] = {**container["host_config"], "restart_policy": restart_policy}
        return {"Warnings": []}

    def remove_container(self, cid: str, force: bool = False, v: bool = False) -> None:
        self.containers_.pop(self._find(cid)["id"])

    def logs(self, cid: str, tail: Any = None, stream: bool = False, follow: bool = False, timestamps: bool = False, **_: Any):
        c = self._find(cid)
        if c.get("output") is not None:
            return c["output"]
        if stream:
            return _LogStream(c["name"], int(tail or 0), bool(follow) and c["state"] == "running", timestamps, self.log_lines.get(c["name"]))
        if c["image"] in self.crash_images:
            return b"blad: brak konfiguracji\n"
        return b"".join(_LogStream(c["name"], 0, False, True, self.log_lines.get(c["name"]))) if timestamps else f"[{c['name']}] działa\n".encode()

    def stats(self, cid: str, stream: bool = False, one_shot: bool | None = None, decode: Any = None) -> dict:
        self._cpu += random.randint(5_000_000, 60_000_000)
        return {
            "cpu_stats": {"cpu_usage": {"total_usage": self._cpu}, "system_cpu_usage": int(time.time() * 1e9), "online_cpus": 4},
            "precpu_stats": {"cpu_usage": {"total_usage": self._cpu - 20_000_000}, "system_cpu_usage": int(time.time() * 1e9) - 2_000_000_000},
            "memory_stats": {"usage": random.randint(40, 90) * 1024 * 1024, "limit": 1024 * 1024 * 1024, "stats": {"inactive_file": 1024 * 1024}},
            "networks": {"eth0": {"rx_bytes": 12_345_678, "tx_bytes": 2_345_678}},
            "blkio_stats": {"io_service_bytes_recursive": [{"op": "read", "value": 5_000_000}, {"op": "write", "value": 900_000}]},
            "pids_stats": {"current": 7},
        }  # fmt: skip

    def top(self, cid: str) -> dict:
        return {"Titles": ["PID", "CMD"], "Processes": [["1", "nginx: master"]]}

    def exec_create(self, cid: str, cmd: Any, tty: bool = False, **options: Any) -> dict:
        c = self._find(cid)
        if tty and c["state"] != "running":
            raise NotFound(f"container {c['name']} is not running")
        eid = f"exec-{next(self._ids)}"
        self._exec_commands[eid] = cmd
        if tty:
            self._exec_tty[eid] = options
        return {"Id": eid}

    def exec_resize(self, exec_id: str, height: int = 24, width: int = 80) -> None:
        self._exec_tty.setdefault(exec_id, {})["size"] = (width, height)

    def exec_start(self, exec_id: str, socket: bool = False, stream: bool = False, demux: bool = False, **_: Any) -> Any:
        if socket and exec_id in self._exec_tty:  # terminal-atrapa: echo wejścia, „exit” kończy sesję
            import socket as socketlib

            ours, theirs = socketlib.socketpair()

            def shell() -> None:
                theirs.sendall(b"atrapa$ ")
                try:
                    while chunk := theirs.recv(4096):
                        if b"exit" in chunk:
                            break
                        theirs.sendall(chunk.replace(b"\r", b"\r\n") + b"")
                except OSError:
                    pass
                finally:
                    theirs.close()

            threading.Thread(target=shell, daemon=True).start()
            return ours
        output = self._exec_start_plain(exec_id)
        output = (output, None) if demux else output
        return iter([output]) if stream else output

    def _exec_start_plain(self, exec_id: str) -> bytes:
        cmd = self._exec_commands.get(exec_id, [])
        cmd_str = " ".join(cmd) if isinstance(cmd, list) else str(cmd)
        if cmd_str.startswith("wg show"):
            return f"{'A' * 43}=\t{int(time.time()) if self.wg_connected else 0}\n".encode()
        if cmd_str.startswith("wget "):
            return f"{self.vpn_ip}\n".encode()
        if "TARGET" in cmd_str or "printf" in cmd_str:
            return IMAGE_LISTING
        return b"nginx: configuration file /etc/nginx/nginx.conf test is successful\n"

    def exec_inspect(self, exec_id: str) -> dict:
        return {"ExitCode": 0}

    def get_archive(self, cid: str, path: str):
        import io
        import os
        import tarfile

        self._find(cid)
        fn = os.path.basename(path.strip("/")) or "file.txt"
        prefix = path.rstrip("/") + "/"
        inside = {k[len(prefix):]: v for k, v in self._files.items() if k.startswith(prefix)}
        if not inside and path in ("/app", "/etc", "/var"):  # foldery z IMAGE_LISTING da się otworzyć także w zatrzymanym kontenerze
            inside = {"index.html": b"<h1>Deployra</h1>\n", "config.json": b"{}\n"}
        if inside:  # folder: jak Docker — wpis katalogu, potem zawartość pod jego nazwą
            strm = io.BytesIO()
            with tarfile.open(fileobj=strm, mode="w") as tar:
                ti = tarfile.TarInfo(name=fn)
                ti.type = tarfile.DIRTYPE
                tar.addfile(ti)
                for rel, data in sorted(inside.items()):
                    ti = tarfile.TarInfo(name=f"{fn}/{rel}")
                    ti.size = len(data)
                    tar.addfile(ti, io.BytesIO(data))
            return [strm.getvalue()], {"name": fn, "size": 0, "mode": 0o755 | 0x80000000}
        data = self._files.get(path, b"Sample file content for " + fn.encode())
        strm = io.BytesIO()
        with tarfile.open(fileobj=strm, mode="w") as tar:
            ti = tarfile.TarInfo(name=fn)
            ti.size = len(data)
            ti.mode = 0o644
            tar.addfile(ti, io.BytesIO(data))
        strm.seek(0)
        return [strm.getvalue()], {"name": fn, "size": len(data), "mode": 0o644}

    def put_archive(self, cid: str, path: str, data: bytes):
        import io
        import tarfile

        self._find(cid)
        if hasattr(data, "read"):  # jak docker-py: archiwum także jako plik (strumień)
            data = data.read()
        with tarfile.open(fileobj=io.BytesIO(data), mode="r") as tar:
            for member in tar:
                f = tar.extractfile(member)
                if f:
                    self._files[f"{path.rstrip('/')}/{member.name}"] = f.read()
        return True

    # --- obrazy, sieci, wolumeny ----------------------------------------------------------

    def images(self, name: str | None = None) -> list[dict]:
        return list(self.images_)

    def _image_id(self, ref: str) -> str:
        repo = _repo(ref)
        return "sha256:" + hashlib.sha256(f"{repo}#{self._image_gen.get(repo, 0)}".encode()).hexdigest()

    def inspect_image(self, image: str) -> dict:
        ref = next((c["image"] for c in self.containers_.values() if self._image_id(c["image"]) == image), image)
        repo = _repo(ref).removeprefix("library/")
        env = self.image_env.get(repo, [])
        # obraz z rejestru ma digest manifestu; zbudowany lokalnie (deployra/…) — nie
        digests = [] if repo.startswith("deployra/") else [f"{repo}@{self.image_digest(ref)}"]
        return {"Id": self._image_id(ref), "RepoTags": [ref], "RepoDigests": digests,
                "Config": {"Env": ["PATH=/usr/bin", *env], "Labels": dict(self.image_labels.get(repo, {}))}}  # fmt: skip

    def image_digest(self, ref: str) -> str:
        """Digest manifestu lokalnej kopii obrazu (zmienia się po pobraniu nowszej wersji)."""
        return "sha256:" + hashlib.sha256(f"manifest:{_repo(ref)}#{self._image_gen.get(_repo(ref), 0)}".encode()).hexdigest()

    def pull(self, repo: str, tag: str | None = None, stream: bool = False, decode: bool = False, **_: Any):
        self.pulled.append(f"{repo}:{tag}")
        name = repo.removeprefix("library/")
        if name in self.registry_env and self.image_env.get(name) != self.registry_env[name]:
            self.image_env[name] = list(self.registry_env[name])
            self._image_gen[name] = self._image_gen.get(name, 0) + 1
        events = [{"status": f"Pulling from {repo}"}, {"status": "Pull complete", "id": "4f4fb700ef54"}, {"status": f"Downloaded newer image for {repo}:{tag}"}]
        return iter(events) if stream else events

    def tag(self, image: str, repository: str, tag: str | None = None, force: bool = False) -> bool:
        self.tagged.append((image, f"{repository}:{tag or 'latest'}"))
        return True

    def get_image(self, image: str, chunk_size: int = 0):
        """Jak `docker save`: archiwum z manifestem, w kawałkach."""
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as tar:
            body = json.dumps([{"RepoTags": [image]}]).encode()
            info = tarfile.TarInfo("manifest.json")
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
        data = buffer.getvalue()
        return (data[i:i + 4096] for i in range(0, len(data), 4096))

    def load_image(self, data: Any, quiet: Any = None):
        """Jak `docker load`: przyjmuje też archiwum spakowane gzipem."""
        with tarfile.open(fileobj=data, mode="r:*") as tar:
            tags = [tag for entry in json.loads(tar.extractfile("manifest.json").read()) for tag in entry["RepoTags"]]
        for tag in tags:
            self.images_.insert(0, {"Id": f"sha256:{hashlib.sha256(tag.encode()).hexdigest()}", "RepoTags": [tag], "Created": int(time.time()), "Size": 50_000_000})
            yield {"stream": f"Loaded image: {tag}\n"}

    def remove_image(self, image: str, force: bool = False) -> None:
        self.images_ = [i for i in self.images_ if i["Id"] != image]

    def prune_images(self, filters: Any = None) -> dict:
        return {"SpaceReclaimed": 10_000_000}

    def prune_builds(self, filters: Any = None, keep_storage: Any = None, all: Any = None) -> dict:
        return {"SpaceReclaimed": 5_000_000}

    def df(self) -> dict:
        boxes = [{**c, "SizeRw": 1000} for c in self.containers(all=True)]
        return {"Containers": boxes, "Volumes": [{**v, "UsageData": {"Size": 50_000, "RefCount": 1}} for v in self.volumes_], "Images": [], "BuildCache": []}

    def networks(self, names: Any = None) -> list[dict]:
        nets = [
            {"Id": "net0", "Name": "bridge", "Driver": "bridge", "Scope": "local", "IPAM": {"Config": [{"Subnet": "172.17.0.0/16"}]}},
            {"Id": "net1", "Name": "deployra", "Driver": "bridge", "Scope": "local", "IPAM": {"Config": [{"Subnet": "172.30.0.0/16"}]}},
        ]
        return [n for n in nets if not names or n["Name"] in names]

    def inspect_network(self, network_id: str) -> dict:
        return next(n for n in self.networks() if network_id in (n["Id"], n["Name"]))

    def create_network(self, *a: Any, **kw: Any) -> dict:
        return {"Id": "net2"}

    def remove_network(self, network_id: str) -> None:
        return None

    def prune_networks(self) -> dict:
        return {"NetworksDeleted": []}

    def volumes(self, filters: dict | None = None) -> dict:
        wanted = (filters or {}).get("label")
        if wanted:
            key, _, value = wanted.partition("=")
            return {"Volumes": [v for v in self.volumes_ if (v.get("Labels") or {}).get(key) == value]}
        return {"Volumes": list(self.volumes_)}

    def create_volume(self, name: str, labels: dict | None = None, **_: Any) -> dict:
        self.volumes_.append({"Name": name, "Driver": "local", "Mountpoint": f"/var/lib/docker/volumes/{name}/_data", "Labels": labels or {}})
        return {"Name": name}

    def inspect_volume(self, name: str) -> dict:
        for volume in self.volumes_:
            if volume["Name"] == name:
                return volume
        raise NotFound(f"brak wolumenu {name}")

    def remove_volume(self, name: str, force: bool = False) -> None:
        self.volumes_ = [v for v in self.volumes_ if v["Name"] != name]

    def prune_volumes(self) -> dict:
        return {"SpaceReclaimed": 0}

    def version(self) -> dict:
        return {"Version": "28.0.0 (atrapa)", "ApiVersion": "1.48", "Os": "linux", "Arch": "amd64", "KernelVersion": "6.8"}


class FakeDocker:
    def __init__(self, demo: bool = False) -> None:
        self.api = FakeAPI(demo)
        self.details: dict[str, Any] = {}  # testy: pola `docker info` do nadpisania

    def info(self) -> dict[str, Any]:
        return {"ID": f"atrapa-{id(self)}", "NCPU": 8, "Architecture": "x86_64", "Driver": "overlay2", "CgroupDriver": "systemd", "CgroupVersion": "2",
                "KernelVersion": "6.8", "MemoryLimit": True, "SwapLimit": True, "CpuCfsQuota": True, "CpuCfsPeriod": True, "PidsLimit": True,
                "CPUSet": True, "SecurityOptions": ["name=seccomp,profile=builtin", "name=cgroupns"], **self.details}  # fmt: skip
