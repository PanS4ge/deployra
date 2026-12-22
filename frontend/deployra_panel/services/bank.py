"""Bank danych: wszystkie bazy MySQL/MariaDB w jednym miejscu, z podziałem na konta.

Administrator (`ALLOW_DATABASES`) widzi każdą bazę w `/databases`. Każde inne konto ma `/bank`, a w nim tylko:
- połączenia zapisane na nie (`db_connections.owner_id`): własny MySQL z pakietu hostingu albo baza założona mu przez administratora,
- kontenery MySQL/MariaDB aplikacji, do których ma konsolę. Konsola i tak daje wejście do bazy, więc to nie jest nowe uprawnienie.
  Nowa aplikacja z bazą pojawia się tu sama.

Konta to obcy ludzie, a z bazą łączy się węzeł. Dlatego ich zewnętrzny adres musi być publiczny i nie może wskazywać na nasze serwery,
a do węzła idzie sprawdzony adres IP, nie nazwa (nazwa mogłaby chwilę później wskazać sieć wewnętrzną).
"""

from __future__ import annotations

import asyncio
import ipaddress
import re
import secrets
import socket
from typing import Any

from ..i18n import t
from ..permissions import Permission, has
from . import access, databases, guest

MAX_OWN = 20
NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,30}$")  # nazwa bazy i konta; MySQL 5.7 daje kontu najwyżej 32 znaki


def sees_all(user: dict[str, Any]) -> bool:
    return not user.get("scoped") and has(user, Permission.ALLOW_DATABASES)


# --- co należy do konta ------------------------------------------------------------------------------


def own_connections(panel: Any, user: dict[str, Any]) -> list[dict[str, Any]]:
    return [c for c in databases.connections(panel) if c.get("owner_id") == user["id"]]


def own_connection(panel: Any, user: dict[str, Any], conn_id: int) -> dict[str, Any]:
    row = panel.db.get("db_connections", conn_id)
    if not row or row.get("owner_id") != user["id"]:
        raise LookupError(t("db.err_missing"))
    return row


async def own_containers(panel: Any, user: dict[str, Any]) -> list[dict[str, Any]]:
    async def of(row: dict[str, Any]) -> list[dict[str, Any]]:
        node = row["node"]
        if not node or node.get("status") != "paired" or not access.can(row, access.CONSOLE):
            return []
        if row["app"]:
            node, ep, _, items = await databases._app_context(panel, row["app"])
        else:
            ep, items = "local", [c for c in await databases._node_containers(panel, node) if c["name"] == row["container"]]
        return [{**databases._container_item(node, ep, c), "app_name": row["app"]["name"] if row["app"] else None}
                for c in items if c.get("state") == "running" and databases.is_mysql_image(c.get("image"))]  # fmt: skip

    found = await asyncio.gather(*(of(row) for row in access.grants_for(panel, user["id"])))
    return list({item["key"]: item for items in found for item in items}.values())


def nodes_for(panel: Any, user: dict[str, Any]) -> list[dict[str, Any]]:
    """Węzły, przez które konto łączy się z zewnętrzną bazą: te, na których coś ma, a gdy nic nie ma, pierwszy sparowany."""
    mine = {row["node"]["id"]: row["node"] for row in access.grants_for(panel, user["id"]) if row["node"] and row["node"].get("status") == "paired"}
    return list(mine.values()) or panel.db.fetchall("SELECT * FROM nodes WHERE status = 'paired' ORDER BY id LIMIT 1")


# --- zewnętrzny adres konta ----------------------------------------------------------------------------


def _addresses(host: str) -> set[str]:
    try:
        return {str(info[4][0]).split("%")[0] for info in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)}
    except (OSError, UnicodeError):
        return set()


def public_address(panel: Any, host: str) -> str:
    """Publiczny adres IP hosta; ValueError dla sieci wewnętrznych i naszych serwerów."""
    found = _addresses(host)
    if not found:
        raise ValueError(t("bank.no_such_host", host=host))
    for address in found:
        ip = ipaddress.ip_address(address)
        ip = getattr(ip, "ipv4_mapped", None) or ip
        if not ip.is_global or ip.is_multicast:
            raise ValueError(t("bank.private_host", host=host))
    ours = [guest.public_host(node) for node in panel.db.fetchall("SELECT * FROM nodes")]
    ours += [row["public_host"] for row in panel.db.fetchall("SELECT public_host FROM gateway")]
    for own in {str(h) for h in ours if h}:
        if found & _addresses(own.strip("[]")):
            raise ValueError(t("bank.private_host", host=host))
    return sorted(found, key=lambda a: (":" in a, a))[0]  # najpierw IPv4: nie każdy węzeł ma IPv6


def parse_form(panel: Any, user: dict[str, Any], form: Any, existing: dict[str, Any] | None = None) -> dict[str, Any]:
    """Połączenie wpisane przez konto: zawsze zewnętrzny serwer i tylko węzeł, na którym konto coś ma."""
    if existing and existing.get("container"):  # bazę w kontenerze założył administrator
        raise ValueError(t("bank.managed"))
    if not existing and len(own_connections(panel, user)) >= MAX_OWN:
        raise ValueError(t("bank.too_many", count=MAX_OWN))
    nodes = {str(n["id"]) for n in nodes_for(panel, user)}
    data = {key: form.get(key) for key in ("name", "host", "port", "username", "password", "dbname", "ssl", "clear_password")}
    data["node_id"] = str(form.get("node_id") or "") if str(form.get("node_id") or "") in nodes else next(iter(nodes), "")
    values = databases.parse_form(panel, {**data, "kind": "remote"}, existing)
    if values["ssl"] == "verify":  # do węzła idzie adres IP, więc nazwy z certyfikatu nie ma z czym porównać
        values["ssl"] = "require"
    public_address(panel, values["host"])
    return {**values, "owner_id": user["id"]}


def guarded(panel: Any, source: databases.Source) -> databases.Source:
    if source.kind == "remote":
        source.extra["host"] = source.target["host"]
        source.target["host"] = public_address(panel, source.target["host"])
    return source


async def resolve(panel: Any, user: dict[str, Any], key: str) -> databases.Source:
    """Źródło konta po kluczu; cudze i nieistniejące wyglądają tak samo (LookupError)."""
    if match := databases.KEY_CONN.match(key or ""):
        row = own_connection(panel, user, int(match.group(1)))
        return await asyncio.to_thread(guarded, panel, databases.connection_source(panel, row))
    if key not in {item["key"] for item in await own_containers(panel, user)}:
        raise LookupError(t("db.err_missing"))
    return databases.resolve(panel, key)


# --- nowa baza na serwerze -------------------------------------------------------------------------------


async def create_database(panel: Any, source: databases.Source, name: str, owner_id: int | None) -> int:
    """Baza, jej konto i wygenerowane hasło na wskazanym serwerze; zapisuje połączenie i zwraca jego numer."""
    name = name.strip()
    if not NAME.match(name) or name.lower() in databases.SYSTEM_DATABASES | {"root", "test"}:
        raise ValueError(t("bank.bad_name"))
    if owner_id and not panel.db.get("users", owner_id):
        raise ValueError(t("msg.no_user"))
    password = secrets.token_urlsafe(24)
    grant = name.replace("_", "\\_")  # w GRANT podkreślnik to „dowolny znak”: bez tego konto `a_b` weszłoby też do bazy `axb`
    steps = [
        (f"CREATE DATABASE `{name}` CHARACTER SET utf8mb4", None),
        (f"CREATE USER '{name}'@'%' IDENTIFIED BY '{password}'", f"DROP DATABASE `{name}`"),
        (f"GRANT ALL PRIVILEGES ON `{grant}`.* TO '{name}'@'%'", f"DROP USER '{name}'@'%'; DROP DATABASE `{name}`"),
    ]
    for sql, undo in steps:
        result = await databases.call(panel, source, "query", timeout=60, sql=sql)
        if result.get("error"):
            if undo:
                await databases.call(panel, source, "query", timeout=60, sql=undo)
            raise ValueError(str(result["error"]).replace(password, "…"))
    target = source.target
    return databases.create(panel, {
        "name": name, "app_id": None, "node_id": source.node["id"], "endpoint": target.get("ep") or "local", "container": target.get("container"),
        "host": target.get("host"), "port": target.get("port"), "ssl": target.get("ssl") or "", "username": name, "dbname": name,
        "password": panel.sealer.seal(password), "owner_id": owner_id,
    })  # fmt: skip


def login(panel: Any, row: dict[str, Any]) -> dict[str, Any]:
    """Dane do wpisania w aplikacji (strona WordPressa, skrypt PHP itd.)."""
    return {"host": row.get("container") or row.get("host"), "port": int(row.get("port") or 3306), "user": row.get("username") or "",
            "password": panel.sealer.unseal(row.get("password")) or "", "dbname": row.get("dbname") or "", "container": bool(row.get("container"))}  # fmt: skip


def forget_user(panel: Any, user_id: int) -> None:
    """Usunięte konto: bazy zostają, przejmuje je administrator."""
    panel.db.execute("UPDATE db_connections SET owner_id = NULL WHERE owner_id = ?", [user_id])
