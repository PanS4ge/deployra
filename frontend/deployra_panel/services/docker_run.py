"""Polecenie `docker run` (albo cały docker-compose.yml) z poradnika → dane do kreatora aplikacji.

Proste polecenie zostaje zwykłą aplikacją z obrazu. Gdy używa opcji, których taka aplikacja nie ma (kilka portów,
urządzenia, sieć hosta, kilka kontenerów…), powstaje z niego plik compose o tym samym znaczeniu. Niczego nie wykonujemy
w powłoce — tekst jest tylko czytany, a to, czego nie umiemy przenieść, trafia do `notes`.
"""

from __future__ import annotations

import re
import secrets
import shlex
from typing import Any

import yaml

from ..i18n import t

MAX_LENGTH = 100_000
COMMON_PORTS = {
    "nginx": 80, "httpd": 80, "apache2": 80, "caddy": 80, "redis": 6379, "postgres": 5432, "mysql": 3306,
    "mariadb": 3306, "mongo": 27017, "mongodb": 27017, "node": 3000, "python": 8000, "traefik": 80,
    "vaultwarden/server": 80, "uptime-kuma": 3001, "louislam/uptime-kuma": 3001, "gitea/gitea": 3000,
    "gitlab/gitlab-ce": 80, "grafana/grafana": 3000, "prom/prometheus": 9090, "portainer/portainer-ce": 9000,
    "it-tools": 80, "adguard/adguardhome": 3000, "pihole/pihole": 80, "nextcloud": 80, "wordpress": 80,
    "ghost": 2368, "rabbitmq": 5672, "memcached": 11211,
}
WEB_PORTS = (80, 8080, 3000, 8000, 5000, 8081, 8888, 9000, 8443, 443)  # który z kilku portów jest stroną

SHORT = {"-d": "detach", "-i": "interactive", "-t": "tty", "-p": "publish", "-P": "publish-all", "-e": "env", "-v": "volume", "-m": "memory",
         "-l": "label", "-h": "hostname", "-u": "user", "-w": "workdir", "-c": "cpu-shares", "-a": "attach"}  # fmt: skip
SWITCHES = {"detach", "interactive", "tty", "publish-all", "rm", "privileged", "init", "read-only", "no-healthcheck", "quiet", "sig-proxy",
            "oom-kill-disable", "disable-content-trust"}  # fmt: skip
IGNORED = {"detach", "interactive", "tty", "rm", "restart", "pull", "quiet", "sig-proxy", "attach", "disable-content-trust", "expose", "cidfile",
           "detach-keys", "cpu-shares", "name"}  # fmt: skip — bez znaczenia po wdrożeniu (restart ustawia Deployra)
COMPOSE_ONE = {"hostname": "hostname", "user": "user", "workdir": "working_dir", "shm-size": "shm_size", "platform": "platform", "pid": "pid",
               "ipc": "ipc", "runtime": "runtime", "stop-signal": "stop_signal", "userns": "userns_mode", "cgroupns": "cgroup", "mac-address": "mac_address",
               "pids-limit": "pids_limit"}  # fmt: skip
COMPOSE_MANY = {"cap-add": "cap_add", "cap-drop": "cap_drop", "device": "devices", "security-opt": "security_opt", "dns": "dns", "add-host": "extra_hosts",
                "tmpfs": "tmpfs", "group-add": "group_add", "label": "labels", "sysctl": "sysctls", "dns-search": "dns_search"}  # fmt: skip
COMPOSE_FLAG = {"privileged": "privileged", "init": "init", "read-only": "read_only"}
PLACEHOLDER = re.compile(r"^(/path/|/your/|/my/|/some/|/host/path|/absolute/|<|\{|\[)|path[-_/]?to|your[-_]", re.I)


def parse(text: str, compose: bool = False) -> dict[str, Any]:
    """Dane do kreatora (`prefill`) i `notes` — co zmieniliśmy albo pominęliśmy. ValueError, gdy nie ma czego wdrożyć.
    `compose`: zawsze stack compose, nawet gdy wystarczyłaby zwykła aplikacja z obrazu."""
    text = (text or "").replace("\r\n", "\n").strip()
    if not text or len(text) > MAX_LENGTH:
        raise ValueError(t("drun.err_empty"))
    if re.search(r"^services\s*:", text, re.M):
        return _from_compose(text)
    notes: list[str] = []
    runs = []
    for args in _commands(text, notes):
        if args[:1] == ["docker"] and args[1:2] == ["container"]:
            args = ["docker", *args[2:]]
        if args[:2] in (["docker", "run"], ["podman", "run"], ["docker", "create"]):
            runs.append(_container(args[2:], notes))
    if not runs:
        raise ValueError(t("drun.err_no_command"))
    if not compose and len(runs) == 1 and not runs[0]["extra"] and len(runs[0]["ports"]) < 2 and all(p["proto"] == "tcp" for p in runs[0]["ports"]):
        return _as_image(runs[0], notes)
    return as_compose(runs, notes)


# --- czytanie polecenia ----------------------------------------------------------------------------


def _commands(text: str, notes: list[str]) -> list[list[str]]:
    joined = ""
    for line in text.split("\n"):
        line = re.sub(r"^\s*(?:[$#>]|PS [^>]*>)\s+(?=(?:sudo |docker |podman ))", "", line)
        match = re.search(r"(?:^|\s)#", line)
        while match and (line[:match.start()].count('"') % 2 or line[:match.start()].count("'") % 2):
            match = re.compile(r"\s#").search(line, match.end())
        if match:
            line = line[:match.start()]
        line = line.rstrip()
        more = re.search(r"(?:^|\s)[\\`^]$", line) or line.endswith("\\")
        joined += (line[:-1].rstrip() + " ") if more else line + "\n"
    joined = re.sub(r"\b([A-Za-z]):\\([^\s:\"']*)", lambda m: f"{m[1]}:/" + m[2].replace("\\", "/"), joined)  # C:\dane → C:/dane
    joined = re.sub(r"\$\(([^()]*)\)|`([^`\n]*)`", lambda m: _substitute(m[1] or m[2] or "", notes), joined)
    out: list[list[str]] = []
    for line in joined.split("\n"):
        lexer = shlex.shlex(line, posix=True, punctuation_chars=";&|")
        lexer.whitespace_split, lexer.commenters = True, ""
        try:
            tokens = list(lexer)
        except ValueError:
            raise ValueError(t("drun.err_quotes")) from None
        current: list[str] = []
        for token in [*tokens, ";"]:
            if token and not token.strip(";&|"):
                if current:
                    out.append(current)
                current = []
            elif current or token not in ("sudo", "sudo -E"):
                current.append(token)
    return out


def _substitute(command: str, notes: list[str]) -> str:
    """`$(pwd)`, `$(openssl rand -hex 32)`… — bez wykonywania czegokolwiek."""
    command = command.strip()
    if command == "pwd":
        return "$PWD"
    if re.search(r"rand|uuid|pwgen|urandom", command):
        return secrets.token_urlsafe(32)
    if re.match(r"id -[ug]", command):
        return "1000"
    notes.append(t("drun.note_shell", what=f"$({command[:60]})"))
    return ""


def _options(args: list[str]) -> tuple[list[tuple[str, str]], list[str]]:
    """Opcje `docker run` i reszta (obraz + polecenie). Opcja spoza list ma wartość, jeśli po niej nie stoi następna opcja."""
    out, i = [], 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            i += 1
            break
        if not arg.startswith("-") or arg == "-":
            break
        i += 1
        if arg.startswith("--"):
            name, eq, value = arg[2:].partition("=")
            name = {"net": "network", "volumes": "volume", "environment": "env"}.get(name, name)
            if not eq and name not in SWITCHES:
                if i < len(args):
                    value, i = args[i], i + 1
            out.append((name, value))
            continue
        while len(arg) > 1:  # -itd, -p80:80, -it -v…
            name = SHORT.get("-" + arg[1])
            if name is None:
                out.append(("-" + arg[1], ""))
                break
            if name in SWITCHES:
                out.append((name, ""))
                arg = "-" + arg[2:]
                continue
            value = arg[2:].removeprefix("=")
            if not value and i < len(args):
                value, i = args[i], i + 1
            out.append((name, value))
            break
    return out, args[i:]


def _container(args: list[str], notes: list[str]) -> dict[str, Any]:
    options, rest = _options(args)
    if not rest:
        raise ValueError(t("drun.err_no_image"))
    image = rest[0]
    box: dict[str, Any] = {"name": "", "image": image, "command": rest[1:], "ports": [], "env": {}, "volumes": [], "memory_mb": None, "cpus": None,
                           "extra": {}, "host_network": False}  # fmt: skip
    extra = box["extra"]
    for name, value in options:
        if name == "name":
            box["name"] = value
        elif name == "publish":
            box["ports"] += _ports(value, notes)
        elif name == "env":
            key, eq, val = value.partition("=")
            if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", key):
                box["env"][key] = val
                if not eq or re.search(r"\$\{?[A-Za-z_]", val):
                    notes.append(t("drun.note_env", key=key))
        elif name == "volume":
            _volume(box, value, notes)
        elif name == "mount":
            parts = dict(p.partition("=")[::2] for p in value.split(","))
            source, target = parts.get("source") or parts.get("src") or "", parts.get("target") or parts.get("dst") or parts.get("destination") or ""
            if parts.get("type") == "tmpfs":
                extra.setdefault("tmpfs", []).append(target)
            else:
                _volume(box, f"{source}:{target}" + (":ro" if "readonly" in parts or "ro" in parts else ""), notes)
        elif name == "memory":
            box["memory_mb"] = _megabytes(value)
        elif name == "cpus":
            box["cpus"] = float(value) if re.fullmatch(r"\d+(\.\d+)?", value) else None
        elif name == "network":
            if value == "host":
                extra["network_mode"], box["host_network"] = "host", True
            elif value.startswith("container:") or value == "none":
                extra["network_mode"] = value
        elif name == "entrypoint":
            extra["entrypoint"] = shlex.split(value) if value else []
        elif name == "gpus":
            count = value if value.isdigit() else "all"
            extra["deploy"] = {"resources": {"reservations": {"devices": [
                {"driver": "nvidia", "count": int(count) if count.isdigit() else count, "capabilities": ["gpu"]}]}}}  # fmt: skip
        elif name == "ulimit":
            key, _, limit = value.partition("=")
            soft, _, hard = limit.partition(":")
            if soft.lstrip("-").isdigit():
                extra.setdefault("ulimits", {})[key] = {"soft": int(soft), "hard": int(hard)} if hard.lstrip("-").isdigit() and hard else int(soft)
        elif name in COMPOSE_FLAG:
            if value.lower() != "false":
                extra[COMPOSE_FLAG[name]] = True
        elif name in COMPOSE_ONE:
            extra[COMPOSE_ONE[name]] = value
        elif name in COMPOSE_MANY:
            extra.setdefault(COMPOSE_MANY[name], []).append(value)
        elif name not in IGNORED:
            notes.append(t("drun.note_option", option=name if name.startswith("-") else f"--{name}"))
    box["name"] = _slug(box["name"] or re.split(r"[:@]", image.rsplit("/", 1)[-1])[0])
    return box


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40].strip("-") or "app"


def _ports(value: str, notes: list[str]) -> list[dict]:
    """`[ip:][host:]kontener[/udp]` (także zakresy)."""
    body, _, proto = value.partition("/")
    parts = re.sub(r"^\[[^\]]*\]:", "", body).split(":")
    target, host = parts[-1], parts[-2] if len(parts) > 1 else ""
    if not re.fullmatch(r"\d+(-\d+)?", target) or (host and not re.fullmatch(r"\d+(-\d+)?", host)):
        notes.append(t("drun.note_option", option=f"-p {value}"))
        return []
    ip = parts[0] if len(parts) > 2 else ""
    return [{"host": host, "target": target, "proto": proto.lower() or "tcp", "ip": ip}]


def _volume(box: dict, value: str, notes: list[str]) -> None:
    match = re.fullmatch(r"(?:((?:[A-Za-z]:/)?[^:]*):)?(/[^:]*)(?::([A-Za-z,]+))?", value)
    if not match:
        notes.append(t("drun.note_option", option=f"-v {value}"))
        return
    source, target, ro = (match[1] or "").strip(), match[2], "ro" in (match[3] or "").split(",")
    local = source.startswith(("$", "~", "./", "../")) or source == "." or re.match(r"[A-Za-z]:/", source) or PLACEHOLDER.search(source)
    if source.startswith("/") and not local:
        box["volumes"].append((source, target, ro))
        return
    last = re.sub(r"^\$\{?\w+\}?", "", source).rstrip("/").rsplit("/", 1)[-1]
    if local and re.search(r"\.[A-Za-z0-9]{1,5}$", target):  # pojedynczy plik z katalogu autora poradnika — u nas go nie ma
        notes.append(t("drun.note_file", path=target))
        return
    name = source if source and not local else f"{box['name'] or 'app'}-{_slug(last if last not in ('', '.') else target)}"
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,100}", name):
        name = _slug(name)
    if local or not source:
        notes.append(t("drun.note_volume", source=source or "—", target=target, name=name))
    box["volumes"].append((name, target, ro))


def _megabytes(value: str) -> int | None:
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([bkmgt]?)b?", value.strip().lower())
    if not match:
        return None
    factor = {"": 1 / 1048576, "b": 1 / 1048576, "k": 1 / 1024, "m": 1, "g": 1024, "t": 1048576}[match[2]]
    return max(16, round(float(match[1]) * factor))


# --- wynik dla kreatora ----------------------------------------------------------------------------


def guess_port(image: str) -> int | None:
    name = re.split(r"[:@]", image.split("/", 1)[-1] if image.count("/") > 1 else image)[0].removeprefix("library/")
    return COMMON_PORTS.get(name) or COMMON_PORTS.get(name.rsplit("/", 1)[-1])


def _main_port(box: dict) -> dict | None:
    tcp = [p for p in box["ports"] if p["proto"] == "tcp" and p["target"].isdigit()]
    return min(tcp, key=lambda p: WEB_PORTS.index(int(p["target"])) if int(p["target"]) in WEB_PORTS else len(WEB_PORTS)) if tcp else None


def _result(kind: str, box: dict, source: dict, env: dict[str, str], notes: list[str], **more: Any) -> dict[str, Any]:
    from deployra_common import envfile

    main = _main_port(box)
    port = int(main["target"]) if main else guess_port(box["image"]) or next((int(p["target"]) for p in box["ports"] if p["target"].isdigit()), None)
    if main and main["host"]:
        notes.append(t("drun.note_port", host=main["host"]))
    if not port:
        notes.append(t("drun.note_no_port"))
    host = port if box["host_network"] else None  # sieć hosta: aplikacja sama zajmuje swój port
    return {"key": "", "kind": kind, "name": box["name"], "container_port": port, "host_port": host, "source": {"kind": kind, **source},
            "env": envfile.dump(env, {}), "volumes": "", "memory_mb": None, "cpus": None, "notes": list(dict.fromkeys(notes)), **more}  # fmt: skip


def _as_image(box: dict, notes: list[str]) -> dict[str, Any]:
    volumes = "".join(f"{s}:{d}{':ro' if ro else ''}\n" for s, d, ro in box["volumes"])
    return _result("image", box, {"image": box["image"], "command": box["command"] or None}, box["env"], notes, volumes=volumes,
                   memory_mb=box["memory_mb"], cpus=box["cpus"])  # fmt: skip


def as_compose(runs: list[dict], notes: list[str]) -> dict[str, Any]:
    main = next((r for r in runs if _main_port(r) and int(_main_port(r)["target"]) in WEB_PORTS), None) or next((r for r in runs if r["ports"]), runs[-1])
    services, volumes, env = {}, {}, {}
    for box in runs:
        service: dict[str, Any] = {"image": box["image"], "restart": "unless-stopped"}
        if box["command"]:
            service["command"] = [c.replace("$", "$$") for c in box["command"]]
        values = {}
        for key, value in box["env"].items():
            if env.setdefault(key, value) == value and re.fullmatch(r"[A-Za-z_]\w*", key):
                values[key] = "${" + key + "}"  # wartość zostaje w zmiennych aplikacji
            else:
                values[key] = value.replace("$", "$$")
        if values:
            service["environment"] = values
        skip = _main_port(box) if box is main else None  # port strony publikuje Deployra
        ports = [f"{p['ip'] + ':' if p['ip'] else ''}{p['host'] + ':' if p['host'] else ''}{p['target']}{'/udp' if p['proto'] == 'udp' else ''}"
                 for p in box["ports"] if p is not skip]  # fmt: skip
        if ports and not box["host_network"]:
            service["ports"] = ports
        if box["volumes"]:
            service["volumes"] = [f"{s}:{d}{':ro' if ro else ''}" for s, d, ro in box["volumes"]]
            volumes.update({s: None for s, _, _ in box["volumes"] if not s.startswith("/")})
        if box["memory_mb"]:
            service["mem_limit"] = f"{box['memory_mb']}m"
        if box["cpus"]:
            service["cpus"] = box["cpus"]
        service.update(box["extra"])
        name = box["name"]
        while name in services:
            name += "-2"
        box["service"] = name
        services[name] = service
    data: dict[str, Any] = {"services": services, **({"volumes": {k: {} for k in volumes}} if volumes else {})}
    text = yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=1000)
    env = {k: v for k, v in env.items() if re.fullmatch(r"[A-Za-z_]\w*", k)}
    return _result("compose", main, {"compose": text, "expose_service": main["service"] if len(services) > 1 else None}, env, notes)


def _from_compose(text: str) -> dict[str, Any]:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        raise ValueError(t("cfg.err_parse", line=mark.line + 1 if mark else "?")) from None
    services = data.get("services") if isinstance(data, dict) else None
    if not isinstance(services, dict) or not all(isinstance(s, dict) for s in services.values()) or not services:
        raise ValueError(t("drun.err_no_command"))
    boxes = []
    for name, service in services.items():
        ports = []
        for entry in service.get("ports") or []:
            if isinstance(entry, dict):
                entry = f"{entry.get('published') or ''}:{entry.get('target')}/{entry.get('protocol') or 'tcp'}".lstrip(":")
            ports += _ports(re.sub(r"\$\{\w+:?-(\d+)\}", r"\1", str(entry)), [])
        boxes.append({"name": _slug(str(name)), "service": name, "image": str(service.get("image") or ""), "ports": ports,
                      "host_network": service.get("network_mode") == "host"})  # fmt: skip
    main = next((b for b in boxes if _main_port(b)), boxes[0])
    out = _result("compose", main, {"compose": text + "\n", "expose_service": main["service"] if len(boxes) > 1 else None}, {}, [])
    out["notes"] = [n for n in out["notes"] if n == t("drun.note_no_port")]  # porty z pliku zostają tak, jak są
    missing = sorted(set(re.findall(r"(?<!\$)\$\{(\w+)\}", text)))
    if missing:
        out["env"] = "".join(f"{key}=\n" for key in missing)
        out["notes"].append(t("drun.note_missing", keys=", ".join(missing[:12])))
    return out
