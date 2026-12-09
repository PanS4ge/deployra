"""Usługi węzła na cudzych obrazach (nginx): wejście (`deployra-ingress`) i serwer stron statycznych (`deployra-static`).

Nie mają wersji Deployry — „aktualizacja” to pobranie świeżego obrazu z tym samym tagiem i odtworzenie kontenera,
gdy obraz się zmienił (łatki bezpieczeństwa nginxa). Konfiguracja przeżywa: strony statyczne trzymają ją w katalogu
na hoście, a wejście dostaje ją z powrotem od panelu (PUT /api/ingress) zaraz po odtworzeniu.
"""

from __future__ import annotations

from typing import Any

from . import ingress, static_sites
from .docker_svc import find_container

KINDS = ("ingress", "static")


def _target(ctx: Any, kind: str) -> tuple[str, str]:
    if kind == "ingress":
        return ingress.NAME, ingress.IMAGE
    if kind == "static":
        return static_sites.CONTAINER, ctx.config.static_image
    raise ValueError(f"unknown service {kind!r}")


def _local_image_id(client: Any, image: str) -> str | None:
    try:
        return client.api.inspect_image(image)["Id"]
    except Exception:  # noqa: BLE001 — obrazu nie ma lokalnie
        return None


def listing(ctx: Any) -> list[dict[str, Any]]:
    client, out = ctx.docker, []
    for kind in KINDS:
        name, image = _target(ctx, kind)
        found = find_container(client, name)
        if not found:
            continue
        info = client.api.inspect_container(found["Id"])
        current = info.get("Image")
        local = _local_image_id(client, image)
        port = None
        for bindings in ((info.get("HostConfig") or {}).get("PortBindings") or {}).values():
            port = port or next((int(b["HostPort"]) for b in bindings or [] if b.get("HostPort")), None)
        out.append({"kind": kind, "name": name, "image": image, "state": (info.get("State") or {}).get("Status"), "port": port,
                    "created": info.get("Created"), "image_id": (current or "")[7:19],
                    "newer_local": bool(local and current and local != current)})  # fmt: skip
    return out


def refresh(ctx: Any, kind: str) -> dict[str, Any]:
    """Pobiera obraz na nowo; jeśli się zmienił, odtwarza kontener (wejście odtworzy panel swoją konfiguracją)."""
    client = ctx.docker
    name, image = _target(ctx, kind)
    found = find_container(client, name)
    if not found:
        raise LookupError(f"{name} is not running on this node")
    current = client.api.inspect_container(found["Id"]).get("Image")
    repo, _, tag = image.rpartition(":") if ":" in image.split("/")[-1] else (image, "", "latest")
    client.api.pull(repo, tag=tag or "latest")
    fresh = _local_image_id(client, image)
    if not fresh or fresh == current:
        return {"kind": kind, "changed": False, "image": image}
    client.api.remove_container(found["Id"], force=True)
    if kind == "static":
        static_sites.ensure_container(ctx)
    return {"kind": kind, "changed": True, "image": image, "needs_config": kind == "ingress"}
