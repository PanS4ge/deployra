"""Automatyczne wykrywanie głównego pliku strony (index.html / web entry) w kontenerze."""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

# Standardowe lokalizacje plików webowych w popularnych obrazach (nginx, caddy, apache, node, php, python itp.)
COMMON_WEB_FILES = [
    "/usr/share/nginx/html/index.html",
    "/usr/share/nginx/html/index.htm",
    "/var/www/html/index.html",
    "/var/www/html/index.php",
    "/var/www/index.html",
    "/app/dist/index.html",
    "/app/public/index.html",
    "/app/build/index.html",
    "/app/index.html",
    "/public/index.html",
    "/dist/index.html",
    "/srv/http/index.html",
    "/www/index.html",
    "/index.html",
]

COMMON_WEB_DIRS = [
    "/usr/share/nginx/html",
    "/var/www/html",
    "/var/www",
    "/app/dist",
    "/app/public",
    "/app/build",
    "/app",
    "/public",
    "/dist",
]


async def detect_web_file(client: Any, cid: str, ep: str = "local") -> str | None:
    """Wykrywa główny plik serwowanej strony w kontenerze.

    Zwraca bezwzględną ścieżkę pliku (np. '/usr/share/nginx/html/index.html') lub None,
    jeśli plik nie został wykryty i użytkownik musi wskazać go ręcznie.
    """
    def _p(p: str) -> str:
        return f"{p}{'&' if '?' in p else '?'}ep={ep}"

    # 1. Sprawdzenie najczęstszych bezpośrednich ścieżek
    for path in COMMON_WEB_FILES:
        try:
            res = await client.get(_p(f"/api/containers/{cid}/files/read"), params={"path": path})
            if res and isinstance(res, dict) and not res.get("is_binary"):
                return path
        except Exception:
            continue

    # 2. Przeszukanie punktów montowania (mounts) kontenera
    try:
        info = await client.get(_p(f"/api/containers/{cid}"))
        mounts = info.get("Mounts") or []
        for m in mounts:
            dest = m.get("Destination") or ""
            if not dest or dest.startswith(("/proc", "/sys", "/dev", "/etc")):
                continue
            # Sprawdź Destination/index.html
            candidate = f"{dest.rstrip('/')}/index.html"
            try:
                res = await client.get(_p(f"/api/containers/{cid}/files/read"), params={"path": candidate})
                if res and isinstance(res, dict) and not res.get("is_binary"):
                    return candidate
            except Exception:
                pass
    except Exception as exc:
        logger.debug("Błąd odczytu informacji o kontenerze %s: %s", cid, exc)

    # 3. Przeszukanie zawartości typowych folderów webowych
    for folder in COMMON_WEB_DIRS:
        try:
            listing = await client.get(_p(f"/api/containers/{cid}/files"), params={"path": folder})
            items = (listing or {}).get("items") or []
            # Szukamy index.html, index.htm, index.php lub jakiegokolwiek *.html
            fallback_html = None
            for item in items:
                if item.get("is_dir"):
                    continue
                name = item.get("name", "").lower()
                if name in ("index.html", "index.htm", "index.php"):
                    return item.get("path") or f"{folder.rstrip('/')}/{item.get('name')}"
                if name.endswith(".html") and not fallback_html:
                    fallback_html = item.get("path") or f"{folder.rstrip('/')}/{item.get('name')}"
            if fallback_html:
                return fallback_html
        except Exception:
            continue

    return None
