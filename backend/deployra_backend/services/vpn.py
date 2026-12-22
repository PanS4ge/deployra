"""Internet aplikacji przez WireGuard (`AppSpec.vpn`).

Tunel trzyma osobny kontener `deployra-vpn-<slug>`: to on ma NET_ADMIN, port hosta i miejsce w sieci Dockera,
a kontener aplikacji dzieli z nim sieć (`network_mode: container:…`) i nie dostaje żadnych dodatkowych uprawnień.

- Zwykłym łączem wychodzą tylko: zaszyfrowane pakiety WireGuarda, odpowiedzi na połączenia przychodzące (bramka,
  port hosta) i ruch do sąsiednich kontenerów. Gdy tunel padnie, aplikacja traci internet, zamiast pokazać IP węzła.
- Pliku .conf nie wykonujemy: z konfiguracji bierzemy sprawdzone pola, a PostUp i podobne są pomijane.
- `keep_up` co pół minuty podnosi tunel, który padł, i podpina do niego aplikację na nowo.
"""

from __future__ import annotations

import io
import ipaddress
import shlex
import socket
import tarfile
import time
from typing import Any

from loguru import logger

from deployra_common import wg
from deployra_common.i18n import tr
from deployra_common.jobs import Job, JobFailed
from deployra_common.schemas import AppVpn, PortMap

from . import docker_svc, limits

SYSTEM = "vpn"
IMAGE = "deployra/app-vpn:1"  # budowany raz na węźle; po zmianie DOCKERFILE podnieś numer
DOCKERFILE = """FROM alpine:3.22
RUN apk add --no-cache iproute2 iptables iptables-legacy wireguard-tools-wg wireguard-go
"""
CONF_DIR = "/etc/deployra-vpn"
READY = "/dev/shm/ready"  # tmpfs: znika przy każdym starcie kontenera
MARK = 51820  # fwmark pakietów WireGuarda i numer tablicy tras
ONLINE = 190  # s od handshake'u; przy ruchu i keepalive nowy jest najpóźniej co 2–3 minuty
START_WAIT, HANDSHAKE_WAIT = 20.0, 25.0
INTERVAL = 30.0  # co ile sekund `keep_up`
PRIVATE = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "169.254.0.0/16")
IP_SERVICES = ("https://api.ipify.org", "https://icanhazip.com")
TUN = "/dev/net/tun"


def container_name(slug: str) -> str:
    return f"deployra-vpn-{slug}"


# --- konfiguracja i skrypt kontenera --------------------------------------------------------------


def resolve(endpoint: str) -> str:
    """host:port → ip:port. Nazwę rozwiązuje węzeł, bo kontener tunelu nie ma DNS-u, dopóki tunel nie działa."""
    host, _, port = endpoint.rpartition(":")
    try:
        return f"{ipaddress.IPv4Address(host)}:{port}"
    except ValueError:
        pass
    try:
        return f"{socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_DGRAM)[0][4][0]}:{port}"
    except (OSError, IndexError, UnicodeError) as exc:
        raise JobFailed(tr("node.vpn.no_dns", host=host)) from exc


def wg_conf(vpn: AppVpn, endpoint: str) -> str:
    """Format `wg setconf`; cały ruch IPv4 idzie do serwera."""
    lines = ["[Interface]", f"PrivateKey = {vpn.private_key}", f"FwMark = {MARK}", "", "[Peer]", f"PublicKey = {vpn.public_key}"]
    if vpn.preshared_key:
        lines.append(f"PresharedKey = {vpn.preshared_key}")
    lines += ["AllowedIPs = 0.0.0.0/0", f"Endpoint = {endpoint}", f"PersistentKeepalive = {wg.CLIENT_KEEPALIVE}"]
    return "\n".join(lines) + "\n"


def script(vpn: AppVpn) -> str:
    """Najpierw zapora (zanim aplikacja w ogóle ruszy), potem tunel i trasy.

    Odpowiedzi na połączenia przychodzące poznajemy po adresie źródłowym (reguła `from`), więc wracają tą samą drogą
    także przy ścisłym rp_filter i bez zmian w sysctl, których kontener i tak nie może zrobić."""
    blocked = "".join(f"$IPT -A OUTPUT -o wg0 -d {net} -j DROP\n" for net in PRIVATE) if vpn.internet_only else ""
    return f"""#!/bin/sh
set -eu
rm -f {READY}
IPT="iptables -w"; IP6T="ip6tables -w"
if ! iptables -w -L -n >/dev/null 2>&1; then IPT="iptables-legacy -w"; IP6T="ip6tables-legacy -w"; fi

$IPT -P OUTPUT DROP
$IPT -P FORWARD DROP
$IPT -F OUTPUT
$IPT -F INPUT
if $IP6T -P OUTPUT DROP 2>/dev/null; then
  $IP6T -F OUTPUT
  $IP6T -A OUTPUT -o lo -j ACCEPT
elif [ -n "$(ip -6 addr show scope global 2>/dev/null)" ]; then
  echo "IPv6 cannot be blocked" >&2; exit 1
fi
$IPT -A OUTPUT -o lo -j ACCEPT
{blocked}$IPT -A OUTPUT -o wg0 -j ACCEPT
$IPT -A OUTPUT -m mark --mark {MARK} -j ACCEPT
$IPT -A OUTPUT -m conntrack --ctstate ESTABLISHED --ctdir REPLY -j ACCEPT
$IPT -A INPUT -i wg0 -m conntrack --ctstate NEW,INVALID -j DROP
ip -4 route show scope link | while read -r net _ dev _; do
  $IPT -A OUTPUT -o "$dev" -d "$net" -j ACCEPT
done

ip link add wg0 type wireguard 2>/dev/null || wireguard-go wg0
wg setconf wg0 {CONF_DIR}/wg.conf
base="$(ip -4 route show default | sed -n 's/.* dev \\([^ ]*\\).*/\\1/p' | head -n 1)"
mtu=$(($(cat "/sys/class/net/${{base:-eth0}}/mtu") - 80))
want={vpn.mtu or 0}
if [ "$want" -gt 0 ] && [ "$want" -lt "$mtu" ]; then mtu="$want"; fi
for addr in $(ip -4 -o addr show scope global | awk '{{print $4}}' | cut -d/ -f1); do
  ip -4 rule add pref 100 from "$addr" table main
done
ip -4 addr add {shlex.quote(vpn.address)}/32 dev wg0
ip link set wg0 mtu "$mtu" up
ip -4 route add default dev wg0 table {MARK}
ip -4 rule add pref 110 table main suppress_prefixlength 0
ip -4 rule add pref 120 not fwmark {MARK} table {MARK}
touch {READY}

trap 'exit 0' TERM INT
while ip link show wg0 >/dev/null 2>&1; do sleep 30 & wait $!; done
echo "wg0 is gone" >&2
exit 1
"""


def _archive(files: dict[str, str]) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        folder = tarfile.TarInfo(CONF_DIR.strip("/"))
        folder.type, folder.mode = tarfile.DIRTYPE, 0o700
        tar.addfile(folder)
        for name, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(f"{CONF_DIR.strip('/')}/{name}")
            info.size, info.mode = len(data), 0o600
            tar.addfile(info, io.BytesIO(data))
    return out.getvalue()


# --- kontener tunelu ------------------------------------------------------------------------------


def _ensure_image(client: Any, job: Job) -> None:
    try:
        client.api.inspect_image(IMAGE)
        return
    except Exception:  # noqa: BLE001 — pierwszy raz na tym węźle
        pass
    job.log(tr("node.vpn.building"))
    for event in client.api.build(fileobj=io.BytesIO(DOCKERFILE.encode()), tag=IMAGE, rm=True, pull=True, decode=True):
        if "error" in event:
            raise JobFailed(str(event["error"]).strip())


def _exec(client: Any, cid: str, cmd: list[str]) -> tuple[int, str]:
    try:
        eid = client.api.exec_create(cid, cmd)["Id"]
        out = client.api.exec_start(eid)
        return int(client.api.exec_inspect(eid).get("ExitCode") or 0), out.decode(errors="replace")
    except Exception as exc:  # noqa: BLE001 — kontener wstaje albo właśnie padł
        return 1, str(exc)


def _create(client: Any, slug: str, vpn: AppVpn, endpoint: str, network: str, extra: list[str], ports: list[PortMap], alias: str,
            tun: bool) -> str:  # fmt: skip
    created: list[str] = []
    # alias: wspólne wejście i sąsiednie kontenery szukają aplikacji pod `app-<slug>`, a jej sieć jest teraz tutaj
    networking = client.api.create_networking_config({network: client.api.create_endpoint_config(aliases=[alias])})

    def make(given: dict[str, Any]) -> str:
        host_config = client.api.create_host_config(
            port_bindings={f"{p.container}/{p.protocol}": p.host for p in ports if p.host} or None,
            restart_policy={"Name": "unless-stopped"},
            network_mode=network,
            cap_add=["NET_ADMIN"],
            devices=[f"{TUN}:{TUN}:rwm"] if tun else None,  # wireguard-go, gdy jądro nie ma WireGuarda
            dns=vpn.dns,
            security_opt=["no-new-privileges:true"],
            log_config={"Type": "json-file", "Config": {"max-size": "1m", "max-file": "2"}},
            **given,
        )
        created[:] = [client.api.create_container(
            IMAGE, command=["sh", f"{CONF_DIR}/run.sh"], name=container_name(slug), labels={docker_svc.SYSTEM_LABEL: SYSTEM},
            ports=[p.container for p in ports] or None, host_config=host_config, networking_config=networking,
        )["Id"]]  # fmt: skip
        client.api.put_archive(created[0], "/", _archive({"wg.conf": wg_conf(vpn, endpoint), "run.sh": script(vpn)}))
        for name in extra:  # przed startem, bo skrypt czyta sieci raz
            client.api.connect_container_to_network(created[0], name, aliases=[alias])
        return created[0]

    try:
        return limits.launch(client, make, memory_mb=64)
    except BaseException:
        for left in created:
            client.api.remove_container(left, force=True)
        raise


def start(ctx: Any, job: Job, client: Any, slug: str, vpn: AppVpn, network: str, extra: list[str], ports: list[PortMap], alias: str) -> str:
    """Stawia tunel i czeka, aż serwer WireGuard odpowie. Zwraca id kontenera, z którego sieci ma korzystać aplikacja."""
    _ensure_image(client, job)
    docker_svc.ensure_network(client, network)
    endpoint = resolve(vpn.endpoint)
    job.log(tr("node.vpn.starting", endpoint=vpn.endpoint))
    args = (client, slug, vpn, endpoint, network, extra, ports, alias)
    try:
        cid = _create(*args, tun=True)
    except Exception as exc:  # noqa: BLE001 — host bez /dev/net/tun poradzi sobie z WireGuardem w jądrze
        if TUN not in str(exc):
            raise
        cid = _create(*args, tun=False)
    try:
        _wait(ctx, job, client, cid, vpn.endpoint)
    except BaseException:
        client.api.remove_container(cid, force=True)
        raise
    ip = exit_ip(client, cid)
    job.log(tr("node.vpn.connected", ip=ip) if ip else "⚠ " + tr("node.vpn.no_internet"))
    return cid


def armed(client: Any, cid: str, seconds: float = START_WAIT) -> bool:
    """Czy zapora i trasy już stoją (dopiero wtedy wolno uruchomić aplikację)."""
    deadline = time.monotonic() + seconds
    while True:
        if _exec(client, cid, ["test", "-f", READY])[0] == 0:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.5)


def _wait(ctx: Any, job: Job, client: Any, cid: str, endpoint: str) -> None:
    if not armed(client, cid, getattr(ctx, "vpn_start_wait", START_WAIT)):
        job.log(client.api.logs(cid, tail=30).decode(errors="replace").rstrip())
        raise JobFailed(tr("node.vpn.not_started"))
    deadline = time.monotonic() + getattr(ctx, "vpn_handshake_wait", HANDSHAKE_WAIT)
    while not handshake(client, cid):
        if time.monotonic() >= deadline:
            raise JobFailed(tr("node.vpn.no_handshake", endpoint=endpoint))
        time.sleep(0.5)


def handshake(client: Any, cid: str) -> int:
    """Czas ostatniego połączenia z serwerem (0 — jeszcze nie było)."""
    code, out = _exec(client, cid, ["wg", "show", "wg0", "latest-handshakes"])
    cols = out.split()
    return int(cols[-1]) if code == 0 and len(cols) >= 2 and cols[-1].isdigit() else 0


def exit_ip(client: Any, cid: str) -> str | None:
    """Adres, pod którym aplikację widać w internecie — zapytany z jej sieci, więc przez tunel."""
    for url in IP_SERVICES:
        code, out = _exec(client, cid, ["wget", "-q", "-T", "6", "-O", "-", url])
        try:
            if code == 0:
                return str(ipaddress.ip_address(out.strip()))
        except ValueError:
            pass
    return None


def remove(client: Any, slug: str) -> bool:
    found = docker_svc.find_container(client, container_name(slug))
    if found:
        client.api.remove_container(found["Id"], force=True)
    return bool(found)


# --- stan i pilnowanie ----------------------------------------------------------------------------


def record(vpn: AppVpn | None) -> dict[str, str] | None:
    """Co zapamiętać w state.json: bez klucza prywatnego."""
    return {"endpoint": vpn.endpoint, "server_key": vpn.public_key} if vpn else None


def status(ctx: Any, slug: str) -> dict[str, Any]:
    info = ctx.state.get("apps", {}).get(slug) or {}
    if not info.get("vpn"):
        return {"active": False}
    client = ctx.docker_for(info.get("endpoint"))
    out: dict[str, Any] = {"active": True, "endpoint": info["vpn"]["endpoint"], "online": False, "handshake": None, "ip": None}
    found = docker_svc.find_container(client, container_name(slug))
    if not found or found.get("State") != "running":
        return out
    at = handshake(client, found["Id"])
    out.update(handshake=at or None, online=bool(at and time.time() - at < ONLINE))
    if out["online"]:
        out["ip"] = exit_ip(client, found["Id"])
    return out


def _waits_for_network(state: dict) -> bool:
    """Aplikacja nie wstała, bo tunel jeszcze nie działał (np. start serwera) — w odróżnieniu od zatrzymanej ręcznie."""
    error = str(state.get("Error") or "").lower()
    return not state.get("Running") and ("network" in error or "no such container" in error)


def _keep_one(ctx: Any, slug: str, info: dict) -> None:
    from . import apps, netns

    client = ctx.docker_for(info.get("endpoint"))
    app = docker_svc.find_container(client, apps.container_name(slug))
    side = docker_svc.find_container(client, container_name(slug))
    if not app or not side:
        return
    detail = client.api.inspect_container(app["Id"])
    state = detail.get("State") or {}
    if not state.get("Running") and not _waits_for_network(state):  # zatrzymana przez kogoś — tunel też może stać
        return
    if side.get("State") != "running":
        logger.warning(tr("node.vpn.log_restart", slug=slug))
        client.api.start(side["Id"])
    owner = client.api.inspect_container(side["Id"])
    if netns.reason(detail, owner) or _waits_for_network(state):
        if armed(client, side["Id"]):
            logger.warning(tr("node.vpn.log_reattach", slug=slug))
            client.api.restart(app["Id"])
        return
    at = handshake(client, side["Id"])
    if at and time.time() - at < ONLINE:
        return
    host = info["vpn"]["endpoint"].rpartition(":")[0]
    if not host.replace(".", "").isdigit():  # serwer pod nazwą mógł zmienić IP (domowe łącze)
        _exec(client, side["Id"], ["wg", "set", "wg0", "peer", info["vpn"]["server_key"], "endpoint", resolve(info["vpn"]["endpoint"])])


def keep_up(ctx: Any) -> None:
    for slug, info in (ctx.state.get("apps") or {}).items():
        if not info.get("vpn"):
            continue
        lock = ctx.deploy_lock(slug)
        if not lock.acquire(blocking=False):  # trwa wdrożenie
            continue
        try:
            _keep_one(ctx, slug, info)
        except Exception as exc:  # noqa: BLE001 — jedna aplikacja nie może zatrzymać pilnowania pozostałych
            logger.warning(f"vpn {slug}: {exc}")
        finally:
            lock.release()
