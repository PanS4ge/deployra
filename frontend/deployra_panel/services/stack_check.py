"""Podgląd pliku stacka bez Dockera i bez pytania węzła: usługi, profile, zmienne bez wartości, porty, błędy i różnice.

Liczy się na żywo przy pisaniu w edytorze, więc nigdy nie rzuca wyjątku z powodu treści pliku. W wyniku są tylko nazwy
zmiennych, bez wartości.
"""

from __future__ import annotations

import re
from typing import Any

import yaml

from deployra_common.hostaccess import VARIABLE, expanded

from ..i18n import t
from . import deploy

SINCE = (5, 4, 0)  # profile, historia, akcje na usługach i powrót po błędzie (zaktualizować przy wydaniu)
PROFILES_VAR = "COMPOSE_PROFILES"
SECRET = re.compile(r"PASS|HASL|SECRET|TOKEN|SALT|PWD|(^|_)KEY(_|$)", re.IGNORECASE)
DATABASES = {3306: "MySQL/MariaDB", 5432: "PostgreSQL", 6379: "Redis", 27017: "MongoDB", 1433: "SQL Server", 9200: "Elasticsearch", 11211: "Memcached", 5984: "CouchDB"}
LOOPBACK = ("127.", "::1", "[::1]", "localhost")
_PORT = re.compile(r"^(?:(?P<ip>\[[^\]]*\]|\d+(?:\.\d+){3}|localhost):)?(?:(?P<host>\d+(?:-\d+)?)?:)?(?P<box>\d+(?:-\d+)?)(?:/(?P<proto>\w+))?$")
MAX_RANGE = 200


def supported(node: dict[str, Any]) -> bool:
    return deploy.node_since(node, SINCE)


def since_text() -> str:
    return ".".join(map(str, SINCE))


def split_profiles(value: str | None) -> list[str]:
    return [p for p in dict.fromkeys(part.strip() for part in (value or "").split(",")) if p]


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _span(text: str) -> range:
    low, _, high = text.partition("-")
    return range(int(low), min(int(high or low), int(low) + MAX_RANGE) + 1)


def service_ports(svc: dict[str, Any]) -> list[dict[str, Any]]:
    """Porty hosta usługi po podstawieniu zmiennych: krótka i długa składnia, zakresy, adres nasłuchu."""
    out = []
    for entry in svc.get("ports") or [] if isinstance(svc.get("ports"), list) else []:
        if isinstance(entry, dict):
            ip, host, box, proto = str(entry.get("host_ip") or ""), str(entry.get("published") or ""), str(entry.get("target") or ""), entry.get("protocol")
        else:
            found = _PORT.match(str(entry).strip())
            if not found:
                continue
            ip, host, box, proto = found["ip"] or "", found["host"] or "", found["box"], found["proto"]
        if not re.fullmatch(r"\d+(-\d+)?", host) or not re.fullmatch(r"\d+(-\d+)?", box):
            continue
        boxes = _span(box)
        for index, port in enumerate(_span(host)):
            out.append({"host": port, "container": boxes[min(index, len(boxes) - 1)], "proto": str(proto or "tcp").lower(), "ip": ip})
    return out


def _strings(data: Any):
    if isinstance(data, str):
        yield data
    elif isinstance(data, dict):
        for value in data.values():
            yield from _strings(value)
    elif isinstance(data, list):
        for value in data:
            yield from _strings(value)


def _variables(data: dict[str, Any], env: dict[str, str]) -> list[dict[str, Any]]:
    """Zmienne użyte w pliku. `missing` = compose wstawi pusty tekst, `required` = compose odmówi startu."""
    found: dict[str, str] = {}
    rank = {"default": 0, "set": 1, "missing": 2, "required": 3}

    def note(name: str, state: str) -> None:
        if rank[state] >= rank.get(found.get(name, "default"), 0):
            found[name] = state

    def scan(text: str, depth: int = 0) -> None:
        for match in VARIABLE.finditer(text):
            if match["escaped"]:
                continue
            name, op, other = match["name"] or match["braced"], match["op"] or "", match["other"] or ""
            if name in env and (env[name] != "" or not op.startswith(":")):
                note(name, "set")
            elif op.endswith("?"):
                note(name, "required")
            else:
                note(name, "default" if op else "missing")
            if other and not op.endswith("?") and depth < 5:
                scan(other, depth + 1)

    for text in _strings(data):
        scan(text)
    for svc in _dict(data.get("services")).values():  # `environment: [HASLO]` bez wartości bierze ją z .env
        listed = _dict(svc).get("environment")
        names = [k for k, v in listed.items() if v is None] if isinstance(listed, dict) else [e for e in listed or [] if isinstance(e, str) and "=" not in e]
        for name in names:
            if re.fullmatch(r"[A-Za-z_]\w*", str(name)):
                note(str(name), "set" if name in env else "missing")
    return [{"name": name, "state": state, "secret": bool(SECRET.search(name))} for name, state in found.items() if name != PROFILES_VAR]


def _needs(svc: dict[str, Any]) -> list[tuple[str, str]]:
    """`depends_on` → (usługa, warunek), bez zależności opcjonalnych."""
    listed = svc.get("depends_on")
    if isinstance(listed, dict):
        return [(str(k), str(_dict(v).get("condition") or "")) for k, v in listed.items() if _dict(v).get("required") is not False]
    return [(str(k), "") for k in listed] if isinstance(listed, list) else []


def _parse(text: str) -> tuple[dict[str, Any], str | None]:
    try:
        data = yaml.safe_load(text or "")
    except yaml.MarkedYAMLError as exc:
        mark = exc.problem_mark or exc.context_mark
        return {}, t("stacks.bad_yaml", line=mark.line + 1 if mark else "?", error=exc.problem or exc.context or "")
    except (yaml.YAMLError, ValueError, RecursionError) as exc:
        return {}, t("stacks.bad_yaml", line="?", error=exc)
    services = _dict(data).get("services")
    if not isinstance(services, dict) or not services:
        return {}, t("stacks.no_services")
    if wrong := next((str(k) for k, v in services.items() if not isinstance(v, dict)), None):
        return {}, t("stacks.bad_service", name=wrong)
    return data, None


def look(text: str, env: dict[str, str] | None = None, chosen: list[str] | None = None, saved: dict[str, Any] | None = None) -> dict[str, Any]:
    """`chosen` — profile zaznaczone w formularzu (wpis w .env ma pierwszeństwo), `saved` — zapisana wersja do porównania."""
    env = dict(env or {})
    typed = env.get(PROFILES_VAR)
    active = split_profiles(typed) if typed else list(chosen or [])
    data, error = _parse(text)
    out: dict[str, Any] = {"error": error, "services": [], "removed": [], "profiles": [], "variables": [], "problems": [], "tips": [], "active": active,
                           "typed": bool(typed), "changed": False}  # fmt: skip
    if error:
        return out
    ready = expanded(data, env)
    services: dict[str, dict[str, Any]] = {str(k): v for k, v in ready["services"].items()}
    old = _dict(expanded(_parse(saved["compose"])[0], saved.get("env") or {}).get("services")) if saved else {}
    old_active = split_profiles((saved.get("env") or {}).get(PROFILES_VAR)) if saved else []
    members: dict[str, list[str]] = {}

    def on(svc: dict[str, Any], enabled: list[str]) -> bool:
        listed = [str(p) for p in svc.get("profiles") or []] if isinstance(svc.get("profiles"), list) else []
        return not listed or "*" in enabled or bool(set(listed) & set(enabled))

    for name, svc in services.items():
        listed = [str(p) for p in svc.get("profiles") or []] if isinstance(svc.get("profiles"), list) else []
        for profile in listed:
            members.setdefault(profile, []).append(name)
        before = old.get(name)
        change = None
        if saved and old:
            change = "new" if before is None else "changed" if before != svc or on(_dict(before), old_active) != on(svc, active) else "same"
        out["services"].append({"name": name, "image": str(svc.get("image") or ""), "build": bool(svc.get("build")), "profiles": listed, "on": on(svc, active),
                                "ports": service_ports(svc), "needs": [n for n, _ in _needs(svc)], "change": change})  # fmt: skip
    out["removed"] = [str(name) for name in old if name not in services]
    out["changed"] = bool(out["removed"]) or any(s["change"] in ("new", "changed") for s in out["services"])
    out["profiles"] = [{"name": p, "services": names, "on": p in active or "*" in active} for p, names in members.items()]
    out["variables"] = _variables(data, env)
    _problems(out, services)
    return out


def _problems(out: dict[str, Any], services: dict[str, dict[str, Any]]) -> None:
    working = {s["name"]: s for s in out["services"] if s["on"]}
    if not working:
        out["problems"].append(t("stacks.all_off"))
    seen: dict[tuple[int, str, str], str] = {}
    once: set[str] = set()
    for name, item in working.items():
        for other, condition in _needs(services[name]):
            if condition == "service_completed_successfully":
                once.add(other)
            if other not in services:
                out["problems"].append(t("stacks.needs_missing", service=name, other=other))
            elif other not in working:
                out["problems"].append(t("stacks.needs_off", service=name, other=other, profile=", ".join(next(s["profiles"] for s in out["services"] if s["name"] == other))))
        for port in item["ports"]:
            for ip in {port["ip"], ""} if port["ip"] else {k[2] for k in seen if k[:2] == (port["host"], port["proto"])} | {""}:
                if (owner := seen.get((port["host"], port["proto"], ip))) is not None:
                    out["problems"].append(t("stacks.port_twice", port=port["host"], first=owner, second=name))
                    break
            seen.setdefault((port["host"], port["proto"], port["ip"]), name)
            if port["container"] in DATABASES and not port["ip"].startswith(LOOPBACK):
                out["tips"].append(t("stacks.open_db", service=name, kind=DATABASES[port["container"]], port=port["host"], container=port["container"]))
    required = [v["name"] for v in out["variables"] if v["state"] == "required"]
    if required:
        out["problems"].append(t("stacks.vars_required", names=", ".join(required)))
    sleepy = [name for name in working if name not in once and _no_restart(services[name])]
    if sleepy:
        out["tips"].append(t("stacks.no_restart", services=", ".join(sleepy)))
    out["problems"], out["tips"] = list(dict.fromkeys(out["problems"])), list(dict.fromkeys(out["tips"]))


def _no_restart(svc: dict[str, Any]) -> bool:
    """Tylko brak wpisu: `restart: "no"` to czyjaś decyzja."""
    return "restart" not in svc and "restart_policy" not in _dict(svc.get("deploy"))


def host_ports(report: dict[str, Any]) -> list[int]:
    """Porty hosta usług, które naprawdę wystartują."""
    return list(dict.fromkeys(p["host"] for s in report["services"] if s["on"] for p in s["ports"]))
