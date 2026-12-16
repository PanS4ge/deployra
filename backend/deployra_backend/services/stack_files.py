"""Wersja obrazu w pliku stacka nadąża za działającym kontenerem.

Aktualizacja podmienia sam kontener, a plik `compose.yml` zostaje ze starą wersją — ponowne wdrożenie stacka
cofnęłoby wtedy np. bramkę o kilka wydań. Podmieniamy wyłącznie wartość `image:` właściwej usługi (pozycję w tekście
podaje parser YAML), więc komentarze i układ pliku zostają. Stacki spoza Deployry (Portainer) nie mają tu pliku.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

import yaml
from loguru import logger

from deployra_common.i18n import tr
from deployra_common.updates import is_newer

from . import compose

OWN_IMAGE = re.compile(r"^(?P<repo>[\w.:/-]*/deployra-(?:wg|backend|panel|updater)):(?P<version>v?\d+\.\d+\.\d+[\w.-]*)$")
VERSION_VAR = re.compile(r"\$\{DEPLOYRA_VERSION\b[^}]*\}|\$DEPLOYRA_VERSION\b")
ENV_VERSION = re.compile(r"""^(DEPLOYRA_VERSION=)(["']?)([^"'\r\n]*)\2[ \t\r]*$""", re.MULTILINE)


def _image_node(text: str, service: str) -> Any:
    """Węzeł YAML z wartością `image:` usługi (ma położenie w tekście)."""
    node: Any = yaml.compose(text, Loader=yaml.SafeLoader)
    for key in ("services", service, "image"):
        if not isinstance(node, yaml.MappingNode):
            return None
        node = next((value for name, value in node.value if name.value == key), None)
    return node if isinstance(node, yaml.ScalarNode) else None


def _write(path: Path, text: str) -> None:
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(text, encoding="utf-8", newline="")
    if path.exists():
        os.chmod(temp, path.stat().st_mode & 0o777)
    os.replace(temp, path)


def _read(path: Path) -> str:
    with path.open(encoding="utf-8", newline="") as fh:
        return fh.read()


def set_image(stacks_dir: Path, project: str | None, service: str | None, image: str, newer_only: bool = False) -> bool:
    """Wpisuje `image` do pliku stacka. False = nie ma pliku, usługi albo obraz pochodzi ze zmiennej. `newer_only` —
    tylko obrazy Deployry i tylko w górę (nigdy nie cofa tego, co ktoś ustawił w pliku)."""
    if not project or not service:
        return False
    try:
        folder = stacks_dir / compose.check_name(project)
        path = folder / compose.COMPOSE_FILE
        text = _read(path)
        node = _image_node(text, service)
    except (ValueError, OSError, yaml.YAMLError):
        return False
    if node is None:
        return False
    if newer_only:
        mine = OWN_IMAGE.match(image)
        if not mine:
            return False
        if VERSION_VAR.search(node.value):
            return _set_env_version(folder / compose.ENV_FILE, mine["version"])
        listed = OWN_IMAGE.match(node.value)
        if not listed or listed["repo"] != mine["repo"] or not is_newer(mine["version"], listed["version"]):
            return False
    elif "$" in node.value:
        return False
    if node.value != image:
        _write(path, text[: node.start_mark.index] + (f'"{image}"' if node.style else image) + text[node.end_mark.index :])
    return True


def _set_env_version(path: Path, version: str) -> bool:
    """Obraz z `${DEPLOYRA_VERSION}`: wersja stoi w pliku .env stacka (bez wpisu obowiązuje „latest” i nic nie cofa)."""
    try:
        text = _read(path)
    except OSError:
        return False
    found = ENV_VERSION.search(text)
    if not found or not is_newer(version, found[3]):
        return False
    _write(path, text[: found.start(3)] + version + text[found.end(3) :])
    return True


def follow(ctx: Any, summaries: list[dict], seen: set[str]) -> None:
    """Kontenery Deployry z listy `docker ps`: każdy nowy kontener raz porównany z plikiem swojego stacka."""
    for summary in summaries:
        cid, labels = summary["Id"], summary.get("Labels") or {}
        if cid in seen or summary.get("State") != "running":
            continue
        seen.add(cid)
        project, service = labels.get("com.docker.compose.project"), labels.get("com.docker.compose.service")
        try:
            if set_image(ctx.config.stacks_dir, project, service, summary.get("Image") or "", newer_only=True):
                logger.info(tr("node.log.stack_image", stack=project, image=summary["Image"]))
        except OSError as exc:  # plik tylko do odczytu — wersja zostaje, węzeł działa dalej
            logger.warning(f"{project}: {exc}")
