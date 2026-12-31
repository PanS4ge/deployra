"""Projekty: aplikacje, stacki i połączenia z bazami zebrane pod jedną nazwą, z dostępem dla kont.

Konto „tylko przypisane serwery” dodane do projektu dostaje jego aplikacje, także te dodane później. Robią to zwykłe
przypisania (`grants`) z numerem projektu, które `sync` dopisuje i usuwa, więc reszta panelu nie musi znać projektów.
Przypisanie nadane osobno ma pierwszeństwo: projekt go nie zmienia ani nie usuwa.
"""

from __future__ import annotations

from typing import Any

from deployra_common.jobs import Job, JobFailed

from ..db import now
from ..i18n import t
from . import access, power, relay, resources, stack_rows

APP, STACK, DB = "app", "stack", "db"
TABLES = {APP: "apps", STACK: "stacks", DB: "db_connections"}
COLORS = {"violet": "#8b5cf6", "blue": "#3b82f6", "teal": "#14b8a6", "green": "#22c55e", "amber": "#f59e0b", "red": "#ef4444", "pink": "#ec4899", "gray": "#94a3b8"}
ACTIONS = ("start", "stop", "restart")
NAME_MAX = 60


# --- projekt ---------------------------------------------------------------------------------------------


def get(panel: Any, project_id: int) -> dict[str, Any]:
    row = panel.db.get("projects", project_id)
    if not row:
        raise LookupError(t("projects.missing"))
    return row


def save(panel: Any, project_id: int | None, name: str, color: str = "", note: str = "") -> int:
    name = " ".join(name.split())
    if not name or len(name) > NAME_MAX:
        raise ValueError(t("projects.need_name"))
    clash = panel.db.fetchone("SELECT id FROM projects WHERE name = ?", [name])
    if clash and clash["id"] != project_id:
        raise ValueError(t("projects.name_taken", name=name))
    values = {"name": name, "color": color if color in COLORS else next(iter(COLORS)), "note": note.strip()[:500]}
    if project_id is None:
        return panel.db.insert("projects", created_at=now(), **values)
    get(panel, project_id)
    panel.db.update("projects", project_id, **values)
    return project_id


def delete(panel: Any, project_id: int) -> None:
    """Znika sam projekt i dostęp, który z niego wynikał. Aplikacje, stacki i bazy zostają."""
    for sql in ("DELETE FROM project_items WHERE project_id = ?", "DELETE FROM project_members WHERE project_id = ?", "DELETE FROM grants WHERE project_id = ?"):
        panel.db.execute(sql, [project_id])
    panel.db.delete("projects", project_id)  # token do tego projektu zostaje na liście, ale nie widzi już żadnej aplikacji


def listing(panel: Any) -> list[dict[str, Any]]:
    """Wszystkie projekty z liczbą rzeczy, stanem aplikacji i zużyciem."""
    apps = {a["id"]: a for a in panel.db.all("apps")}
    out = {p["id"]: {**p, "hex": COLORS.get(p["color"], COLORS["gray"]), "apps": [], "stacks": 0, "dbs": 0, "members": 0, "cpu": 0.0, "mem": 0} for p in panel.db.fetchall("SELECT * FROM projects ORDER BY name")}
    for row in panel.db.fetchall("SELECT * FROM project_items"):
        project = out.get(row["project_id"])
        if not project:
            continue
        if row["kind"] == APP:
            if app := apps.get(row["item_id"]):
                usage = resources.app_usage(app) or {}
                project["apps"].append(app)
                project["cpu"] += usage.get("cpu") or 0
                project["mem"] += usage.get("mem") or 0
        else:
            project["stacks" if row["kind"] == STACK else "dbs"] += 1
    for row in panel.db.fetchall("SELECT project_id, COUNT(*) AS n FROM project_members GROUP BY project_id"):
        if row["project_id"] in out:
            out[row["project_id"]]["members"] = row["n"]
    return list(out.values())


def names(panel: Any) -> list[dict[str, Any]]:
    """Do list wyboru."""
    return [{**p, "hex": COLORS.get(p["color"], COLORS["gray"])} for p in panel.db.fetchall("SELECT id, name, color FROM projects ORDER BY name")]


# --- co należy do projektu -------------------------------------------------------------------------------


def of_kind(panel: Any, kind: str) -> dict[int, int]:
    """Numer aplikacji (stacka, bazy) → numer projektu."""
    return {row["item_id"]: row["project_id"] for row in panel.db.fetchall("SELECT item_id, project_id FROM project_items WHERE kind = ?", [kind])}


def of(panel: Any, kind: str, item_id: int) -> dict[str, Any] | None:
    row = panel.db.fetchone("SELECT p.* FROM project_items i JOIN projects p ON p.id = i.project_id WHERE i.kind = ? AND i.item_id = ?", [kind, item_id])
    return {**row, "hex": COLORS.get(row["color"], COLORS["gray"])} if row else None


def app_ids(panel: Any, project_id: int) -> list[int]:
    return [row["item_id"] for row in panel.db.fetchall("SELECT item_id FROM project_items WHERE kind = ? AND project_id = ? ORDER BY item_id", [APP, project_id])]


def rows(panel: Any, project_id: int, kind: str) -> list[dict[str, Any]]:
    table = TABLES[kind]
    return panel.db.fetchall(f"SELECT x.* FROM {table} x JOIN project_items i ON i.item_id = x.id AND i.kind = ? WHERE i.project_id = ? ORDER BY x.name", [kind, project_id])


def assign(panel: Any, kind: str, item_id: int, project_id: int | None) -> None:
    """Przenosi rzecz do projektu (None: poza projekty) i od razu poprawia dostęp kont obu projektów."""
    if kind not in TABLES or not panel.db.get(TABLES[kind], item_id):
        raise ValueError(t("projects.missing_item"))
    if project_id is not None:
        get(panel, project_id)
    before = panel.db.fetchone("SELECT project_id FROM project_items WHERE kind = ? AND item_id = ?", [kind, item_id])
    if (before or {}).get("project_id") == project_id:
        return
    panel.db.execute("DELETE FROM project_items WHERE kind = ? AND item_id = ?", [kind, item_id])
    if project_id is not None:
        panel.db.insert("project_items", kind=kind, item_id=item_id, project_id=project_id)
    if kind == APP:
        for affected in {(before or {}).get("project_id"), project_id} - {None}:
            sync(panel, affected)


def from_form(panel: Any, app_id: int, form: Any) -> None:
    """Pole „Projekt” z formularza aplikacji. Bez pola (np. nie ma jeszcze projektów) nic się nie zmienia."""
    if "project_id" not in form:
        return
    value = str(form.get("project_id") or "")
    if value and not (value.isdigit() and panel.db.get("projects", int(value))):
        return  # projekt usunięto w innej karcie, a aplikacja i tak ma się zapisać
    assign(panel, APP, app_id, int(value) if value else None)


def follow(panel: Any, source_app_id: int, app_id: int) -> None:
    """Klon i podgląd pull requesta trafiają do projektu oryginału."""
    if project := of(panel, APP, source_app_id):
        assign(panel, APP, app_id, project["id"])


def forget(panel: Any, kind: str, item_id: int) -> None:
    panel.db.execute("DELETE FROM project_items WHERE kind = ? AND item_id = ?", [kind, item_id])


# --- dostęp kont -------------------------------------------------------------------------------------------


def members(panel: Any, project_id: int) -> list[dict[str, Any]]:
    return panel.db.fetchall("SELECT m.user_id, m.perms, u.email, u.name, u.scoped FROM project_members m JOIN users u ON u.id = m.user_id WHERE m.project_id = ? ORDER BY u.email", [project_id])


def set_member(panel: Any, actor: dict[str, Any], project_id: int, user_id: int, perms: str) -> None:
    get(panel, project_id)
    if not panel.db.get("users", user_id):
        raise ValueError(t("msg.no_user"))
    perms = access.clean_perms(perms, "app")
    row = panel.db.fetchone("SELECT perms FROM project_members WHERE project_id = ? AND user_id = ?", [project_id, user_id])
    access.check_grantable(actor, "".join(p for p in perms if p not in (row or {}).get("perms", "")))
    if row:
        panel.db.execute("UPDATE project_members SET perms = ? WHERE project_id = ? AND user_id = ?", [perms, project_id, user_id])
    else:
        panel.db.insert("project_members", project_id=project_id, user_id=user_id, perms=perms)
    sync(panel, project_id)


def remove_member(panel: Any, project_id: int, user_id: int) -> None:
    panel.db.execute("DELETE FROM project_members WHERE project_id = ? AND user_id = ?", [project_id, user_id])
    sync(panel, project_id)


def sync(panel: Any, project_id: int) -> None:
    """Przypisania z projektu = konta × aplikacje, bez tych, które konto ma nadane osobno."""
    apps = app_ids(panel, project_id)
    wanted = {(m["user_id"], app_id): access.clean_perms(m["perms"], "app") for m in members(panel, project_id) for app_id in apps}
    for own in panel.db.fetchall("SELECT user_id, app_id FROM grants WHERE kind = 'app' AND project_id IS NULL"):
        wanted.pop((own["user_id"], own["app_id"]), None)
    for row in panel.db.fetchall("SELECT id, user_id, app_id, perms FROM grants WHERE project_id = ?", [project_id]):
        perms = wanted.pop((row["user_id"], row["app_id"]), None)
        if perms is None:
            panel.db.delete("grants", row["id"])
        elif perms != row["perms"]:
            panel.db.update("grants", row["id"], perms=perms)
    for (user_id, app_id), perms in wanted.items():
        panel.db.insert("grants", user_id=user_id, kind="app", app_id=app_id, perms=perms, project_id=project_id, created_at=now())


def resync(panel: Any, app_id: int | None) -> None:
    """Po dodaniu albo usunięciu osobnego przypisania: projekt oddaje je albo przejmuje z powrotem."""
    if app_id and (project := of(panel, APP, app_id)):
        sync(panel, project["id"])


# --- wszystko naraz ------------------------------------------------------------------------------------------


async def run_all(panel: Any, job: Job, project_id: int, action: str) -> dict[str, int]:
    """Start, stop albo restart całego projektu. Błąd jednej rzeczy nie zatrzymuje pozostałych."""
    if action not in ACTIONS:
        raise JobFailed(t("msg.bad_data"))
    done = failed = 0
    things = [(APP, row) for row in rows(panel, project_id, APP) if row["status"] != "new"] + [(STACK, row) for row in rows(panel, project_id, STACK)]
    for kind, row in things:
        try:
            node = panel.node(row["node_id"])
            if not node or node["status"] != "paired":
                raise JobFailed(t("msg.node_not_responding"))
            if kind == APP:
                await power.run(panel, row, action)
            else:
                await relay.start_and_follow(panel.node_client(node), stack_rows.api(row, f"/{action}"), {}, job, "  ")
            job.log(f"✔ {row['name']}")
            done += 1
        except Exception as exc:  # noqa: BLE001 — powód trafia do logu zadania
            job.log(f"✘ {row['name']}: {getattr(exc, 'detail', None) or exc or type(exc).__name__}")
            failed += 1
    if failed:
        raise JobFailed(t("projects.some_failed", done=done, failed=failed))
    return {"done": done}
