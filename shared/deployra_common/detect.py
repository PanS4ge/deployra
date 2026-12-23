"""Rozpoznawanie aplikacji po plikach repozytorium: Dockerfile, środowisko z `runtimes.py` albo strona statyczna."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .runtimes import PY_INSTALL, RUNTIMES

MAX_READ = 256 * 1024
STATIC_DIRS = (".", "public", "dist", "site", "www", "docs")
PY_NAMES = ("main.py", "app.py", "bot.py", "run.py", "server.py", "start.py", "wsgi.py", "index.py", "__main__.py")
BUILT = ("next", "nuxt", "astro", "@sveltejs/kit", "@remix-run/node", "@nestjs/core")  # przed startem trzeba je zbudować
NODE_BOTS = ("discord.js", "telegraf", "node-telegram-bot-api", "whatsapp-web.js", "eris", "mineflayer")
PIP = ".deployra/venv/bin/pip install --disable-pip-version-check --no-cache-dir"


def _read(root: Path, name: str) -> str:
    path = root / name
    if path.is_symlink() or not path.is_file():  # dowiązanie z cudzego repozytorium mogłoby prowadzić do plików węzła
        return ""
    with open(path, encoding="utf-8", errors="replace") as fh:
        return fh.read(MAX_READ)


def _has(root: Path, name: str) -> bool:
    return (root / name).is_file() and not (root / name).is_symlink()


def _runtime(rid: str, found: str, **extra: Any) -> dict[str, Any]:
    return {"mode": "runtime", "runtime": rid, "port": RUNTIMES[rid].port, "found": found, **{k: v for k, v in extra.items() if v}}


def _node(root: Path) -> dict[str, Any] | None:
    try:
        package = json.loads(_read(root, "package.json"))
        scripts, deps = dict(package.get("scripts") or {}), {**(package.get("dependencies") or {}), **(package.get("devDependencies") or {})}
    except (ValueError, TypeError, AttributeError):
        return None
    found, start = "package.json", str(scripts.get("start") or "")
    if any(name in deps for name in BUILT) and "build" in scripts:
        if "astro" in deps and "@astrojs/node" not in deps:  # Astro bez serwera daje gotowe pliki
            return _runtime("node-build", found, start_command=_serve("dist"))
        return _runtime("node-build", found)
    if any(name in deps for name in NODE_BOTS):
        script = re.fullmatch(r"node\s+([\w./-]+\.[cm]?js)", start.strip())
        entry = (script.group(1).removeprefix("./") if script else None) or str(package.get("main") or "").removeprefix("./")
        return _runtime("node-script", found, entry=entry if entry and entry != "index.js" and _has(root, entry) else None)
    if "build" in scripts and ("vite" in deps or "react-scripts" in deps or "@vue/cli-service" in deps) and not re.search(r"\bnode\b", start):
        return _runtime("node-build", found, start_command=_serve("build" if "react-scripts" in deps else "dist"))
    if start:
        return _runtime("node-build" if "build" in scripts else "node-web", found)
    main = str(package.get("main") or "").removeprefix("./")
    entry = next((n for n in (main, "index.js", "server.js", "app.js", "bot.js") if n and _has(root, n)), None)
    return _runtime("node-script", found, entry=entry if entry != "index.js" else None) if entry else None


def _serve(folder: str) -> str:
    return f"exec npx --yes serve@14 -s {folder} -l tcp://0.0.0.0:$PORT"


def _python(root: Path) -> dict[str, Any] | None:
    needs = _read(root, "requirements.txt")
    project = needs or _read(root, "pyproject.toml") or _read(root, "Pipfile")
    names = [p.name for p in sorted(root.glob("*.py"))[:50]]
    if not project and not names:
        return None
    found = next((n for n in ("requirements.txt", "pyproject.toml", "Pipfile") if _has(root, n)), names[0] if names else "")
    lower = project.lower()
    install = PY_INSTALL
    if not needs and _has(root, "pyproject.toml"):
        install = f"[ -x .deployra/venv/bin/python ] || python -m venv .deployra/venv; {PIP} ."

    def web(rid: str, server: str, **extra: Any) -> dict[str, Any]:
        missing = not re.search(rf"^\W*{server}\b", lower, re.M) and not (server == "uvicorn" and "fastapi[" in lower)
        command = f"{install}; {PIP} {server}" if missing else install
        return _runtime(rid, found, install_command=command if command != PY_INSTALL else None, **extra)

    if _has(root, "manage.py"):
        return web("python-django", "gunicorn")
    ordered = [n for n in PY_NAMES if n in names] + [n for n in names if n not in PY_NAMES]
    ordered += [f"{d}/{n}" for d in ("app", "src", "api", "backend") for n in PY_NAMES if _has(root, f"{d}/{n}")]
    for rid, maker, server in (("python-fastapi", "FastAPI", "uvicorn"), ("python-flask", "Flask", "gunicorn")):
        if maker.lower() not in lower and project:
            continue
        for name in ordered:
            made = re.search(rf"^(\w+)\s*(?::[^=\n]+)?=\s*{maker}\(", _read(root, name), re.M)
            if made:
                entry = None if name == RUNTIMES[rid].entry else name
                if made.group(1) == "app":
                    return web(rid, server, entry=entry)
                start = RUNTIMES[rid].start_for(name).replace(":app", f":{made.group(1)}")
                return web(rid, server, start_command=start)
    entry = ordered[0] if ordered else None
    if not entry:
        return None
    return _runtime("python-script", found, entry=entry if entry != "main.py" else None, install_command=install if install != PY_INSTALL else None)


def _php(root: Path) -> dict[str, Any] | None:
    if not (_has(root, "composer.json") or _has(root, "index.php") or _has(root, "public/index.php")):
        return None
    found = "composer.json" if _has(root, "composer.json") else "index.php"
    if not _has(root, "index.php") and _has(root, "public/index.php"):  # Laravel, Symfony: na zewnątrz ma być tylko `public`
        docroot = "sed -ri 's#/var/www/html$#/var/www/html/public#' /etc/apache2/sites-available/000-default.conf; "
        return _runtime("php", found, start_command=docroot + RUNTIMES["php"].start)
    return _runtime("php", found)


def detect(root: Path) -> dict[str, Any] | None:
    """{"mode": dockerfile / runtime / static, "found": po czym poznane, …pola formularza} albo None."""
    if _has(root, "Dockerfile"):
        ports = re.findall(r"^\s*EXPOSE\s+(\d+)", _read(root, "Dockerfile"), re.M | re.I)
        return {"mode": "dockerfile", "found": "Dockerfile", "port": int(ports[-1]) if ports else None}
    if any(_has(root, n) for n in ("bun.lock", "bun.lockb")):
        entry = next((n for n in ("index.ts", "src/index.ts", "server.ts", "index.js") if _has(root, n)), None)
        if entry:
            return _runtime("bun", "bun.lock", entry=entry if entry != "index.ts" else None)
    if _has(root, "package.json") and not _has(root, "composer.json") and not _has(root, "manage.py"):
        if found := _node(root):
            return found
    for name, rid in (("go.mod", "go"), ("Cargo.toml", "rust"), ("config.ru", "ruby")):
        if _has(root, name):
            return _runtime(rid, name)
    if any(_has(root, n) for n in ("deno.json", "deno.jsonc")) and _has(root, "main.ts"):
        return _runtime("deno", "deno.json")
    if found := _php(root) or _python(root):
        return found
    if any(p.is_file() for p in root.glob("*.jar")):
        return _runtime("java", "*.jar")
    if _has(root, "run.sh"):
        return _runtime("shell", "run.sh")
    folder = next((d for d in STATIC_DIRS if _has(root, f"{d}/index.html")), None)
    return {"mode": "static", "found": "index.html", "static_dir": folder} if folder else None
