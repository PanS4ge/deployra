"""Dokumentacja `/api/v1` z jednego źródła: tras (`routes/api.py`, `routes/api_manage.py`) i tekstów `apidoc.*`.

Z tego samego opisu powstaje `openapi.json`, strona w panelu (Ustawienia → API → Dokumentacja) i pliki `docs/api.md`
oraz `docs/api.pl.md` (`python scripts/api_docs.py`). Nowa trasa bez grupy, przykładu albo tekstu nie przejdzie testu.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi.openapi.utils import get_openapi

from .. import i18n
from ..i18n import catalog, t

BASE = "https://panel.example.com"

GROUPS: dict[str, tuple[str, ...]] = {
    "general": ("about", "list_jobs", "get_job", "prometheus"),
    "apps": ("list_apps", "get_app", "create_app", "update_app", "delete_app", "deploy_app", "start_app", "stop_app", "restart_app", "app_logs", "app_usage"),
    "env": ("get_env", "update_env", "replace_env"),
    "versions": ("list_versions", "restore_version", "unpin_version"),
    "hours": ("get_hours", "set_hours", "remove_hours"),
    "backups": ("list_backups", "run_backup", "restore_backup"),
    "projects": ("list_projects", "get_project", "create_project", "update_project", "delete_project", "start_project", "stop_project", "restart_project"),
    "stacks": ("list_stacks", "get_stack", "save_stack", "update_stack", "start_stack", "stop_stack", "restart_stack", "stack_logs", "delete_stack"),
    "nodes": ("list_nodes", "get_node"),
    "proxy": ("list_proxy_hosts", "create_proxy_host", "update_proxy_host", "delete_proxy_host"),
}  # fmt: skip
PATH_NAMES = {"ref": "app"}  # w kodzie `ref`, bo `app` jest już wierszem z bazy

_JOB = {"job": "3f9c2a7be1d04c58", "status": "running", "error": None, "url": "/api/v1/jobs/3f9c2a7be1d04c58"}
_APP = {"id": 12, "slug": "blog", "name": "Blog", "kind": "image", "status": "running", "domains": ["blog.example.com"], "node": "node-1", "project": "Shop",
        "last_deploy_at": "2026-12-30T18:04:11+00:00", "last_error": None, "last_job": "3f9c2a7be1d04c58"}  # fmt: skip
_USAGE = {"cpu": 1.4, "mem": 73400320, "containers": 1}
_HOURS = {"on": True, "zone": "Europe/Warsaw", "windows": [{"days": [0, 1, 2, 3, 4], "from": "08:00", "to": "18:00"}]}
_PROJECT = {"id": 3, "name": "Shop", "color": "violet", "note": "", "apps": ["blog", "shop"], "stacks": [{"node": "node-1", "ep": "local", "name": "monitoring"}], "databases": ["shop-db"]}
_HOST = {"id": 7, "domains": ["app.example.com"], "node": "node-1", "port": 20005, "target": None, "https": True, "ssl_forced": True, "enabled": True, "app": None}

BODIES: dict[str, dict[str, Any]] = {
    "create_app": {"name": "Blog", "kind": "image", "node": "node-1", "image": "ghost:5-alpine", "container_port": 2368, "domains": ["blog.example.com"], "env": {"NODE_ENV": "production"}, "memory_mb": 512},
    "update_app": {"image": "ghost:5.90-alpine", "memory_mb": 768},
    "update_env": {"set": {"LOG_LEVEL": "info"}, "unset": ["DEBUG"]},
    "replace_env": {"env": {"NODE_ENV": "production", "LOG_LEVEL": "info"}, "deploy": False},
    "restore_version": {"with_settings": False},
    "set_hours": {"zone": "Europe/Warsaw", "windows": _HOURS["windows"]},
    "restore_backup": {"name": "vol-4-20261230-030000.tar.gz.enc"},
    "create_project": {"name": "Shop", "color": "violet"},
    "update_project": {"note": "Online shop"},
    "save_stack": {"compose": "services:\n  web:\n    image: nginx:alpine\n    ports: ['20080:80']\n", "env": {"TZ": "Europe/Warsaw"}, "note": "nginx alpine"},
    "create_proxy_host": {"domains": ["app.example.com"], "node": "node-1", "port": 20005},
    "update_proxy_host": {"port": 20006},
}  # fmt: skip
QUERIES = {"deploy_app": "wait=30", "app_logs": "tail=50", "get_job": "wait=30", "stack_logs": "tail=50&service=web"}
ANSWERS: dict[str, Any] = {
    "about": {"token": "GitHub Actions", "scopes": ["deploy", "read"], "apps": ["blog"], "project": None},
    "list_jobs": {"jobs": [{"id": _JOB["job"], "kind": "deploy", "title": "Deploy blog", "status": "ok", "done": True, "error": None, "created": 1798653851.2, "finished": 1798653874.9}]},
    "get_job": {"id": _JOB["job"], "kind": "deploy", "title": "Deploy blog", "status": "ok", "done": True, "error": None, "created": 1798653851.2, "finished": 1798653874.9, "log": ["…"]},
    "prometheus": "# TYPE deployra_app_running gauge\ndeployra_app_running{app=\"blog\",node=\"node-1\"} 1\n",
    "list_apps": {"apps": [_APP]},
    "get_app": {**_APP, "config": {"image": "ghost:5-alpine", "runtime": None, "git": None, "container_port": 2368, "host_port": 20003, "volumes": ["blog-content:/var/lib/ghost/content"],
                "memory_mb": 512, "cpus": None, "health_path": None, "zero_downtime": False, "https": True, "force_ssl": True, "env_keys": ["NODE_ENV"], "pinned": False}, "hours": None, "usage": _USAGE},
    "create_app": {"app": {**_APP, "status": "deploying"}, "warnings": [], **_JOB},
    "update_app": {"app": _APP, **_JOB},
    "app_logs": {"app": "blog", "tail": 50, "lines": ["…"]},
    "app_usage": {"app": "blog", "usage": _USAGE},
    "start_app": {"app": "blog", "action": "start", "status": "running"},
    "stop_app": {"app": "blog", "action": "stop", "status": "stopped"},
    "restart_app": {"app": "blog", "action": "restart", "status": "running"},
    "get_env": {"app": "blog", "env": {"NODE_ENV": "production"}},
    "update_env": {"app": _APP, **_JOB},
    "replace_env": {"app": _APP, "job": None},
    "list_versions": {"app": "blog", "pinned": False, "versions": [{"id": 41, "at": 1798653874.9, "current": True, "title": "ghost:5-alpine", "ref": "9f2c1b7a04de", "exact": True, "changes": []}]},
    "get_hours": {"app": "blog", "hours": _HOURS, "next": "Stops today at 18:00"},
    "set_hours": {"app": "blog", "hours": _HOURS, "next": "Stops today at 18:00"},
    "remove_hours": {"app": "blog", "hours": None, "next": None},
    "list_backups": {"app": "blog", "schedule": {"cron": "0 3 * * *", "retention": 7, "enabled": 1, "last_status": "ok", "last_run_at": 1798599600.0},
                     "backups": [{"name": "vol-4-20261230-030000.tar.gz.enc", "size": 10485760, "stamp": "20261230-030000"}], "error": None},
    "list_projects": {"projects": [_PROJECT]}, "get_project": _PROJECT, "create_project": {**_PROJECT, "apps": [], "stacks": [], "databases": []},
    "update_project": {**_PROJECT, "note": "Online shop"}, "delete_project": {"deleted": "Shop"},
    "list_stacks": {"stacks": [{"node": "node-1", "ep": "local", "name": "monitoring", "project": "Shop"}]},
    "get_stack": {"node": "node-1", "ep": "local", "name": "monitoring", "project": "Shop", "git": False, "services": [{"name": "web", "image": "nginx:alpine", "running": 1}]},
    "stack_logs": {"stack": "monitoring", "lines": [{"at": "2026-12-30T18:04:11.120Z", "service": "web", "line": "…"}]},
    "list_nodes": {"nodes": [{"id": 1, "name": "node-1", "status": "paired", "version": "6.0.0"}]},
    "get_node": {"id": 1, "name": "node-1", "status": "paired", "version": "6.0.0", "port_pool": [20000, 29999], "apps": ["blog"],
                 "usage": {"cpu": 7.5, "ram": 41.0, "swap": 0, "disk": 38.2, "ram_used": 1717986918, "ram_total": 4190109696, "disk_used": 20401094656, "disk_total": 53417607168, "load": [0.2, 0.3, 0.2]}},
    "list_proxy_hosts": {"hosts": [_HOST]}, "create_proxy_host": {"host": _HOST, "gateway": "OK", **_JOB},
    "update_proxy_host": {"host": {**_HOST, "port": 20006}, "gateway": "OK", "job": None}, "delete_proxy_host": {"deleted": ["app.example.com"], "gateway": "OK"},
}  # fmt: skip


def text(key: str) -> str:
    """Tekst, który może nie istnieć (dopisek do trasy, osobny opis pola)."""
    found = catalog.raw(key)
    return "" if found == key else found


def _scope(route: Any) -> str | None:
    return next((dep.call.scope for dep in route.dependant.dependencies if hasattr(dep.call, "scope")), None)


def _routes() -> dict[str, Any]:
    from ..routes.api_manage import router

    return {route.name: route for route in router.routes if getattr(route, "include_in_schema", False)}


def schema(base_url: str = BASE) -> dict[str, Any]:
    """OpenAPI 3.1 w bieżącym języku."""
    routes = _routes()
    raw = get_openapi(title="Deployra API", version="1", description=t("apidoc.intro"), routes=list(routes.values()), separate_input_output_schemas=False)
    group = {name: key for key, names in GROUPS.items() for name in names}
    paths: dict[str, Any] = {}
    for name, route in routes.items():
        method = next(iter(route.methods)).lower()
        operation = raw["paths"][route.path][method]
        scope = _scope(route)
        params = [{"name": PATH_NAMES.get(p["name"], p["name"]), "in": p["in"], "required": p["required"], "description": _param(p["name"]),
                   "schema": _plain(p["schema"])} for p in operation.get("parameters", [])]  # fmt: skip
        answer = ANSWERS.get(name, _JOB)
        media = "text/plain" if isinstance(answer, str) else "application/json"
        out = {"operationId": name, "tags": [t(f"apidoc.g.{group[name]}")], "summary": t(f"apidoc.op.{name}"), "description": text(f"apidoc.more.{name}"), "x-scope": scope,
               "parameters": params, "responses": {"200": {"description": "OK", "content": {media: {"example": answer}}}, "default": {"description": t("apidoc.error"), "content": {"application/json": {"example": {"error": "…"}}}}}}  # fmt: skip
        if body := operation.get("requestBody"):
            body["content"]["application/json"]["example"] = BODIES[name]
            out["requestBody"] = body
        path = route.path
        for old, new in PATH_NAMES.items():
            path = path.replace(f"{{{old}}}", f"{{{new}}}")
        paths.setdefault(path, {})[method] = {k: v for k, v in out.items() if v not in ("", [])}
    models = {name: _model(name, model) for name, model in raw.get("components", {}).get("schemas", {}).items() if not name.startswith(("HTTPValidation", "ValidationError"))}
    return {"openapi": raw["openapi"], "info": raw["info"], "servers": [{"url": base_url}], "security": [{"token": []}],
            "tags": [{"name": t(f"apidoc.g.{key}")} for key in GROUPS], "paths": paths,
            "components": {"securitySchemes": {"token": {"type": "http", "scheme": "bearer", "description": t("apidoc.auth")}}, "schemas": models}}  # fmt: skip


def _param(name: str) -> str:
    return t(f"apidoc.p.{name}")


def _plain(spec: dict[str, Any]) -> dict[str, Any]:
    return {k: _plain(v) if isinstance(v, dict) and k == "items" else v for k, v in spec.items() if k != "title"}


def _model(name: str, model: dict[str, Any]) -> dict[str, Any]:
    fields = {key: {**_plain(spec), "description": field(name, key)} for key, spec in model.get("properties", {}).items()}
    return {**{k: v for k, v in model.items() if k != "title"}, "properties": fields}


def field(model: str, name: str) -> str:
    return text(f"apidoc.f.{model}_{name}") or t(f"apidoc.f.{name}")


# --- strona i pliki markdown -----------------------------------------------------------------------------------


def _kind(spec: dict[str, Any]) -> str:
    if options := spec.get("anyOf"):
        return " | ".join(dict.fromkeys(_kind(o) for o in options if o.get("type") != "null"))
    if "$ref" in spec:
        return "object"
    if "enum" in spec:
        return " | ".join(f'"{value}"' for value in spec["enum"])
    kind = spec.get("type", "object")
    return f"{_kind(spec['items'])}[]" if kind == "array" and spec.get("items") else kind


def _default(spec: dict[str, Any]) -> str:
    """Wartość domyślna, o ile coś mówi: puste, zero i `false` tylko zaśmiecałyby opis."""
    return json.dumps(spec["default"]) if spec.get("default") else ""


def _fields(doc: dict[str, Any], ref: str) -> list[dict[str, Any]]:
    model = doc["components"]["schemas"][ref.rpartition("/")[2]]
    out = []
    for name, spec in model["properties"].items():
        out.append({"name": name, "type": _kind(spec), "required": name in model.get("required", []), "about": spec["description"],
                    "default": _default(spec)})  # fmt: skip
        inner = spec.get("items", {}).get("$ref")
        out += [{**row, "name": f"{name}[].{row['name']}"} for row in _fields(doc, inner)] if inner else []
    return out


def curl(base_url: str, method: str, path: str, name: str) -> str:
    samples = {"app": "blog", "job_id": _JOB["job"], "version_id": "41", "project": "3", "node": "node-1", "name": "monitoring", "host_id": "7"}
    url = f"{base_url}{path.format(**samples)}"
    if query := QUERIES.get(name):
        url += f"?{query}"
    lines = [f"curl{'' if method == 'GET' else f' -X {method}'} -H \"Authorization: Bearer $TOKEN\""]
    if name in BODIES:
        body = json.dumps(BODIES[name], ensure_ascii=False).replace("'", "'\\''")
        lines += ['-H "Content-Type: application/json"', f"-d '{body}'"]
    return " \\\n  ".join([*lines, f'"{url}"' if "?" in url else url])


def groups(base_url: str = BASE) -> list[dict[str, Any]]:
    """Opis ułożony do wyświetlenia: grupy, a w nich trasy z parametrami, polami i przykładami."""
    doc = schema(base_url)
    found = {spec["operationId"]: (method.upper(), path, spec) for path, methods in doc["paths"].items() for method, spec in methods.items()}
    out = []
    for key, names in GROUPS.items():
        routes = []
        for name in names:
            method, path, spec = found[name]
            body = spec.get("requestBody", {}).get("content", {}).get("application/json", {}).get("schema", {})
            ref = body.get("$ref") or next((o["$ref"] for o in body.get("anyOf", []) if "$ref" in o), None)
            answer = ANSWERS.get(name, _JOB)
            routes.append({"name": name, "method": method, "path": path, "scope": spec.get("x-scope"), "summary": spec["summary"], "more": spec.get("description", ""),
                           "params": [{"name": p["name"], "in": p["in"], "type": _kind(p["schema"]), "about": p["description"],
                                       "default": _default(p["schema"])} for p in spec.get("parameters", [])],
                           "fields": _fields(doc, ref) if ref else [], "curl": curl(base_url, method, path, name),
                           "answer": answer if isinstance(answer, str) else json.dumps(answer, indent=2, ensure_ascii=False)})  # fmt: skip
        out.append({"key": key, "title": t(f"apidoc.g.{key}"), "routes": routes})
    return out


def _cell(value: str) -> str:
    return value.replace("|", "\\|").replace("\n", " ")


def markdown(lang: str) -> str:
    """Cały plik `docs/api*.md`. Adres panelu jest przykładowy."""
    from .tokens import SCOPES

    token = i18n.current.set(lang)
    try:
        lines = [f"# {t('apidoc.title')}", "", t("apidoc.generated"), "", t("apidoc.intro"), "", f"## {t('apidoc.start')}", "", t("apidoc.auth"), "",
                 "```bash", f"export TOKEN=dpl_api_…\ncurl -H \"Authorization: Bearer $TOKEN\" {BASE}/api/v1", "```", "",
                 *(f"- {t(f'apidoc.rule.{n}')}" for n in range(1, 7)), "", f"## {t('apidoc.scopes')}", "", f"| {t('apidoc.scope')} | {t('apidoc.about')} |", "|---|---|",
                 *(f"| `{s}` ({t(f'api.scope.{s}')}) | {_cell(t(f'apidoc.s.{s}'))} |" for s in SCOPES), "", f"## {t('apidoc.errors')}", "", t("apidoc.errors_intro"), "", "| | |", "|---|---|",
                 *(f"| `{code}` | {_cell(t(f'apidoc.e.{code}'))} |" for code in ERRORS)]  # fmt: skip
        for group in groups():
            lines += ["", f"## {group['title']}"]
            for route in group["routes"]:
                scope = f" · {t('apidoc.scope').lower()}: `{route['scope']}`" if route["scope"] else ""
                lines += ["", f"### {route['summary']}", "", f"`{route['method']} {route['path']}`{scope}"]
                if route["more"]:
                    lines += ["", route["more"]]
                rows = [(p["name"], p["type"], p["about"], p["default"], p["in"] == "path") for p in route["params"]]
                rows += [(f["name"], f["type"], f["about"], f["default"], f["required"]) for f in route["fields"]]
                if rows:
                    lines += ["", f"| {t('apidoc.field')} | {t('apidoc.type')} | {t('apidoc.about')} |", "|---|---|---|"]
                    lines += [f"| `{name}`{' \\*' if must else ''} | {_cell(kind)} | {_cell(about)}{f' ({t('apidoc.default')}: `{default}`)' if default else ''} |" for name, kind, about, default, must in rows]
                lines += ["", "```bash", route["curl"], "```", "", "```json" if not route["answer"].startswith("#") else "```text", route["answer"].rstrip(), "```"]
        return "\n".join(lines) + "\n"
    finally:
        i18n.current.reset(token)


ERRORS = (400, 401, 403, 404, 409, 422, 502, 504)
FILES = {"en": "api.md", "pl": "api.pl.md"}
