"""Wejście HTTP węzła: jeden nginx na jednym porcie rozdziela ruch po domenie do kontenerów aplikacji.

Dla węzłów z jednym przekierowanym portem (NAT, mikr.us, LXC, domowy internet): bramka kieruje wszystkie domeny
aplikacji tego węzła na `węzeł:port`, a ten nginx — po nagłówku Host — do `app-<slug>:<port w kontenerze>` w sieci
Dockera. Aplikacje nie potrzebują wtedy własnych przekierowanych portów. Bramka dokleja tajny nagłówek; ruch bez
niego (ktoś wchodzi na port bezpośrednio) dostaje 403.
"""

from __future__ import annotations

import io
import re
import tarfile
import time
from typing import Any

from deployra_common.schemas import ContainerSpec, PortMap, check_domain

from .docker_svc import SYSTEM_LABEL, find_container, run_container

NAME = "deployra-ingress"
IMAGE = "nginx:alpine"
HEADER = "X-Deployra-Ingress"
CONF = "/etc/nginx/conf.d"
_UPSTREAM = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,127}:\d{1,5}$")
_ACCOUNT_NETWORK = re.compile(r"^deployra-u\d+$")
_SECRET = re.compile(r"^[A-Za-z0-9_-]{16,128}$")


def check_route(domains: list[str], upstream: str) -> tuple[list[str], str]:
    upstream = upstream.strip().lower()
    if not _UPSTREAM.match(upstream) or not 0 < int(upstream.rsplit(":", 1)[1]) < 65536:
        raise ValueError(f"bad ingress upstream {upstream!r}")
    clean = [check_domain(d) for d in domains]
    if not clean:
        raise ValueError("ingress route without domains")
    return clean, upstream


def render(routes: list[dict[str, Any]], secret: str) -> str:
    """Konfiguracja nginx: domyślny serwer 404, po jednym serwerze na aplikację (rozwiązywanie nazw przy każdym
    żądaniu — brakujący kontener daje 502 tylko tej aplikacji, a nie blokuje startu nginx)."""
    if not _SECRET.match(secret):
        raise ValueError("bad ingress secret")
    header = "$http_" + HEADER.lower().replace("-", "_")
    out = [
        "# Deployra — wejście węzła (generowane, nie edytuj)",
        "resolver 127.0.0.11 valid=10s ipv6=off;",
        "map $http_upgrade $deployra_connection { default upgrade; \"\" \"\"; }",
        "server {",
        "    listen 80 default_server;",
        "    server_name _;",
        "    location = /.deployra-ingress { return 200 \"ok\\n\"; }",
        "    location / { return 404; }",
        "}",
    ]
    for route in routes:
        domains, upstream = check_route(route.get("domains") or [], str(route.get("upstream") or ""))
        out += [
            "server {",
            "    listen 80;",
            f"    server_name {' '.join(domains)};",
            "    client_max_body_size 0;",
            f'    if ({header} != "{secret}") {{ return 403; }}',
            "    location / {",
            f'        set $deployra_upstream "{upstream}";',
            "        proxy_pass http://$deployra_upstream;",
            "        proxy_http_version 1.1;",
            "        proxy_set_header Host $host;",
            "        proxy_set_header X-Real-IP $http_x_real_ip;",
            "        proxy_set_header X-Forwarded-For $http_x_forwarded_for;",
            "        proxy_set_header X-Forwarded-Proto $http_x_forwarded_proto;",
            "        proxy_set_header X-Forwarded-Host $http_x_forwarded_host;",
            f'        proxy_set_header {HEADER} "";',
            "        proxy_set_header Upgrade $http_upgrade;",
            "        proxy_set_header Connection $deployra_connection;",
            "        proxy_connect_timeout 15s;",
            "        proxy_send_timeout 300s;",
            "        proxy_read_timeout 300s;",
            "    }",
            "}",
        ]
    return "\n".join(out) + "\n"


def _exec(client: Any, cid: str, cmd: list[str]) -> tuple[int, str]:
    eid = client.api.exec_create(cid, cmd)["Id"]
    output = client.api.exec_start(eid)
    code = (client.api.exec_inspect(eid) or {}).get("ExitCode", 0) or 0
    return code, (output.decode(errors="replace") if isinstance(output, bytes) else str(output or ""))


def _published_port(client: Any, cid: str) -> int | None:
    bindings = ((client.api.inspect_container(cid).get("HostConfig") or {}).get("PortBindings") or {}).get("80/tcp") or []
    try:
        return int(bindings[0]["HostPort"]) if bindings else None
    except (KeyError, ValueError, TypeError):
        return None


def _ensure_image(client: Any) -> None:
    try:
        client.api.inspect_image(IMAGE)
    except Exception:  # noqa: BLE001 — obrazu nie ma lokalnie
        repo, tag = IMAGE.split(":", 1)
        client.api.pull(repo, tag=tag)


def _join_account_networks(client: Any, cid: str) -> None:
    """Aplikacje kont na węzeł siedzą w osobnych sieciach `deployra-u<id>`; wejście musi dosięgnąć każdej z nich."""
    joined = ((client.api.inspect_container(cid).get("NetworkSettings") or {}).get("Networks")) or {}
    for network in client.api.networks():
        if _ACCOUNT_NETWORK.match(network["Name"]) and network["Name"] not in joined:
            client.api.connect_container_to_network(cid, network["Name"])


def apply(ctx: Any, port: int, secret: str, routes: list[dict[str, Any]]) -> dict[str, Any]:
    """Tworzy (albo przestawia na inny port) kontener wejścia, wgrywa konfigurację i przeładowuje nginx bez przerwy."""
    conf = render(routes, secret)  # walidacja przed jakąkolwiek zmianą na węźle
    client = ctx.docker
    current = find_container(client, NAME)
    created = False
    if current and _published_port(client, current["Id"]) != port:
        client.api.remove_container(current["Id"], force=True)
        current = None
    if current is None:
        _ensure_image(client)
        cid = run_container(client, ContainerSpec(name=NAME, image=IMAGE, ports=[PortMap(container=80, host=port)],
                                                  network=ctx.config.docker_network, labels={SYSTEM_LABEL: "ingress"},
                                                  memory_mb=64))  # fmt: skip
        created = True
    else:
        cid = current["Id"]
        if (client.api.inspect_container(cid).get("State") or {}).get("Status") != "running":
            client.api.start(cid)
    _join_account_networks(client, cid)
    data = conf.encode()
    tar = io.BytesIO()
    with tarfile.open(fileobj=tar, mode="w") as archive:
        info = tarfile.TarInfo("default.conf")
        info.size, info.mtime, info.mode = len(data), int(time.time()), 0o644
        archive.addfile(info, io.BytesIO(data))
    client.api.put_archive(cid, CONF, tar.getvalue())
    code, output = _exec(client, cid, ["nginx", "-t"])
    if code:
        raise RuntimeError(f"nginx -t: {output.strip()[-500:]}")
    _exec(client, cid, ["nginx", "-s", "reload"])
    ctx.state.update(ingress={"port": port, "routes": len(routes)})
    return {"ok": True, "port": port, "routes": len(routes), "container": NAME, "created": created}


def remove(ctx: Any) -> dict[str, Any]:
    client = ctx.docker
    current = find_container(client, NAME)
    if current:
        client.api.remove_container(current["Id"], force=True)
    ctx.state.update(ingress=None)
    return {"ok": True, "removed": bool(current)}
