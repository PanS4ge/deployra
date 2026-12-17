"""Rejestracja routerów panelu."""

from __future__ import annotations

from fastapi import FastAPI


def register(app: FastAPI) -> None:
    from . import account, alerts, analytics, app_config, app_updates, apps, auth, certs, forward, ssh, dashboard, databases, db_backups, dns, docker, hooks, import_npm, jobs, logs, marketplace, mcp, minecraft, nodes, plugins, proxmox_ssh, proxy, security, servers, settings, terminal, topology, traffic, tunnel, updates, uptime, wireguard, ai

    for module in (auth, account, forward, ssh, dashboard, analytics, traffic, security, jobs, logs, tunnel, uptime, nodes, proxmox_ssh, docker, terminal, marketplace, apps, app_config, app_updates, hooks, proxy, certs, dns, db_backups, databases, import_npm, updates, plugins, alerts, servers, settings, topology, mcp, wireguard, ai):
        app.include_router(module.router)
    app.include_router(wireguard.public)  # link jednorazowy do konfiguracji klienta (bez sesji, token)
    app.include_router(minecraft.public)  # pobieranie pluginu i kanał pluginu (bez sesji, podpis HMAC)
    app.include_router(minecraft.router)
