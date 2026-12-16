"""Katalog projektów z https://selfh.st/apps/ w App Store: wyszukiwanie i polecenie instalacji z repozytorium projektu.

Lista pochodzi z publicznego repozytorium selfhst/cdn (licencja MIT). Panel pobiera ją raz na dobę i trzyma kopię na dysku,
więc przeglądarka nie łączy się z selfh.st. Adresów repozytoriów nigdy nie bierzemy z żądania — tylko z tej listy.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import httpx
from loguru import logger

from . import docker_run

LIST_URL = "https://cdn.jsdelivr.net/gh/selfhst/cdn/directory/software.json"
ICON_URL = "https://cdn.jsdelivr.net/gh/selfhst/icons/webp/{ref}.webp"
TTL, RETRY = 86400, 900
MAX_LIST, MAX_FILE, MAX_ICON = 8_000_000, 600_000, 256_000
REF = re.compile(r"^[a-z0-9][a-z0-9._-]{0,80}$")
FILES = ("README.md", "docker-compose.yml", "compose.yml", "docker-compose.yaml", "compose.yaml", "docker/docker-compose.yml", "readme.md")
_state: dict[str, Any] = {"apps": [], "loaded": 0.0, "tried": 0.0}
_lock = asyncio.Lock()


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=15, follow_redirects=True, headers={"User-Agent": "Deployra"})


async def _get(client: httpx.AsyncClient, url: str, limit: int) -> bytes | None:
    """Treść pliku albo None (brak pliku, za duży, sieć)."""
    try:
        async with client.stream("GET", url) as response:
            if response.status_code != 200:
                return None
            data = b""
            async for chunk in response.aiter_bytes():
                data += chunk
                if len(data) > limit:
                    return None
            return data
    except (httpx.HTTPError, OSError):
        return None


def clean(rows: Any) -> list[dict[str, Any]]:
    """Wiersze katalogu (tablice kolumn) → aplikacje; wiersz w nieznanym układzie pomijamy."""
    out = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, list) or len(row) < 17 or not all(isinstance(row[i], str) for i in (1, 2, 3, 4, 5)):
            continue
        ref, stars = row[2], str(row[13])
        if not REF.match(ref) or not row[1]:
            continue
        out.append({"ref": ref, "name": row[1][:80], "site": _host(row[3]), "repo": _host(row[4]), "text": row[5][:200],
                    "stars": int(stars) if stars.isdigit() else 0, "inactive": row[16] == "R",
                    "icon": row[10] if row[10] and REF.match(str(row[10])) else ref if row[9] == "Icons" else ""})  # fmt: skip
    return sorted(out, key=lambda a: -a["stars"])


def _host(value: str) -> str:
    """`github.com/a/b` → `https://github.com/a/b`; nic innego niż https nie trafi do linku."""
    value = value.removeprefix("https://").strip("/")
    return f"https://{value}" if re.fullmatch(r"[A-Za-z0-9.-]+\.[A-Za-z]{2,}(/[^\s\"'<>]*)?", value) else ""


async def apps(panel: Any) -> list[dict[str, Any]]:
    """Katalog; przy awarii sieci — ostatnia kopia z dysku (także starsza)."""
    if _state["apps"] and time.time() - _state["loaded"] < TTL:
        return _state["apps"]
    async with _lock:
        if (_state["apps"] and time.time() - _state["loaded"] < TTL) or time.time() - _state["tried"] < RETRY:
            return _state["apps"]
        path = Path(panel.config.data_dir) / "selfhst.json"
        try:
            age = time.time() - path.stat().st_mtime
            _state.update(apps=clean(json.loads(path.read_text("utf-8"))), loaded=time.time() - age)
        except (OSError, ValueError):
            age = TTL
        if age >= TTL or not _state["apps"]:
            _state["tried"] = time.time()
            async with _client() as client:
                data = await _get(client, LIST_URL, MAX_LIST)
            try:
                fresh = clean(json.loads(data)) if data else []
            except ValueError:
                fresh = []
            if fresh:
                _state.update(apps=fresh, loaded=time.time())
                try:
                    path.write_bytes(data)
                except OSError as exc:
                    logger.debug(f"selfh.st: {exc}")
        return _state["apps"]


def search(items: list[dict], query: str, limit: int = 24) -> list[dict]:
    """Najpierw trafienia w nazwę, potem w opis; w obu grupach popularniejsze wyżej."""
    words = query.lower().split()
    if not words:
        return [a for a in items if not a["inactive"]][:limit]
    named = [a for a in items if all(w in a["name"].lower() for w in words)]
    other = [a for a in items if a not in named and all(w in f"{a['name']} {a['text']}".lower() for w in words)]
    return (named + other)[:limit]


def link(app: dict) -> str:
    return f"https://selfh.st/apps/?search={quote(app['name'])}"


def raw_urls(repo: str) -> list[str]:
    parts = urlsplit(repo)
    path = parts.path.strip("/").removesuffix(".git")
    if not re.fullmatch(r"[\w.-]+(/[\w.-]+)+", path) or ".." in path:
        return []
    if parts.hostname == "github.com" and path.count("/") == 1:
        return [f"https://raw.githubusercontent.com/{path}/HEAD/{name}" for name in FILES]
    if parts.hostname == "gitlab.com":
        return [f"https://gitlab.com/{path}/-/raw/HEAD/{name}" for name in FILES]
    return []


def install_block(text: str) -> str | None:
    """Pierwszy blok z README, który wygląda na aplikację: `docker run` albo compose."""
    for match in re.finditer(r"^([ \t]*)(```+|~~~+)[^\n]*\n(.*?)^[ \t]*\2", text, re.S | re.M):
        block = "\n".join(line.removeprefix(match[1]) for line in match[3].split("\n")).strip()
        if not re.search(r"\b(docker|podman)\s+(container\s+)?run\b|^services\s*:", block, re.M):
            continue
        try:
            if docker_run.parse(block)["container_port"]:  # bez portu to zwykle polecenie pomocnicze, nie aplikacja
                return block
        except ValueError:
            continue
    return None


async def install_command(app: dict) -> tuple[str, str] | None:
    """(polecenie albo compose, adres źródła) z repozytorium projektu; None — trzeba wkleić samemu."""
    async with _client() as client:
        for url in raw_urls(app["repo"]):
            data = await _get(client, url, MAX_FILE)
            if not data:
                continue
            text = data.decode("utf-8", errors="replace")
            block = install_block(text) if url.lower().endswith(".md") else text
            try:
                if block and docker_run.parse(block):
                    return block, url
            except ValueError:
                continue
    return None


async def icon(panel: Any, ref: str) -> bytes | None:
    """Logo z pamięci podręcznej albo z CDN (adres z listy, nigdy z żądania)."""
    from .app_icons import icon_dir

    path = icon_dir(panel) / "cache" / f"selfhst-{ref}.webp"
    if path.is_file():
        return path.read_bytes() or None
    async with _client() as client:
        data = await _get(client, ICON_URL.format(ref=quote(ref)), MAX_ICON)
    data = data if data and data[:4] == b"RIFF" and data[8:12] == b"WEBP" else b""
    path.write_bytes(data)  # pusty plik = nie ma takiej ikony, nie pytamy drugi raz
    return data or None
