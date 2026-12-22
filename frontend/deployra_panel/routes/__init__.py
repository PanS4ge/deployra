"""Rejestracja routerów panelu."""

from __future__ import annotations

from fastapi import FastAPI


def register(app: FastAPI) -> None:
    from . import account, alerts, analytics, api, app_config, app_updates, apps, auth, bank, certs, convert, forward, ssh, dashboard, databases, db_backups, dns, docker, hooks, import_npm, jobs, logs, marketplace, mcp, minecraft, nodes, plugins, proxmox_ssh, proxy, search, security, servers, settings, standby, terminal, topology, traffic, tunnel, updates, status_page, uptime, wireguard, ai

    for module in (auth, api, account, bank, forward, ssh, dashboard, search, analytics, traffic, security, jobs, logs, tunnel, status_page, uptime, nodes, proxmox_ssh, convert, docker, terminal, marketplace, apps, standby, app_config, app_updates, hooks, proxy, certs, dns, db_backups, databases, import_npm, updates, plugins, alerts, servers, settings, topology, mcp, wireguard, ai):
        app.include_router(module.router)
    app.include_router(wireguard.public)  # link jednorazowy do konfiguracji klienta (bez sesji, token)
    app.include_router(minecraft.public)  # pobieranie pluginu i kanał pluginu (bez sesji, podpis HMAC)
    app.include_router(minecraft.router)
