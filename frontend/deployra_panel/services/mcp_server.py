"""Serwer Model Context Protocol (MCP 2024-11-05) dla Deployry.

Umożliwia agentom AI (Claude Desktop, Cursor, Antigravity, Cline, Windsurf itp.)
bezpieczne zarządzanie węzłami, aplikacjami, kontenerami, proxy i kopiami zapasowymi.
Zero bloatu, natywna obsługa JSON-RPC 2.0 bez ciężkich zależności.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Callable, Coroutine

from .. import __version__
from ..permissions import Permission, has

if TYPE_CHECKING:
    from ..context import Panel

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "deployra-mcp", "version": __version__}


INSTRUCTIONS = (
    "Deployra hosts apps on the user's own servers (nodes) behind a gateway with HTTPS. Agentic hosting loop: "
    "deployra_list_nodes → deployra_plan_app (dry run + traffic diagram + warnings) → deployra_create_app → "
    "deployra_wait_job → deployra_diagnose_app; fix with deployra_update_app and repeat. For code you write yourself use "
    "kind=runtime (deployra_list_runtimes) and push files with deployra_write_app_files. Ports: container_port = where the "
    "app listens INSIDE the container (nginx/apache 80); host_port = public port on the node (omit = automatic; set it when "
    "the provider forwards only specific ports, e.g. mikr.us 20001). Ask the user before deleting anything (confirm=true)."
)


class ToolDef:
    def __init__(
        self,
        name: str,
        description: str,
        input_schema: dict[str, Any],
        handler: Callable[[Panel, dict[str, Any], dict[str, Any]], Coroutine[Any, Any, Any]],
        permission: Permission | None = None,
    ) -> None:
        self.name = name
        self.description = description
        self.input_schema = input_schema
        self.handler = handler
        self.permission = permission

    def to_mcp(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema,
        }


class McpRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, ToolDef] = {}

    def register(
        self,
        name: str,
        description: str,
        input_schema: dict[str, Any],
        permission: Permission | None = None,
    ):
        def decorator(fn: Callable[[Panel, dict[str, Any], dict[str, Any]], Coroutine[Any, Any, Any]]):
            self._tools[name] = ToolDef(name, description, input_schema, fn, permission)
            return fn

        return decorator

    def add(self, name: str, description: str, input_schema: dict[str, Any], handler: Any, permission: Permission | None = None) -> None:
        """Narzędzie pluginu. Nie może zastąpić istniejącego, bo AI wywołałaby coś innego, niż czyta w opisie."""
        if name in self._tools:
            raise ValueError(f"narzędzie {name!r} już istnieje")
        self._tools[name] = ToolDef(name, description, input_schema, handler, permission)

    def drop(self, name: str) -> None:
        self._tools.pop(name, None)

    def list_tools(self, user: dict[str, Any]) -> list[dict[str, Any]]:
        result = []
        for tool in self._tools.values():
            if tool.permission and not has(user, tool.permission):
                continue
            result.append(tool.to_mcp())
        return result

    async def call_tool(self, panel: Panel, user: dict[str, Any], name: str, args: dict[str, Any]) -> dict[str, Any]:
        tool = self._tools.get(name)
        if not tool:
            return {
                "content": [{"type": "text", "text": f"Tool '{name}' not found."}],
                "isError": True,
            }
        if tool.permission and not has(user, tool.permission):
            return {
                "content": [{"type": "text", "text": f"Permission denied: missing {tool.permission.name}."}],
                "isError": True,
            }
        try:
            raw_result = await tool.handler(panel, user, args)
            if isinstance(raw_result, (dict, list)):
                text = json.dumps(raw_result, indent=2, ensure_ascii=False)
            else:
                text = str(raw_result)
            return {
                "content": [{"type": "text", "text": text}],
                "isError": False,
            }
        except Exception as exc:
            return {
                "content": [{"type": "text", "text": f"Error executing '{name}': {exc}"}],
                "isError": True,
            }


registry = McpRegistry()


def _as_json_obj(val: Any, default: Any = None) -> Any:
    if val is None:
        return default
    if isinstance(val, (dict, list)):
        return val
    if isinstance(val, str):
        try:
            return json.loads(val)
        except Exception:
            return default
    return default


# --- Definicje narzędzi (Tools) ---


@registry.register(
    name="deployra_system_status",
    description="Get overall Deployra health, connected nodes, deployed apps, active jobs, and system alerts.",
    input_schema={"type": "object", "properties": {}, "required": []},
)
async def _system_status(panel: Panel, user: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    nodes = panel.db.fetchall("SELECT id, name, status, transport, tunnel_ip FROM nodes")
    apps = panel.db.fetchall("SELECT id, name, slug, status FROM apps")
    alerts = panel.db.fetchall("SELECT id, rule, target_kind, target_name, message FROM alerts WHERE ignored_at IS NULL")
    active_jobs = [j.snapshot() for j in panel.jobs.list() if not j.done]
    return {
        "deployra_version": __version__,
        "nodes": {
            "total": len(nodes),
            "paired": sum(1 for n in nodes if n["status"] == "paired"),
            "items": nodes,
        },
        "apps": {
            "total": len(apps),
            "running": sum(1 for a in apps if a["status"] == "running"),
            "stopped": sum(1 for a in apps if a["status"] == "stopped"),
            "error": sum(1 for a in apps if a["status"] == "error"),
        },
        "active_jobs_count": len(active_jobs),
        "active_alerts_count": len(alerts),
        "alerts": alerts[:5],
    }


@registry.register(
    name="deployra_list_nodes",
    description="List all servers/nodes connected to Deployra with their IP, transport, pairing status, and vitals summary.",
    input_schema={"type": "object", "properties": {}, "required": []},
)
async def _list_nodes(panel: Panel, user: dict[str, Any], args: dict[str, Any]) -> list[dict[str, Any]]:
    nodes = panel.db.fetchall("SELECT id, name, transport, tunnel_ip, status, created_at, paired_at, info FROM nodes ORDER BY id")
    items = []
    for n in nodes:
        info = _as_json_obj(n.get("info"), {})
        items.append({
            "id": n["id"],
            "name": n["name"],
            "status": n["status"],
            "transport": n["transport"],
            "tunnel_ip": n["tunnel_ip"],
            "paired_at": n["paired_at"],
            "vitals": info.get("vitals", {}),
            "docker_version": info.get("docker", {}).get("version"),
        })
    return items


@registry.register(
    name="deployra_get_node",
    description="Get detailed information about a specific node: CPU, RAM, disk usage, containers count, open ports, and Proxmox details.",
    input_schema={
        "type": "object",
        "properties": {
            "node_id": {"type": "integer", "description": "The ID of the node"},
        },
        "required": ["node_id"],
    },
)
async def _get_node(panel: Panel, user: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    node_id = int(args["node_id"])
    node = panel.node(node_id)
    if not node:
        raise ValueError(f"Node {node_id} not found")

    client = panel.node_client(node)
    details: dict[str, Any] = {
        "id": node["id"],
        "name": node["name"],
        "status": node["status"],
        "transport": node["transport"],
        "tunnel_ip": node["tunnel_ip"],
        "lan_subnets": node.get("lan_subnets"),
    }
    if node["status"] == "paired":
        try:
            vitals = await client.get("/api/vitals")
            details["vitals"] = vitals
        except Exception as e:
            details["vitals_error"] = str(e)
        try:
            ports = await client.get("/api/system/ports")
            details["ports"] = ports
        except Exception:
            pass
        try:
            pve = await client.get("/api/system/proxmox")
            details["proxmox"] = pve
        except Exception:
            pass
    return details


@registry.register(
    name="deployra_list_apps",
    description="List all applications deployed via Deployra, including slug, status, domains, node, and ports.",
    input_schema={"type": "object", "properties": {}, "required": []},
)
async def _list_apps(panel: Panel, user: dict[str, Any], args: dict[str, Any]) -> list[dict[str, Any]]:
    rows = panel.db.fetchall(
        "SELECT a.id, a.name, a.slug, a.status, a.domains, a.node_id, a.host_port, a.last_deploy_at, "
        "n.name AS node_name FROM apps a LEFT JOIN nodes n ON n.id = a.node_id ORDER BY a.name"
    )
    result = []
    for r in rows:
        domains = _as_json_obj(r.get("domains"), [])
        result.append({
            "id": r["id"],
            "name": r["name"],
            "slug": r["slug"],
            "status": r["status"],
            "node_id": r["node_id"],
            "node_name": r["node_name"],
            "domains": domains,
            "host_port": r["host_port"],
            "last_deploy_at": r["last_deploy_at"],
        })
    return result


@registry.register(
    name="deployra_get_app",
    description="Get complete configuration and status of an application by ID or slug.",
    input_schema={
        "type": "object",
        "properties": {
            "app_id": {"type": "integer", "description": "The ID of the application"},
            "slug": {"type": "string", "description": "The slug of the application (if app_id not provided)"},
        },
    },
)
async def _get_app(panel: Panel, user: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    from . import deploy

    app = None
    if args.get("app_id"):
        app = panel.db.get("apps", int(args["app_id"]))
    elif args.get("slug"):
        app = panel.db.get("apps", str(args["slug"]), key="slug")
    if not app:
        raise ValueError("App not found")

    spec, options = deploy.load(panel, app)
    node = panel.node(app["node_id"])
    return {
        "id": app["id"],
        "name": app["name"],
        "slug": app["slug"],
        "status": app["status"],
        "node_id": app["node_id"],
        "node_name": node["name"] if node else None,
        "domains": spec.domains,
        "source_kind": spec.source.kind,
        "image": spec.source.image,
        "runtime": spec.source.runtime,
        "container_port": spec.container_port,
        "host_port": app.get("host_port"),
        "memory_mb": spec.memory_mb,
        "cpus": spec.cpus,
        "volumes": [{"source": v.source, "target": v.target} for v in spec.volumes],
        "options": options,
        "last_deploy_at": app.get("last_deploy_at"),
        "last_error": app.get("last_error"),
    }


@registry.register(
    name="deployra_deploy_app",
    description="Trigger a deployment or redeployment for an application.",
    input_schema={
        "type": "object",
        "properties": {
            "app_id": {"type": "integer", "description": "The application ID to redeploy"},
        },
        "required": ["app_id"],
    },
    permission=Permission.ALLOW_DEPLOYMENT,
)
async def _deploy_app(panel: Panel, user: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    from ..routes.apps import start_deploy

    app = panel.db.get("apps", int(args["app_id"]))
    if not app:
        raise ValueError(f"App {args['app_id']} not found")
    job = start_deploy(panel, app)
    panel.db.update("apps", app["id"], last_job=job.id)
    return {"status": "started", "job_id": job.id, "title": job.title}


@registry.register(
    name="deployra_app_action",
    description="Perform container lifecycle actions on an app: start, stop, restart, pause, unpause, kill.",
    input_schema={
        "type": "object",
        "properties": {
            "app_id": {"type": "integer", "description": "The application ID"},
            "action": {
                "type": "string",
                "enum": ["start", "stop", "restart", "pause", "unpause", "kill"],
                "description": "Lifecycle action to perform",
            },
        },
        "required": ["app_id", "action"],
    },
    permission=Permission.ALLOW_MODIFY_DOCKERS,
)
async def _app_action(panel: Panel, user: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    from . import deploy
    from ..routes.docker import _p
    from .uptime import app_containers

    app = panel.db.get("apps", int(args["app_id"]))
    if not app:
        raise ValueError("App not found")
    action = args["action"]
    node = panel.node(app["node_id"])
    if not node or node["status"] != "paired":
        raise ValueError("Node is offline or not paired")

    spec, _ = deploy.load(panel, app)
    ep = spec.endpoint or "local"
    client = panel.node_client(node)

    items = await client.get(_p("/api/containers", ep))
    mine = app_containers(items, app)
    target_ids = [c["id"] for c in mine] if mine else [f"app-{app['slug']}"]
    for cid in target_ids:
        await client.post(_p(f"/api/containers/{cid}/action/{action}", ep))

    new_state = "running" if action in ("start", "unpause", "restart") else ("paused" if action == "pause" else "stopped")
    from . import sleep

    await sleep.container_action(panel, app, action)
    panel.db.update("apps", app["id"], status=new_state)
    return {"app": app["slug"], "action": action, "status": new_state}


@registry.register(
    name="deployra_get_app_logs",
    description="Fetch recent console logs from an application container.",
    input_schema={
        "type": "object",
        "properties": {
            "app_id": {"type": "integer", "description": "The application ID"},
            "tail": {"type": "integer", "description": "Number of log lines to retrieve (default: 100)", "default": 100},
        },
        "required": ["app_id"],
    },
)
async def _get_app_logs(panel: Panel, user: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    from ..routes.docker import _p

    app = panel.db.get("apps", int(args["app_id"]))
    if not app:
        raise ValueError("App not found")
    node = panel.node(app["node_id"])
    if not node or node["status"] != "paired":
        raise ValueError("Node is offline")

    from .mcp_hosting import _app_container

    tail = min(int(args.get("tail") or 100), 500)
    client, ep, cid, _ = await _app_container(panel, app)
    logs_res = await client.get(_p(f"/api/containers/{cid}/logs", ep), params={"tail": tail})
    return {"app": app["slug"], "tail": tail, "lines": logs_res.get("lines", [])}


@registry.register(
    name="deployra_list_containers",
    description="List all Docker containers running on a specific node with their state, image, ports, and detected profile.",
    input_schema={
        "type": "object",
        "properties": {
            "node_id": {"type": "integer", "description": "The node ID to query"},
            "endpoint": {"type": "string", "description": "Docker endpoint (default: 'local')", "default": "local"},
        },
        "required": ["node_id"],
    },
)
async def _list_containers(panel: Panel, user: dict[str, Any], args: dict[str, Any]) -> list[dict[str, Any]]:
    from deployra_common.container_profiles import detect_profile
    from ..routes.docker import _p

    node_id = int(args["node_id"])
    node = panel.node(node_id)
    if not node or node["status"] != "paired":
        raise ValueError("Node is not available")

    ep = args.get("endpoint") or "local"
    client = panel.node_client(node)
    containers = await client.get(_p("/api/containers", ep))
    for c in containers:
        prof = detect_profile(c.get("image", ""), ports=c.get("ports"))
        c["profile"] = {
            "kind": prof.kind,
            "title": prof.title,
            "can_dump": prof.can_dump,
        }
    return containers


@registry.register(
    name="deployra_container_action",
    description="Execute container lifecycle actions (start, stop, restart, pause, unpause, kill) on a node.",
    input_schema={
        "type": "object",
        "properties": {
            "node_id": {"type": "integer", "description": "Node ID"},
            "container_id": {"type": "string", "description": "Container ID or name"},
            "action": {
                "type": "string",
                "enum": ["start", "stop", "restart", "pause", "unpause", "kill"],
                "description": "Action to execute",
            },
            "endpoint": {"type": "string", "description": "Docker endpoint (default 'local')", "default": "local"},
        },
        "required": ["node_id", "container_id", "action"],
    },
    permission=Permission.ALLOW_MODIFY_DOCKERS,
)
async def _container_action(panel: Panel, user: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    from ..routes.docker import _p

    node = panel.node(int(args["node_id"]))
    if not node or node["status"] != "paired":
        raise ValueError("Node not found or offline")
    client = panel.node_client(node)
    ep = args.get("endpoint") or "local"
    cid = args["container_id"]
    action = args["action"]
    await client.post(_p(f"/api/containers/{cid}/action/{action}", ep))
    return {"node_id": node["id"], "container_id": cid, "action": action, "status": "ok"}


@registry.register(
    name="deployra_container_quick_action",
    description="Run database or server maintenance actions directly inside container (e.g. vacuum, db_size, optimize, bgsave, test_config, reload).",
    input_schema={
        "type": "object",
        "properties": {
            "node_id": {"type": "integer", "description": "Node ID"},
            "container_id": {"type": "string", "description": "Container ID or name"},
            "action_id": {"type": "string", "description": "Action ID (vacuum, db_size, optimize, bgsave, test_config, reload, etc.)"},
        },
        "required": ["node_id", "container_id", "action_id"],
    },
    permission=Permission.ALLOW_MODIFY_DOCKERS,
)
async def _container_quick_action(panel: Panel, user: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    node = panel.node(int(args["node_id"]))
    if not node or node["status"] != "paired":
        raise ValueError("Node not found or offline")
    client = panel.node_client(node)
    cid = args["container_id"]
    aid = args["action_id"]
    res = await client.post(f"/api/containers/{cid}/action/quick/{aid}")
    return res


@registry.register(
    name="deployra_list_container_files",
    description="List files and directories inside a container path.",
    input_schema={
        "type": "object",
        "properties": {
            "node_id": {"type": "integer", "description": "Node ID"},
            "container_id": {"type": "string", "description": "Container ID or name"},
            "path": {"type": "string", "description": "Directory path (default: '/')", "default": "/"},
            "endpoint": {"type": "string", "description": "Docker endpoint ('local' or 'ct-100')", "default": "local"},
        },
        "required": ["node_id", "container_id"],
    },
    permission=Permission.ALLOW_CONTAINER_FILES,
)
async def _list_container_files(panel: Panel, user: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    from ..routes.docker import _p

    node = panel.node(int(args["node_id"]))
    if not node or node["status"] != "paired":
        raise ValueError("Node offline")
    client = panel.node_client(node)
    cid = args["container_id"]
    path = args.get("path") or "/"
    ep = args.get("endpoint") or "local"
    return await client.get(_p(f"/api/containers/{cid}/files", ep), params={"path": path})


@registry.register(
    name="deployra_read_container_file",
    description="Read file contents from a container (text files).",
    input_schema={
        "type": "object",
        "properties": {
            "node_id": {"type": "integer", "description": "Node ID"},
            "container_id": {"type": "string", "description": "Container ID or name"},
            "path": {"type": "string", "description": "File path inside container"},
            "endpoint": {"type": "string", "description": "Docker endpoint ('local' or 'ct-100')", "default": "local"},
        },
        "required": ["node_id", "container_id", "path"],
    },
    permission=Permission.ALLOW_CONTAINER_FILES,
)
async def _read_container_file(panel: Panel, user: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    from ..routes.docker import _p

    node = panel.node(int(args["node_id"]))
    if not node or node["status"] != "paired":
        raise ValueError("Node offline")
    client = panel.node_client(node)
    cid = args["container_id"]
    path = args["path"]
    ep = args.get("endpoint") or "local"
    return await client.get(_p(f"/api/containers/{cid}/files/read", ep), params={"path": path})


@registry.register(
    name="deployra_write_container_file",
    description="Write or edit a file inside a container.",
    input_schema={
        "type": "object",
        "properties": {
            "node_id": {"type": "integer", "description": "Node ID"},
            "container_id": {"type": "string", "description": "Container ID or name"},
            "path": {"type": "string", "description": "File path inside container"},
            "content": {"type": "string", "description": "File text content"},
            "endpoint": {"type": "string", "description": "Docker endpoint ('local' or 'ct-100')", "default": "local"},
        },
        "required": ["node_id", "container_id", "path", "content"],
    },
    permission=Permission.ALLOW_CONTAINER_FILES_WRITE,
)
async def _write_container_file(panel: Panel, user: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    from ..routes.docker import _p

    node = panel.node(int(args["node_id"]))
    if not node or node["status"] != "paired":
        raise ValueError("Node offline")
    client = panel.node_client(node)
    cid = args["container_id"]
    path = args["path"]
    content = args["content"]
    ep = args.get("endpoint") or "local"
    return await client.post(_p(f"/api/containers/{cid}/files/write", ep), json={"path": path, "content": content})



@registry.register(
    name="deployra_dump_database",
    description="Trigger a native compressed SQL database dump (.sql.gz) for PostgreSQL, MySQL, MariaDB, or MongoDB. Can optionally upload directly to S3/SFTP backup storage.",
    input_schema={
        "type": "object",
        "properties": {
            "node_id": {"type": "integer", "description": "Node ID"},
            "container_id": {"type": "string", "description": "Container ID or name"},
            "save_to_backup_storage": {"type": "boolean", "description": "Whether to save the dump directly to configured backup storage", "default": False},
        },
        "required": ["node_id", "container_id"],
    },
    permission=Permission.ALLOW_MODIFY_DOCKERS,
)
async def _dump_database(panel: Panel, user: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    node = panel.node(int(args["node_id"]))
    if not node or node["status"] != "paired":
        raise ValueError("Node offline")

    client = panel.node_client(node)
    cid = args["container_id"]
    save_storage = bool(args.get("save_to_backup_storage"))

    if save_storage:
        from . import backup_storage, db_backups

        conf = panel.db.setting("backup_config")
        if not conf:
            raise ValueError("No backup storage configured in Settings -> Backup")

        key, size = await db_backups.store_dump(panel, client, f"/api/containers/{cid}/action/quick/dump_sql",
                                                lambda _: f"dumps/dump-{cid}-{time.strftime('%Y%m%d-%H%M%S')}.sql.gz", backup_storage.get_driver(panel, conf))  # fmt: skip
        return {"status": "saved_to_storage", "storage_type": conf.get("target") or "local", "filename": key, "size_bytes": size}
    else:
        # Check profile to verify can_dump
        prof = await client.get(f"/api/containers/{cid}/profile")
        return {
            "container": cid,
            "profile": prof,
            "dump_url": f"/nodes/{node['id']}/containers/{cid}/dump",
            "message": "Use GET /nodes/{node_id}/containers/{cid}/dump in browser to download .sql.gz or set save_to_backup_storage=True.",
        }


@registry.register(
    name="deployra_list_wireguard",
    description="WireGuard VPN servers run by Deployra and their clients: address, online state, last handshake, traffic, expiry. "
    "Read-only; never returns private or preshared keys.",
    input_schema={"type": "object", "properties": {"online": {"type": "boolean", "description": "Only clients that are online (true) or offline (false)"}}, "required": []},
    permission=Permission.ALLOW_MODIFY_DOCKERS,
)
async def _list_wireguard(panel: Panel, user: dict[str, Any], args: dict[str, Any]) -> list[dict[str, Any]]:
    from . import wireguard

    def stamp(ts: Any) -> str | None:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat(timespec="seconds") if ts else None

    gateways = {g["id"]: g for g in panel.gateways()}
    out = []
    for srv in wireguard.servers(panel):
        live = await wireguard.live_status(panel, srv)
        peers = {p["public_key"]: p for p in (live or {}).get("peers") or []}
        rows = []
        for c in wireguard.clients(panel, srv["id"]):
            peer = peers.get(c["public_key"]) or {}
            rows.append({"name": c["name"], "ip": c["ipv4"], "ipv6": c.get("ipv6"), "enabled": bool(c["enabled"]), "expired": wireguard.expired(c),
                         "expires_at": stamp(c.get("expires_at")), "online": bool(peer.get("online")) if live else None,
                         "last_handshake": stamp(peer.get("latest_handshake")), "endpoint": peer.get("endpoint"),
                         "received_bytes": peer.get("rx_bytes"), "sent_bytes": peer.get("tx_bytes"), "alert_when_offline": bool(c.get("watch"))})  # fmt: skip
        count = sum(1 for r in rows if r["online"])
        if args.get("online") is not None:
            rows = [r for r in rows if r["online"] is not None and r["online"] == bool(args["online"])]
        out.append({"id": srv["id"], "name": srv["name"], "status": srv["status"], "gateway": (gateways.get(srv["gateway_id"]) or {}).get("name"),
                    "endpoint": wireguard.endpoint(srv), "subnet": srv["ipv4_cidr"], "subnet_ipv6": srv.get("ipv6_cidr"),
                    "interface": srv["iface"], "interface_up": live.get("up") if live else None, "gateway_responding": live is not None,
                    "last_error": srv.get("last_error"), "clients_online": count if live else None, "clients": rows})  # fmt: skip
    return out


@registry.register(
    name="deployra_list_proxy_hosts",
    description="List all reverse proxy sites/domains configured in Deployra Gateway with their backend targets, SSL, and status.",
    input_schema={"type": "object", "properties": {}, "required": []},
)
async def _list_proxy_hosts(panel: Panel, user: dict[str, Any], args: dict[str, Any]) -> list[dict[str, Any]]:
    sites = panel.db.fetchall(
        "SELECT id, kind, domains, target, redirect, cert_id, ssl_forced, enabled, archived, app_id, source FROM sites ORDER BY id"
    )
    result = []
    for s in sites:
        domains = _as_json_obj(s.get("domains"), [])
        result.append({
            "id": s["id"],
            "domains": domains,
            "target": s["target"],
            "redirect": s["redirect"],
            "ssl_forced": bool(s["ssl_forced"]),
            "enabled": bool(s["enabled"]),
            "archived": bool(s.get("archived")),
            "app_id": s["app_id"],
            "source": s["source"],
        })
    return result


@registry.register(
    name="deployra_create_proxy_host",
    description="Create a reverse proxy host: domain(s) → a Deployra node port (node_id + port) or any address (target). "
                "Validates domains and conflicts, issues a Let's Encrypt certificate and rolls back if nginx rejects it.",
    input_schema={
        "type": "object",
        "properties": {
            "domains": {"type": "array", "items": {"type": "string"}, "description": "e.g. ['app.example.com']"},
            "node_id": {"type": "integer", "description": "Route to this node's port"},
            "port": {"type": "integer"},
            "scheme": {"type": "string", "enum": ["http", "https"], "default": "http"},
            "target": {"type": "string", "description": "Or any address, e.g. 'http://10.99.0.2:8080'"},
            "https": {"type": "boolean", "default": True},
            "ssl_forced": {"type": "boolean", "default": True},
            "websockets": {"type": "boolean", "default": True},
        },
        "required": ["domains"],
    },
    permission=Permission.ALLOW_PROXY,
)
async def _create_proxy_host(panel: Panel, user: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    from .mcp_hosting import save_proxy

    return await save_proxy(panel, None, args)


@registry.register(
    name="deployra_sync_proxy_state",
    description="Push and synchronize all reverse proxy hosts and nginx config with Deployra Gateway.",
    input_schema={"type": "object", "properties": {}, "required": []},
    permission=Permission.ALLOW_PROXY,
)
async def _sync_proxy_state(panel: Panel, user: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    from . import proxy_state
    res = await proxy_state.push(panel)
    return {"result": str(res)}



@registry.register(
    name="deployra_list_backups",
    description="List configured backup storage (Local, S3, FTP, SFTP) and existing backup archives.",
    input_schema={"type": "object", "properties": {}, "required": []},
    permission=Permission.ALLOW_SETTINGS,
)
async def _list_backups(panel: Panel, user: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    from . import backup_storage

    conf = panel.db.setting("backup_config") or {}
    try:
        files = await asyncio.to_thread(backup_storage.get_driver(panel, conf).list_files, "")
        found: dict[str, Any] = {"backups": sorted((f for f in files if backup_storage.is_backup(f["name"])), key=lambda f: f["name"], reverse=True)}
    except Exception as exc:  # niedostępny magazyn to też odpowiedź
        found = {"backups": [], "error": str(exc)[:300]}
    schedules = [{k: row.get(k) for k in ("id", "app_id", "cron", "enabled", "last_status", "last_run_at", "test_status")} for row in panel.db.all("volume_backups")]
    return {"storage_type": conf.get("target") or "local", "is_configured": bool(conf), **found, "volume_backups": schedules}


@registry.register(
    name="deployra_search_logs",
    description="Search logs across containers and nginx on all nodes with optional filtering.",
    input_schema={
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Search keyword or regex pattern"},
            "source": {"type": "string", "enum": ["all", "nginx", "containers"], "default": "all"},
            "hours": {"type": "integer", "description": "Hours of logs to scan (default: 24)", "default": 24},
            "limit": {"type": "integer", "description": "Max matching lines (default: 50)", "default": 50},
        },
        "required": ["query"],
    },
    permission=Permission.ALLOW_SEEKING_CONTAINER,
)
async def _search_logs(panel: Panel, user: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    """To samo co strona Logi: zapytanie w stylu Kibany wysłane równolegle do wszystkich węzłów."""
    import asyncio

    import httpx

    from deployra_common.client import RemoteError

    from . import logquery

    query = logquery.parse(str(args["query"]).strip())
    source = args.get("source") or "all"
    hours = max(1, min(int(args.get("hours") or 24), 24 * 7))
    limit = max(1, min(int(args.get("limit") or 50), 200))
    until = time.time()
    containers = list(query.containers) or (["nginx", "deployra-nginx"] if source == "nginx" else [])
    body = {"must": query.must, "exclude": query.exclude, "since": until - hours * 3600, "until": until,
            "containers": containers, "apps": query.apps, "limit": limit}  # fmt: skip
    nodes = [n for n in panel.db.fetchall("SELECT * FROM nodes WHERE status = 'paired' ORDER BY name")
             if not query.nodes or n["name"] in query.nodes]  # fmt: skip

    async def one(node: dict[str, Any]) -> tuple[dict[str, Any], Any, str | None]:
        try:
            return node, await asyncio.wait_for(panel.node_client(node).post("/api/logs/search", json=body), 30), None
        except RemoteError as exc:
            return node, None, exc.detail
        except (httpx.HTTPError, asyncio.TimeoutError):
            return node, None, "node not responding"

    hits, errors = [], []
    for node, data, error in await asyncio.gather(*(one(n) for n in nodes)):
        if error or not data:
            errors.append(f"{node['name']}: {error}")
            continue
        for hit in data.get("hits") or []:
            name = (hit.get("container") or "").lower()
            if (source == "nginx" and "nginx" not in name) or (source == "containers" and "nginx" in name):
                continue
            hits.append({"node": node["name"], "container": hit.get("container"), "ts": hit.get("ts"), "line": hit.get("line")})
    hits.sort(key=lambda h: h["ts"] or 0, reverse=True)
    return {"hits": hits[:limit], "errors": errors, "nodes": len(nodes)}


@registry.register(
    name="deployra_list_jobs",
    description="List recent panel jobs (deployment, migration, update, certificate issue) with status and execution logs.",
    input_schema={
        "type": "object",
        "properties": {
            "limit": {"type": "integer", "description": "Number of jobs to return (default: 15)", "default": 15},
        },
    },
)
async def _list_jobs(panel: Panel, user: dict[str, Any], args: dict[str, Any]) -> list[dict[str, Any]]:
    limit = min(int(args.get("limit") or 15), 50)
    rows = panel.db.fetchall("SELECT id, kind, title, status, created, finished, error FROM jobs ORDER BY created DESC LIMIT ?", [limit])
    return rows


# --- Główny dispatcher JSON-RPC 2.0 ---


async def dispatch_mcp_message(panel: Panel, user: dict[str, Any], message: dict[str, Any]) -> dict[str, Any] | None:
    """Obsługuje pojedynczy komunikat JSON-RPC 2.0 protokołu MCP."""
    if not isinstance(message, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error: expected JSON object"}}

    msg_id = message.get("id")
    method = message.get("method")
    params = message.get("params") or {}

    # Obsługa powiadomień bez 'id' (np. notifications/initialized)
    if msg_id is None:
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {
                    "tools": {},
                },
                "serverInfo": SERVER_INFO,
                "instructions": INSTRUCTIONS,
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

    if method == "tools/list":
        tools = registry.list_tools(user)
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": tools}}

    if method == "tools/call":
        tool_name = params.get("name") or ""
        tool_args = params.get("arguments") or {}
        call_res = await registry.call_tool(panel, user, tool_name, tool_args)
        return {"jsonrpc": "2.0", "id": msg_id, "result": call_res}

    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": -32601, "message": f"Method '{method}' not implemented."},
    }


from . import mcp_hosting as _mcp_hosting  # noqa: E402,F401 — rejestruje narzędzia agentic hostingu
