"""Narzędzia MCP do „agentic hostingu”: agent AI stawia, poprawia, diagnozuje i sprząta aplikacje sam.

Każde narzędzie korzysta z tych samych funkcji co panel (walidacja specyfikacji, zapis zaszyfrowany, wdrożenie
w zadaniu, push stanu do bramki), więc agent nie ominie żadnej reguły, której nie ominąłby człowiek w kreatorze.
Typowa pętla agenta:

    deployra_plan_app → deployra_create_app → deployra_wait_job → deployra_diagnose_app → deployra_update_app …
"""

from __future__ import annotations

import asyncio
import io
import os
import socket
import tempfile
import time
import zipfile
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import httpx

from deployra_common.netstat import COMMAND as NETSTAT, parse_listening
from deployra_common.runtimes import RUNTIMES
from deployra_common.schemas import AppSpec, check_domain

from ..permissions import Permission
from .mcp_server import registry

if TYPE_CHECKING:
    from ..context import Panel

KINDS = ["image", "runtime", "compose", "git", "static"]
MAX_FILES = 200
MAX_FILE_BYTES = 2 * 1024 * 1024


# --- pomocnicze --------------------------------------------------------------------------------


def _app(panel: Panel, args: dict[str, Any]) -> dict[str, Any]:
    app = None
    if args.get("app_id"):
        app = panel.db.get("apps", int(args["app_id"]))
    elif args.get("slug"):
        app = panel.db.get("apps", str(args["slug"]), key="slug")
    if not app:
        raise ValueError("App not found — pass app_id or slug (see deployra_list_apps)")
    return app


def _paired(panel: Panel, node_id: int) -> dict[str, Any]:
    node = panel.node(int(node_id))
    if not node or node["status"] != "paired":
        raise ValueError(f"Node {node_id} is offline or not paired (see deployra_list_nodes)")
    return node


def _pool(node: dict[str, Any]) -> tuple[int, int]:
    pool = (node.get("info") or {}).get("port_pool") or [20000, 29999]
    return int(pool[0]), int(pool[1])


def _job_view(job: Any, tail: int = 80) -> dict[str, Any]:
    snap = job.snapshot()
    lines = list(job.lines)
    return {**{k: snap.get(k) for k in ("id", "kind", "title", "status", "error", "code", "result")},
            "log_tail": lines[-tail:], "log_lines": len(lines)}  # fmt: skip


def flow(spec: AppSpec, node_name: str, host_port: int | None, options: dict[str, Any], pool: tuple[int, int] | None = None) -> list[str]:
    """Droga ruchu od przeglądarki do procesu w kontenerze — ta sama, którą panel rysuje w kreatorze."""
    kind = spec.source.kind
    worker = spec.background or (kind == "runtime" and not spec.container_port)
    container = f"app-{spec.slug}"
    if kind == "runtime":
        what = RUNTIMES.get(spec.source.runtime or "").name if RUNTIMES.get(spec.source.runtime or "") else spec.source.runtime
    elif kind == "image":
        what = spec.source.image
    else:
        what = kind
    port_text = str(host_port) if host_port else (f"auto {pool[0]}-{pool[1]}" if pool else "auto")
    if worker:
        return [f"[container {container} · {what}] — background process, no port, no domain"]
    steps = []
    if spec.domains:
        scheme = "https" if options.get("https") else "http"
        steps.append(f"[browser] {scheme}://{', '.join(spec.domains)}")
        steps.append("[Deployra gateway · nginx" + (" · Let's Encrypt" if options.get("https") else "") + "]")
    else:
        steps.append("[no domain — reachable only by node IP:port]")
    if kind == "static":
        return [" → ".join([*steps, f"[node {node_name} · static nginx]"])]
    steps.append(f"[node {node_name} :{port_text}]")
    steps.append(f"[container {container} · {what} :{spec.container_port or '?'}]")
    out = [" → ".join(steps)]
    if spec.volumes:
        out.append("volumes: " + ", ".join(f"{v.source} → {v.target}" for v in spec.volumes))
    return out


def _form(args: dict[str, Any], kind: str) -> dict[str, Any]:
    """Argumenty narzędzia → słownik w kształcie formularza kreatora (spec_from_form waliduje dokładnie jak w panelu)."""
    form: dict[str, Any] = {"kind": kind, "endpoint": args.get("endpoint") or "local"}
    if args.get("git_url") and kind == "runtime":  # środowisko z plikami z repozytorium
        form.update(kind="git", git_mode="runtime")
    for key in ("image", "runtime", "compose", "expose_service", "git_url", "git_branch", "dockerfile", "build_context",
                "git_static_dir", "start_command", "install_command", "health_path"):  # fmt: skip
        if args.get(key) not in (None, ""):
            form[key] = str(args[key])
    if args.get("command"):
        form["command"] = args["command"] if isinstance(args["command"], str) else " ".join(args["command"])
    if args.get("container_port"):
        form["container_port"] = str(int(args["container_port"]))
    elif kind == "runtime" and args.get("runtime") in RUNTIMES and RUNTIMES[args["runtime"]].port:
        form["container_port"] = str(RUNTIMES[args["runtime"]].port)
    if args.get("host_port"):
        form["host_port"] = str(int(args["host_port"]))
    if args.get("memory_mb"):
        form["memory_mb"] = str(int(args["memory_mb"]))
    elif kind == "runtime" and args.get("runtime") in RUNTIMES:
        form["memory_mb"] = str(RUNTIMES[args["runtime"]].memory_mb)
    if args.get("cpus"):
        form["cpus"] = str(float(args["cpus"]))
    form["domains"] = "\n".join(args.get("domains") or [])
    env = args.get("env") or {}
    form["env"] = "\n".join(f"{k}={v}" for k, v in env.items())
    form["volumes"] = "\n".join(args.get("volumes") or [])
    for flag, default in (("https", True), ("force_ssl", True), ("dns", False), ("zero_downtime", False), ("background", False)):
        if args.get(flag, default):
            form[flag] = "1"
    return form


def _warnings(spec: AppSpec, node: dict[str, Any], host_port: int | None) -> list[str]:
    """Typowe pułapki, zanim cokolwiek stanie — m.in. pomylony port w kontenerze z portem publicznym."""
    out = []
    lo, hi = _pool(node)
    cport = spec.container_port
    if cport and lo <= cport <= hi and spec.source.kind in ("image", "git"):
        out.append(f"container_port {cport} lies in the node's public port pool ({lo}-{hi}). It is the port the app listens on "
                   f"INSIDE the container (nginx/apache: 80). If {cport} is the public port, pass it as host_port instead.")  # fmt: skip
    if host_port and host_port < 1024:
        out.append(f"host_port {host_port} is a privileged/system port on the node; on shared-IP VPS providers (e.g. mikr.us) "
                   "port 80/443 belongs to the provider. Prefer a forwarded high port.")  # fmt: skip
    from . import node_limits

    if lost := node_limits.ignored(node, spec.memory_mb, spec.cpus):
        out.append(f"this node cannot enforce: {lost} (provider restriction). The app will run without that limit.")
    if spec.domains and not cport and spec.source.kind != "static":
        out.append("domains are set but there is no container_port — nothing can serve the domain.")
    if spec.source.kind == "image" and spec.source.image and ":" not in spec.source.image.rsplit("/", 1)[-1]:
        out.append(f"image {spec.source.image} has no tag — ':latest' will be used; pin a version for reproducible deploys.")
    return out


# --- planowanie i tworzenie ---------------------------------------------------------------------


COMMON_PROPS: dict[str, Any] = {
    "kind": {"type": "string", "enum": KINDS, "description": "image = Docker image, runtime = files + language runtime "
             "(see deployra_list_runtimes), compose = docker-compose.yml, git = build Dockerfile from repo, static = static files. "
             "A repo without a Dockerfile: kind=runtime plus git_url (build_context = folder inside the repo)"},
    "name": {"type": "string", "description": "Display name; slug is derived from it unless given"},
    "slug": {"type": "string", "description": "Optional slug (a-z0-9-), container becomes app-<slug>"},
    "node_id": {"type": "integer", "description": "Target node (see deployra_list_nodes)"},
    "image": {"type": "string", "description": "kind=image: e.g. nginx:1.27-alpine"},
    "runtime": {"type": "string", "description": "kind=runtime: runtime id, e.g. php, node-web, python-fastapi"},
    "compose": {"type": "string", "description": "kind=compose: full docker-compose.yml"},
    "expose_service": {"type": "string", "description": "kind=compose: service exposed under the domain"},
    "git_url": {"type": "string"}, "git_branch": {"type": "string"},
    "command": {"type": "string", "description": "kind=image: override CMD"},
    "start_command": {"type": "string"}, "install_command": {"type": "string"},
    "container_port": {"type": "integer", "description": "Port the app listens on INSIDE the container (nginx/apache: 80). "
                       "Defaults to the runtime's port. NOT the public port."},
    "background": {"type": "boolean", "description": "kind=image/compose: bot or worker, no port and no domain"},
    "host_port": {"type": "integer", "description": "Public port on the node. Omit for automatic (node pool, e.g. 20000-29999). "
                  "Set it when the provider forwards only specific ports (e.g. mikr.us 20001)."},
    "domains": {"type": "array", "items": {"type": "string"}},
    "env": {"type": "object", "additionalProperties": {"type": "string"}},
    "volumes": {"type": "array", "items": {"type": "string"}, "description": "source:target[:ro]"},
    "memory_mb": {"type": "integer"}, "cpus": {"type": "number"},
    "https": {"type": "boolean", "default": True}, "force_ssl": {"type": "boolean", "default": True},
    "dns": {"type": "boolean", "default": False, "description": "Create Cloudflare DNS record (needs token in settings)"},
    "health_path": {"type": "string"},
}  # fmt: skip


def _build(panel: Panel, args: dict[str, Any]) -> tuple[AppSpec, dict[str, Any], dict[str, Any], str]:
    from ..routes.apps import slugify, spec_from_form

    kind = str(args.get("kind") or "image")
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}")
    if kind == "runtime" and args.get("runtime") not in RUNTIMES:
        raise ValueError(f"Unknown runtime {args.get('runtime')!r}; available: {', '.join(RUNTIMES)}")
    name = str(args.get("name") or args.get("slug") or "").strip()[:60]
    if not name:
        raise ValueError("name is required")
    node = _paired(panel, int(args.get("node_id") or 0))
    spec, options = spec_from_form(_form(args, kind), slugify(str(args.get("slug") or name)))
    return spec, options, node, name


@registry.register(
    name="deployra_list_runtimes",
    description="List 'from files' runtimes (PHP+Apache, Node, Python/Flask/FastAPI/Django, Go, Rust, Java, .NET, Bun, Deno, Ruby, "
                "shell) with default port, memory and start command. Use with deployra_create_app kind=runtime.",
    input_schema={"type": "object", "properties": {}, "required": []},
)
async def _list_runtimes(panel: Panel, user: dict[str, Any], args: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"id": r.id, "name": r.name, "group": r.group, "port": r.port, "worker": r.worker, "memory_mb": r.memory_mb,
             "start": r.start, "install": r.install or None, "files_mount": r.mount, "live_reload": r.live,
             "requires": r.requires or None, "port_env": list(r.port_env)} for r in RUNTIMES.values()]  # fmt: skip


@registry.register(
    name="deployra_plan_app",
    description="Dry run: validate an app definition exactly like the creation wizard and return the traffic flow diagram "
                "(browser → gateway → node:port → container:port) plus warnings about common mistakes. Creates nothing.",
    input_schema={"type": "object", "properties": COMMON_PROPS, "required": ["kind", "name", "node_id"]},
)
async def _plan_app(panel: Panel, user: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    spec, options, node, name = _build(panel, args)
    taken = panel.db.get("apps", spec.slug, key="slug")
    warnings = _warnings(spec, node, spec.host_port)
    if taken:
        warnings.insert(0, f"slug {spec.slug} is already used by app #{taken['id']} — pass another slug or update that app")
    for site in panel.db.all("sites"):
        if set(site.get("domains") or []) & set(spec.domains):
            warnings.append(f"domain(s) {sorted(set(site['domains']) & set(spec.domains))} already routed by proxy host #{site['id']}")
    return {"valid": not taken, "slug": spec.slug, "spec": spec.model_dump(mode="json", exclude={"env"}),
            "env_keys": sorted(spec.env), "options": options, "flow": flow(spec, node["name"], spec.host_port, options, _pool(node)),
            "warnings": warnings}  # fmt: skip


@registry.register(
    name="deployra_create_app",
    description="Create and deploy a new app (Docker image, runtime from files, compose, git or static) with domain, HTTPS, "
                "env and limits — the same as the panel wizard. Returns app_id and job_id; follow with deployra_wait_job "
                "and deployra_diagnose_app. For runtime apps upload code with deployra_write_app_files.",
    input_schema={"type": "object", "properties": {**COMMON_PROPS, "deploy": {"type": "boolean", "default": True}},
                  "required": ["kind", "name", "node_id"]},  # fmt: skip
    permission=Permission.ALLOW_DEPLOYMENT,
)
async def _create_app(panel: Panel, user: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    out = create_app(panel, user, args)
    panel.notify(f"MCP ({user.get('email')}): created app {out['slug']} on {(panel.node(int(args['node_id'])) or {}).get('name')}")
    return out


def create_app(panel: Panel, user: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    """Wspólne dla MCP i `/api/v1`. Wołać z pętli zdarzeń, bo od razu startuje wdrożenie."""
    from ..routes.apps import host_problems, start_deploy
    from . import deploy

    from ..permissions import has

    spec, options, node, name = _build(panel, args)

    if host_problems(spec) and not has(user, Permission.ALLOW_DOCKER_HOST):
        raise ValueError("This definition needs host access (system paths, docker.sock, host network) — missing permission")
    app_id = deploy.create_app_row(panel, name, node["id"], spec, options)
    out: dict[str, Any] = {"app_id": app_id, "slug": spec.slug, "flow": flow(spec, node["name"], spec.host_port, options, _pool(node)),
                           "warnings": _warnings(spec, node, spec.host_port)}  # fmt: skip
    if args.get("deploy", True):
        job = start_deploy(panel, panel.db.get("apps", app_id))
        out.update(job_id=job.id, next="deployra_wait_job(job_id) → deployra_diagnose_app(app_id)")
    return out


UPDATE_PROPS: dict[str, Any] = {
    "app_id": {"type": "integer"}, "slug": {"type": "string"},
    "name": {"type": "string"}, "image": {"type": "string"}, "command": {"type": "string"},
    "start_command": {"type": "string"}, "install_command": {"type": "string"},
    "compose": {"type": "string", "description": "kind=compose: the whole new docker-compose.yml"}, "git_branch": {"type": "string"},
    "container_port": {"type": "integer", "description": "Port inside the container (0 = background process without a port)"},
    "host_port": {"type": "integer", "description": "Public port on the node; 0 = back to automatic"},
    "domains": {"type": "array", "items": {"type": "string"}},
    "env_set": {"type": "object", "additionalProperties": {"type": "string"}, "description": "Variables to add/overwrite"},
    "env_unset": {"type": "array", "items": {"type": "string"}},
    "volumes": {"type": "array", "items": {"type": "string"}, "description": "Replace volumes: source:target[:ro]"},
    "memory_mb": {"type": "integer"}, "cpus": {"type": "number"}, "health_path": {"type": "string"},
    "zero_downtime": {"type": "boolean"}, "https": {"type": "boolean"}, "force_ssl": {"type": "boolean"},
    "redeploy": {"type": "boolean", "default": True, "description": "Apply now (new container). false = only save"},
}  # fmt: skip


@registry.register(
    name="deployra_update_app",
    description="Change an app's settings (ports, domains, env, image, limits, commands, volumes) and redeploy. Only the "
                "fields you pass change. Use it to fix wrong ports, e.g. container_port=80 host_port=20001.",
    input_schema={"type": "object", "properties": UPDATE_PROPS, "required": []},
    permission=Permission.ALLOW_DEPLOYMENT_MODIFICATIONS,
)
async def _update_app(panel: Panel, user: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    return update_app(panel, user, args)


def update_app(panel: Panel, user: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    """Wspólne dla MCP i `/api/v1`. Wołać z pętli zdarzeń."""
    from ..routes.apps import host_problems, start_deploy
    from ..permissions import has
    from . import deploy

    app = _app(panel, args)
    spec, options = deploy.load(panel, app)
    data = spec.model_dump(mode="json")
    src = dict(data["source"])
    changed: list[str] = []
    for key in ("image", "start_command", "install_command", "compose", "git_branch"):
        if args.get(key) is not None:
            src[key] = args[key] or None
            changed.append(key)
    if args.get("command") is not None:
        import shlex

        src["command"] = shlex.split(args["command"]) if args["command"] else None
        changed.append("command")
    data["source"] = src
    if args.get("container_port") is not None:
        data["container_port"] = int(args["container_port"]) or None
        data["background"] = not data["container_port"]  # 0 = bot albo proces w tle
        changed.append("container_port")
    if args.get("host_port") is not None:
        data["host_port"] = int(args["host_port"]) or None
        changed.append("host_port")
    if args.get("domains") is not None:
        data["domains"] = [check_domain(d.strip().lower()) for d in args["domains"] if d.strip()]
        changed.append("domains")
    if args.get("env_set") or args.get("env_unset"):
        env = {**data.get("env", {}), **{str(k): str(v) for k, v in (args.get("env_set") or {}).items()}}
        for key in args.get("env_unset") or []:
            env.pop(key, None)
        data["env"] = env
        changed.append("env")
    if args.get("volumes") is not None:
        from ..routes.apps import _volumes

        data["volumes"] = [v.model_dump() for v in _volumes("\n".join(args["volumes"]))]
        changed.append("volumes")
    for key, cast in (("memory_mb", int), ("cpus", float), ("health_path", str), ("zero_downtime", bool)):
        if args.get(key) is not None:
            data[key] = cast(args[key]) if args[key] != "" else None
            changed.append(key)
    for key in ("https", "force_ssl"):
        if args.get(key) is not None:
            options[key] = bool(args[key])
            changed.append(key)
    if not changed and not args.get("name"):
        raise ValueError("Nothing to change — pass at least one field")
    new = AppSpec.model_validate(data)
    if host_problems(new) != host_problems(spec) and not has(user, Permission.ALLOW_DOCKER_HOST):
        raise ValueError("The change needs host access (system paths, docker.sock, host network) — missing permission")
    panel.db.update("apps", app["id"], name=str(args.get("name") or app["name"])[:60], spec=deploy.store(panel, new, options),
                    domains=new.domains, **deploy.strategy_columns(new))  # fmt: skip
    node = panel.node(app["node_id"]) or {"name": "?"}
    out: dict[str, Any] = {"app_id": app["id"], "changed": changed, "flow": flow(new, node["name"], new.host_port or app.get("host_port"), options),
                           "warnings": _warnings(new, node, new.host_port) if node.get("id") else []}  # fmt: skip
    if args.get("redeploy", True):
        job = start_deploy(panel, panel.db.get("apps", app["id"]))
        out["job_id"] = job.id
    return out


@registry.register(
    name="deployra_delete_app",
    description="Remove an app: its container(s) and proxy host. Data directory/volumes stay unless delete_data=true. "
                "Requires confirm=true (irreversible).",
    input_schema={"type": "object", "properties": {"app_id": {"type": "integer"}, "slug": {"type": "string"},
                  "delete_data": {"type": "boolean", "default": False}, "confirm": {"type": "boolean"}}, "required": ["confirm"]},  # fmt: skip
    permission=Permission.ALLOW_DEPLOYMENT_DELETE,
)
async def _delete_app(panel: Panel, user: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    from ..i18n import t
    from . import deploy

    if args.get("confirm") is not True:
        raise ValueError("Refusing: pass confirm=true after the user agreed to delete the app")
    app = _app(panel, args)
    delete_data = bool(args.get("delete_data"))
    job = panel.jobs.start("remove", t("jobs.title_remove", name=app["slug"]), lambda job: deploy.remove(panel, job, app["id"], delete_data))
    return {"app_id": app["id"], "slug": app["slug"], "job_id": job.id, "delete_data": delete_data}


# --- zadania -------------------------------------------------------------------------------------


@registry.register(
    name="deployra_get_job",
    description="Get a panel job (deploy, certificate, removal…) with status and the tail of its log.",
    input_schema={"type": "object", "properties": {"job_id": {"type": "string"}, "tail": {"type": "integer", "default": 80}},
                  "required": ["job_id"]},  # fmt: skip
)
async def _get_job(panel: Panel, user: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    job = panel.jobs.get(str(args["job_id"]))
    if not job:
        raise ValueError("Job not found (jobs are kept in memory — it may be gone after a panel restart)")
    return _job_view(job, min(int(args.get("tail") or 80), 400))


@registry.register(
    name="deployra_wait_job",
    description="Wait until a job finishes (or timeout, max 300 s) and return its status and log tail. Use after create/update/deploy.",
    input_schema={"type": "object", "properties": {"job_id": {"type": "string"}, "timeout": {"type": "integer", "default": 180},
                  "tail": {"type": "integer", "default": 60}}, "required": ["job_id"]},  # fmt: skip
)
async def _wait_job(panel: Panel, user: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    job = panel.jobs.get(str(args["job_id"]))
    if not job:
        raise ValueError("Job not found")
    deadline = time.monotonic() + max(1, min(int(args.get("timeout") or 180), 300))
    while job.status in ("queued", "running") and time.monotonic() < deadline:
        await asyncio.sleep(1.0)
    return {**_job_view(job, min(int(args.get("tail") or 60), 400)), "finished": job.status not in ("queued", "running")}


# --- pliki, polecenia, zasoby -------------------------------------------------------------------


async def _app_container(panel: Panel, app: dict[str, Any]) -> tuple[Any, str, str, dict[str, Any]]:
    """(klient węzła, endpoint, id kontenera, opis) — kontener aplikacji, ten sam, który widzi panel."""
    from ..routes.docker import _p
    from . import deploy
    from .uptime import app_containers

    node = _paired(panel, app["node_id"])
    spec, _ = deploy.load(panel, app)
    client = panel.node_client(node)
    items = await client.get(_p("/api/containers", spec.endpoint or "local"))
    mine = app_containers(items if isinstance(items, list) else [], app)
    if not mine:
        raise ValueError(f"No container for app {app['slug']} on {node['name']} — deploy it first")
    main = next((c for c in mine if c.get("state") == "running"), mine[0])
    return client, spec.endpoint or "local", main["id"], main


@registry.register(
    name="deployra_write_app_files",
    description="Write source files of a runtime app (PHP, Node, Python…) into its files directory, then optionally redeploy. "
                "files = {relative_path: text}. replace_all=true uploads them as the full new file set (like a ZIP upload).",
    input_schema={"type": "object", "properties": {
        "app_id": {"type": "integer"}, "slug": {"type": "string"},
        "files": {"type": "object", "additionalProperties": {"type": "string"}},
        "replace_all": {"type": "boolean", "default": False},
        "redeploy": {"type": "boolean", "description": "Default: true for runtimes without live reload, false for PHP"},
    }, "required": ["files"]},  # fmt: skip
    permission=Permission.ALLOW_CONTAINER_FILES_WRITE,
)
async def _write_app_files(panel: Panel, user: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    from ..routes.apps import start_deploy
    from ..routes.docker import _p
    from . import deploy

    app = _app(panel, args)
    spec, _ = deploy.load(panel, app)
    if spec.source.kind not in ("runtime", "static"):
        raise ValueError("Only runtime and static apps keep their files in Deployra — for image apps use a volume + "
                         "deployra_write_container_file")  # fmt: skip
    files: dict[str, str] = args.get("files") or {}
    if not files or len(files) > MAX_FILES:
        raise ValueError(f"Pass 1–{MAX_FILES} files")
    clean: dict[str, bytes] = {}
    for path, body in files.items():
        rel = str(path).replace("\\", "/").lstrip("/")
        if not rel or any(part in ("", "..") for part in rel.split("/")):
            raise ValueError(f"Bad path {path!r} — use a relative path without '..'")
        data = str(body).encode()
        if len(data) > MAX_FILE_BYTES:
            raise ValueError(f"{rel} is larger than {MAX_FILE_BYTES // 1024 // 1024} MB")
        clean[rel] = data
    node = _paired(panel, app["node_id"])
    runtime = RUNTIMES.get(spec.source.runtime or "")
    written: list[str] = []
    if args.get("replace_all") or spec.source.kind == "static":
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for rel, data in clean.items():
                zf.writestr(rel, data)
        fd, tmp = tempfile.mkstemp(suffix=".zip", dir=panel.config.data_dir / "uploads")
        with os.fdopen(fd, "wb") as fh:
            fh.write(buf.getvalue())
        try:
            await panel.node_client(node).upload_file(f"/api/apps/{app['slug']}/upload", tmp)
        finally:
            os.unlink(tmp)
        written = list(clean)
    else:
        client, ep, cid, _ = await _app_container(panel, app)
        base = (runtime.mount if runtime else "/app").rstrip("/")
        for rel, data in clean.items():
            await client.post(_p(f"/api/containers/{cid}/files/write", ep), json={"path": f"{base}/{rel}", "content": data.decode()})
            written.append(rel)
    redeploy = args.get("redeploy")
    if redeploy is None:
        redeploy = spec.source.kind == "runtime" and not (runtime and runtime.live)
    out: dict[str, Any] = {"app_id": app["id"], "written": written}
    if redeploy:
        out["job_id"] = start_deploy(panel, app).id
    return out


@registry.register(
    name="deployra_exec",
    description="Run a one-off command in an app's container (e.g. 'php artisan migrate', 'npm run seed', 'ls -la'). "
                "No TTY; returns exit code and output (64 KB tail).",
    input_schema={"type": "object", "properties": {"app_id": {"type": "integer"}, "slug": {"type": "string"},
                  "command": {"type": "string", "description": "Shell command (run with sh -c)"},
                  "timeout": {"type": "integer", "default": 60}}, "required": ["command"]},  # fmt: skip
    permission=Permission.ALLOW_CONTAINER_TERMINAL,
)
async def _exec(panel: Panel, user: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    from ..routes.docker import _p

    app = _app(panel, args)
    client, ep, cid, info = await _app_container(panel, app)
    timeout = max(1, min(int(args.get("timeout") or 60), 600))
    res = await client.post(_p(f"/api/containers/{cid}/exec/run", ep), json={"cmd": ["sh", "-c", str(args["command"])], "timeout": timeout},
                            timeout=timeout + 15)  # fmt: skip
    return {"container": info.get("name"), **(res or {})}


@registry.register(
    name="deployra_app_usage",
    description="Current CPU %, memory and restarts of an app (from the last minute's sample) plus its memory limit.",
    input_schema={"type": "object", "properties": {"app_id": {"type": "integer"}, "slug": {"type": "string"}}, "required": []},
)
async def _app_usage(panel: Panel, user: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    from . import resources

    app = _app(panel, args)
    usage = resources.app_usage(app) or {}
    mb = 1024 * 1024
    return {"app_id": app["id"], "cpu_percent": usage.get("cpu"), "memory_mb": round(usage["mem"] / mb, 1) if usage.get("mem") else None,
            "limit_mb": round(usage["limit"] / mb) if usage.get("limit") else None, "restarts": usage.get("restarts"),
            "oom_at": usage.get("oom_at")}  # fmt: skip


# --- diagnoza ------------------------------------------------------------------------------------


async def _probe(domain: str) -> dict[str, Any]:
    out: dict[str, Any] = {"domain": domain}
    try:
        infos = await asyncio.to_thread(socket.getaddrinfo, domain, 80, proto=socket.IPPROTO_TCP)
        out["ips"] = sorted({i[4][0] for i in infos})
    except OSError as exc:
        out["dns_error"] = str(exc)
        return out
    async with httpx.AsyncClient(timeout=8, follow_redirects=False, verify=False) as client:  # noqa: S501 — diagnoza, nie dane
        for scheme in ("https", "http"):
            try:
                r = await client.get(f"{scheme}://{domain}/", headers={"User-Agent": "deployra-diagnose"})
                out[scheme] = {"status": r.status_code, "server": r.headers.get("server"), "location": r.headers.get("location")}
            except httpx.HTTPError as exc:
                out[scheme] = {"error": type(exc).__name__ + (f": {exc}" if str(exc) else "")}
    return out


@registry.register(
    name="deployra_diagnose_app",
    description="Find out why an app doesn't work: container state and restarts, published port vs settings, which ports the "
                "process REALLY listens on inside the container, proxy host target, DNS and HTTP check of each domain "
                "(redirects to foreign hosts, 502/504), last deploy error. Returns findings with concrete fixes.",
    input_schema={"type": "object", "properties": {"app_id": {"type": "integer"}, "slug": {"type": "string"}}, "required": []},
    permission=Permission.ALLOW_SEEKING_CONTAINER,
)
async def _diagnose_app(panel: Panel, user: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    from ..routes.docker import _p
    from . import deploy

    app = _app(panel, args)
    spec, options = deploy.load(panel, app)
    node = panel.node(app["node_id"]) or {}
    findings: list[dict[str, str]] = []

    def add(level: str, message: str, fix: str = "") -> None:
        findings.append({"level": level, "message": message, **({"fix": fix} if fix else {})})

    host_port = app.get("host_port")
    facts: dict[str, Any] = {"app": app["slug"], "status": app["status"], "node": node.get("name"), "kind": spec.source.kind,
                             "container_port": spec.container_port, "host_port": host_port, "domains": spec.domains}  # fmt: skip
    if app.get("last_error"):
        add("error", f"Last deploy failed: {app['last_error'][:500]}")
    if node.get("status") != "paired":
        add("error", f"Node {node.get('name')} is not paired/online")
    elif spec.source.kind != "static":
        try:
            client, ep, cid, info = await _app_container(panel, app)
            facts["container"] = {k: info.get(k) for k in ("name", "state", "status", "image", "ports")}
            if info.get("state") != "running":
                add("error", f"Container {info.get('name')} is {info.get('state')} ({info.get('status')})",
                    "Check deployra_get_app_logs; fix the start command or env and redeploy")  # fmt: skip
            mapped = [p for p in info.get("ports") or [] if p.get("host")]
            facts["published"] = [f"{p['host']}->{p['container']}" for p in mapped]
            real = next((p for p in mapped if p.get("host") == host_port), None)
            if spec.container_port and host_port and not real:
                add("error", f"Node port {host_port} is not published by the container (published: {facts['published'] or 'none'})",
                    "Redeploy the app (deployra_deploy_app)")  # fmt: skip
            if info.get("state") == "running" and spec.container_port:
                res = await client.post(_p(f"/api/containers/{cid}/exec/run", ep), json={"cmd": NETSTAT, "timeout": 10})
                listening = parse_listening(str((res or {}).get("output") or "")) if "local_address" in str((res or {}).get("output")) else None
                if listening is not None:
                    facts["listening_inside"] = sorted(listening)
                    target = real["container"] if real else spec.container_port
                    if listening.get(target):
                        add("ok", f"Process listens on {target} inside the container")
                    elif target in listening:
                        add("error", f"Process listens on {target} only on 127.0.0.1 — unreachable from outside the container",
                            "Make the app bind 0.0.0.0")  # fmt: skip
                    else:
                        public = sorted(p for p, any_addr in listening.items() if any_addr)
                        add("error", f"Traffic goes to container port {target}, but the process listens on {public or 'nothing'}",
                            f"deployra_update_app container_port={public[0]}" if public else "Check logs — the app may still be starting")  # fmt: skip
        except Exception as exc:  # noqa: BLE001 — diagnoza ma zwrócić co się da
            add("warn", f"Could not inspect the container: {exc}")
    from . import node_ingress

    if node_ingress.enabled(node):
        facts["node_ingress_port"] = node["ingress_port"]
        if not node_ingress.app_route(panel, app):
            add("warn", f"Node {node.get('name')} uses one-port ingress, but this app is not routed through it (needs domains and a "
                        "container port; compose/LXC apps are not supported)")  # fmt: skip
    elif host_port and host_port < 1024:
        add("warn", f"App is published on node port {host_port}. On shared-IP VPS providers (mikr.us, some NAT VPS) ports 80/443 "
                    "belong to the provider, so the gateway reaches the provider's page instead of your app.",
            "deployra_update_app host_port=<forwarded port, e.g. 20001>")  # fmt: skip
    sites = [s for s in panel.db.all("sites") if s.get("app_id") == app["id"] or set(s.get("domains") or []) & set(spec.domains)]
    facts["proxy_hosts"] = [{"id": s["id"], "domains": s["domains"], "target": s.get("target"), "enabled": s.get("enabled")} for s in sites]
    for s in sites:
        tg = s.get("target") if isinstance(s.get("target"), dict) else {}
        if not s.get("enabled"):
            add("warn", f"Proxy host #{s['id']} is disabled")
        if tg.get("type") == "node" and (tg.get("node_id") != app["node_id"] or (host_port and tg.get("port") != host_port)):
            add("error", f"Proxy host #{s['id']} points to node {tg.get('node_id')}:{tg.get('port')}, app runs on node "
                         f"{app['node_id']}:{host_port}", "Redeploy the app — the panel re-points its proxy host")  # fmt: skip
    if spec.domains and not sites:
        add("error", "Domains are set but no proxy host routes them", "Redeploy the app or create one with deployra_create_proxy_host")
    probes = await asyncio.gather(*(_probe(d) for d in spec.domains[:5]))
    facts["domains_check"] = probes
    for p in probes:
        if p.get("dns_error"):
            add("error", f"{p['domain']} does not resolve ({p['dns_error']})", "Add an A/AAAA record pointing at the gateway")
            continue
        for scheme in ("https", "http"):
            r = p.get(scheme) or {}
            loc = r.get("location") or ""
            host = (urlsplit(loc).hostname or "").lower() if loc.startswith("http") else ""
            if host and host not in spec.domains and not host.endswith("." + p["domain"]):
                add("error", f"{scheme}://{p['domain']} redirects to a foreign host {host}",
                    "Something before the app answers (provider page on node port 80, wrong DNS target or a stale proxy host). "
                    "Use a forwarded node port and check the DNS record.")  # fmt: skip
                break
            if r.get("status") in (502, 503, 504):
                add("error", f"{scheme}://{p['domain']} → {r['status']} from {r.get('server')}: the gateway can't reach the app",
                    "Check node port reachability from the gateway and the container port")  # fmt: skip
                break
            if r.get("status") and r["status"] < 400 and not host:
                add("ok", f"{scheme}://{p['domain']} answers {r['status']}")
                break
    if not any(f["level"] in ("error", "warn") for f in findings):
        add("ok", "No problems found")
    return {"facts": facts, "findings": findings, "flow": flow(spec, node.get("name") or "?", host_port, options)}


# --- proxy ---------------------------------------------------------------------------------------


def _target(args: dict[str, Any]) -> dict[str, Any]:
    from deployra_common.schemas import Upstream

    if args.get("node_id"):
        port = int(args.get("port") or 0)
        scheme = str(args.get("scheme") or "http")
        Upstream(scheme=scheme, host="127.0.0.1", port=port, path=str(args.get("path") or ""))
        return {"type": "node", "node_id": int(args["node_id"]), "port": port, "scheme": scheme, "path": str(args.get("path") or "")}
    raw = str(args.get("target") or "").strip()
    if not raw:
        raise ValueError("Pass node_id + port, or target like http://10.0.0.5:8080")
    parts = urlsplit(raw if "://" in raw else f"http://{raw}")
    up = Upstream(scheme=parts.scheme or "http", host=parts.hostname or "", port=parts.port or (443 if parts.scheme == "https" else 80),
                  path=parts.path.rstrip("/"))  # fmt: skip
    return {"type": "address", "host": up.host, "port": up.port, "scheme": up.scheme, "path": up.path or "", "via_node": None}


PROXY_PROPS: dict[str, Any] = {
    "domains": {"type": "array", "items": {"type": "string"}},
    "node_id": {"type": "integer", "description": "Route to a Deployra node (with port)"},
    "port": {"type": "integer"}, "scheme": {"type": "string", "enum": ["http", "https"], "default": "http"},
    "path": {"type": "string"},
    "target": {"type": "string", "description": "Or any address, e.g. http://192.168.1.10:8123"},
    "https": {"type": "boolean", "default": True, "description": "Issue a Let's Encrypt certificate (or reuse a covering one)"},
    "ssl_forced": {"type": "boolean", "default": True}, "websockets": {"type": "boolean", "default": True},
    "max_body_mb": {"type": "integer", "default": 100},
}  # fmt: skip


async def save_proxy(panel: Panel, site_id: int | None, args: dict[str, Any]) -> dict[str, Any]:
    """Zapis proxy hosta jak w formularzu: walidacja domen, konflikt domen, cel, certyfikat, push z wycofaniem."""
    from ..routes.proxy import save_and_push
    from . import certs as certs_svc
    from . import proxy_state

    old = panel.db.get("sites", site_id) if site_id else None
    values: dict[str, Any] = {}
    if args.get("domains") is not None or not old:
        domains = [check_domain(str(d).strip().lower()) for d in args.get("domains") or [] if str(d).strip()]
        if not domains:
            raise ValueError("At least one domain is required")
        for other in panel.db.all("sites"):
            if other["id"] != site_id and set(other["domains"]) & set(domains):
                raise ValueError(f"Domain {sorted(set(other['domains']) & set(domains))} is already used by proxy host #{other['id']}")
        values["domains"] = domains
    if args.get("node_id") or args.get("target") or not old:
        values["target"] = _target(args)
    elif any(args.get(k) is not None for k in ("port", "scheme", "path")):  # sam port/schemat — reszta celu zostaje
        current = dict(old.get("target") or {})
        merged = {**current, **{k: args[k] for k in ("port", "scheme", "path") if args.get(k) is not None}}
        values["target"] = _target(merged if merged.get("type") == "node" else
                                   {"target": f"{merged.get('scheme', 'http')}://{merged.get('host')}:{merged.get('port')}{merged.get('path') or ''}"})  # fmt: skip
    if not old:
        values.update(kind="proxy", enabled=1, http2=1, block_exploits=1, locations=[], ingress="public", advanced="")
    for flag, default in (("ssl_forced", True), ("websockets", True)):
        if args.get(flag) is not None or not old:
            values[flag] = int(bool(args.get(flag, default)))
    if args.get("max_body_mb") is not None or not old:
        values["max_body_mb"] = max(0, min(int(args.get("max_body_mb") or 100), 100_000))
    new_cert = None
    if args.get("https", not old) and not (old and old.get("cert_id")):
        domains = values.get("domains") or old["domains"]
        existing = certs_svc.find_covering(panel, domains)
        if existing and not existing.get("staging"):
            values["cert_id"] = existing["id"]
        else:
            new_cert = certs_svc.create(panel, domains)
            values["cert_id"] = new_cert
    site_id, result = await save_and_push(panel, "sites", site_id, values)
    message, level = proxy_state.push_message(result)
    out: dict[str, Any] = {"site_id": site_id, "gateway": message, "level": level, "site": {k: panel.db.get("sites", site_id).get(k)
                           for k in ("domains", "target", "ssl_forced", "enabled", "cert_id")}}  # fmt: skip
    if new_cert:
        from ..i18n import t

        job = panel.jobs.start("cert", t("jobs.title_cert", name=", ".join(values.get("domains") or [])),
                               lambda job: certs_svc.issue(panel, job, new_cert))  # fmt: skip
        out["cert_job_id"] = job.id
    return out


@registry.register(
    name="deployra_update_proxy_host",
    description="Change a proxy host: domains, target (node_id+port or address), HTTPS, websockets, body limit. Validated and "
                "rolled back if the gateway's nginx rejects it.",
    input_schema={"type": "object", "properties": {"site_id": {"type": "integer"}, **PROXY_PROPS}, "required": ["site_id"]},
    permission=Permission.ALLOW_PROXY,
)
async def _update_proxy_host(panel: Panel, user: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    site_id = int(args["site_id"])
    if not panel.db.get("sites", site_id):
        raise ValueError("Proxy host not found (see deployra_list_proxy_hosts)")
    return await save_proxy(panel, site_id, args)


@registry.register(
    name="deployra_delete_proxy_host",
    description="Delete a proxy host (domain stops being routed). Requires confirm=true.",
    input_schema={"type": "object", "properties": {"site_id": {"type": "integer"}, "confirm": {"type": "boolean"}},
                  "required": ["site_id", "confirm"]},  # fmt: skip
    permission=Permission.ALLOW_PROXY,
)
async def _delete_proxy_host(panel: Panel, user: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    from . import proxy_state

    if args.get("confirm") is not True:
        raise ValueError("Refusing: pass confirm=true after the user agreed")
    site = panel.db.get("sites", int(args["site_id"]))
    if not site:
        raise ValueError("Proxy host not found")
    if site.get("app_id"):
        raise ValueError(f"This proxy host belongs to app #{site['app_id']} — change the app's domains instead")
    panel.db.delete("sites", site["id"])
    result = await proxy_state.push(panel)
    return {"deleted": site["id"], "domains": site["domains"], "gateway": proxy_state.push_message(result)[0]}


# --- węzły ---------------------------------------------------------------------------------------


@registry.register(
    name="deployra_node_ingress",
    description="One-port ingress for a node with few/no forwarded ports (mikr.us, NAT, LXC, home internet): an nginx on the "
                "node listens on ONE port the provider forwards and routes by domain to every app container on that node, so "
                "apps need no forwarded ports of their own. The gateway sends all app domains of the node to node:port with a "
                "secret header (direct hits on the port get 403). port=null turns it off.",
    input_schema={"type": "object", "properties": {"node_id": {"type": "integer"},
                                                   "port": {"type": ["integer", "null"], "description": "Forwarded port, e.g. 20200"}},
                  "required": ["node_id", "port"]},  # fmt: skip
    permission=Permission.ALLOW_MODIFY_DOCKERS,
)
async def _node_ingress(panel: Panel, user: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    from . import node_ingress

    node = panel.node(int(args["node_id"]))
    if not node:
        raise ValueError("Node not found")
    if args.get("port") is None:
        return {"node": node["name"], "ingress": None, **await node_ingress.disable(panel, node)}
    res = await node_ingress.enable(panel, node, int(args["port"]))
    return {"node": node["name"], "ingress_port": res["port"], "apps_routed": res["routes"], "gateway": res["gateway"],
            "routes": node_ingress.routes_for(panel, node["id"])}  # fmt: skip
