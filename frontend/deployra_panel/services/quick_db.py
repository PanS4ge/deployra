"""Szybka baza: wybierasz węzeł i rodzaj, a Deployra stawia serwer z losowym loginem i hasłem i zapisuje go w banku danych.

Baza to zwykła aplikacja z obrazu. Domyślnie nie zajmuje portu węzła: inne aplikacje z tego węzła łączą się z nią
po nazwie `app-<slug>`. Baza dla konta z przydziałem trafia do sieci tego konta, więc cudze aplikacje jej nie widzą.
"""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass
from typing import Any

from deployra_common.schemas import AppSource, AppSpec, VolumeMount

from ..i18n import t
from . import databases, db_backups, deploy, guest

SINCE = (5, 2, 0)  # węzeł: aplikacja bez portu w zwykłej sieci, PostgreSQL i MongoDB w przeglądarce
BACKUP_CRON, BACKUP_KEEP = "15 3 * * *", 7
MEMORY = (128, 65536)


@dataclass(frozen=True)
class Engine:
    title: str
    engine: str
    image: str
    port: int
    folder: str
    memory: int
    env: tuple[str, str, str]  # zmienne obrazu: użytkownik, hasło, baza
    root: str | None = None


ENGINES = {
    "mariadb": Engine("MariaDB", "mysql", "mariadb:11", 3306, "/var/lib/mysql", 512, ("MARIADB_USER", "MARIADB_PASSWORD", "MARIADB_DATABASE"), "MARIADB_ROOT_PASSWORD"),
    "postgres": Engine("PostgreSQL", "postgres", "postgres:17-alpine", 5432, "/var/lib/postgresql/data", 256, ("POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB")),
    "mysql": Engine("MySQL", "mysql", "mysql:8.4", 3306, "/var/lib/mysql", 768, ("MYSQL_USER", "MYSQL_PASSWORD", "MYSQL_DATABASE"), "MYSQL_ROOT_PASSWORD"),
    "mongodb": Engine("MongoDB", "mongodb", "mongo:8", 27017, "/data/db", 768, ("MONGO_INITDB_ROOT_USERNAME", "MONGO_INITDB_ROOT_PASSWORD", "MONGO_INITDB_DATABASE")),
}  # fmt: skip


def _slug(panel: Any, name: str) -> str:
    table = str.maketrans("ąćęłńóśźż", "acelnoszz")
    base = re.sub(r"[^a-z0-9]+", "-", name.lower().translate(table)).strip("-")[:28].strip("-") or secrets.token_hex(3)
    slug = base if base.startswith(("db-", "baza-")) else f"db-{base}"
    while panel.db.get("apps", slug, key="slug"):
        slug = f"{slug[:32]}-{secrets.token_hex(2)}"
    return slug


def _dbname(name: str, slug: str) -> str:
    """Nazwa bazy z nazwy podanej w formularzu; słowa zajęte przez sam serwer dostają przedrostek."""
    text = re.sub(r"[^a-z0-9]+", "_", slug.removeprefix("db-").removeprefix("baza-") if name else "").strip("_")[:30]
    reserved = databases.SYSTEM_DATABASES | databases.PG_SYSTEM_DATABASES | databases.MONGO_SYSTEM_DATABASES | {"root", "test", ""}
    return f"db_{text or secrets.token_hex(4)}"[:31] if text in reserved or not text[0].isalpha() else text


def create(panel: Any, node: dict[str, Any], kind: str, name: str = "", memory_mb: int | None = None, owner: dict[str, Any] | None = None,
           outside: bool = False, backup: bool = False) -> tuple[int, int]:  # fmt: skip
    """Zapisuje aplikację i połączenie w banku; zwraca ich numery. Wdrożenie uruchamia ten, kto woła."""
    if kind not in ENGINES:
        raise ValueError(t("msg.bad_data"))
    if not deploy.node_since(node, SINCE):
        raise ValueError(t("guest.old_node", version=".".join(map(str, SINCE))))
    if kind == "mongodb" and ((node.get("info") or {}).get("hardware") or {}).get("mongodb") is False:
        raise ValueError(t("quickdb.no_avx", node=node["name"]))
    engine, name = ENGINES[kind], name.strip()[:60]
    memory = memory_mb or engine.memory
    if not MEMORY[0] <= memory <= MEMORY[1]:
        raise ValueError(t("quickdb.bad_memory", low=MEMORY[0], high=MEMORY[1]))
    slug = _slug(panel, name)
    dbname, user, password = _dbname(name, slug), f"u_{secrets.token_hex(5)}", secrets.token_urlsafe(24)
    env = dict(zip(engine.env, (user, password, dbname)))
    if engine.root:
        env[engine.root] = secrets.token_urlsafe(24)
    network = guest.network(owner["id"]) if owner and owner.get("scoped") else None
    spec = AppSpec(slug=slug, source=AppSource(kind="image", image=engine.image), container_port=engine.port, env=env, memory_mb=memory, internal=not outside,
                   network=network, volumes=[VolumeMount(source=f"{network or 'deployra'}-{slug}-data", target=engine.folder)])  # fmt: skip
    app_id = deploy.create_app_row(panel, name or f"{engine.title} {dbname}", node["id"], spec, {})
    conn_id = remember(panel, app_id, node["id"], spec, owner["id"] if owner else None, name or dbname)
    if backup:
        db_backups.create(panel, node["id"], f"app-{slug}", BACKUP_CRON, BACKUP_KEEP, verify=True)
    return app_id, conn_id


def remember(panel: Any, app_id: int, node_id: int, spec: AppSpec, owner_id: int | None = None, name: str = "") -> int | None:
    """Wpis w banku danych dla aplikacji, która sama jest bazą: login i hasło bierze z jej zmiennych."""
    engine = databases.engine_of(spec.source.image) if spec.source.kind == "image" else None
    if not engine or spec.endpoint != "local":
        return None
    env = spec.env
    prefixes = {"postgres": ("POSTGRES", "POSTGRESQL"), "mongodb": ("MONGO_INITDB", "MONGODB")}.get(engine, ("MARIADB", "MYSQL"))
    pick = lambda *keys: next((env[f"{p}_{k}"] for p in prefixes for k in keys if env.get(f"{p}_{k}")), None)  # noqa: E731
    user, password = pick("USER", "USERNAME"), pick("PASSWORD")
    if engine == "postgres":
        user = user or "postgres"
    elif engine == "mongodb":
        user, password = pick("ROOT_USERNAME", "ROOT_USER") or "root", pick("ROOT_PASSWORD")
    elif not (user and password):
        user, password = "root", pick("ROOT_PASSWORD")
    if not password:
        return None
    return databases.create(panel, {
        "name": (name or spec.slug)[:120], "app_id": app_id, "node_id": node_id, "endpoint": "local", "container": f"app-{spec.slug}", "host": None,
        "port": spec.container_port or databases.PORTS[engine], "ssl": "", "engine": engine, "username": user, "password": panel.sealer.seal(password),
        "dbname": pick("DB", "DATABASE"), "owner_id": owner_id,
    })  # fmt: skip
