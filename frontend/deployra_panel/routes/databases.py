"""Przeglądarka baz MySQL/MariaDB, PostgreSQL i MongoDB (jak phpMyAdmin): lista połączeń, przeglądanie tabel, konsola SQL, bazy aplikacji."""

from __future__ import annotations

import json
import math
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request

from deployra_common.i18n import tr

from ..context import Panel, get_panel
from ..deps import current_user, require
from ..i18n import t
from ..permissions import Permission, has
from ..services import bank, databases, deploy, quick_db, resources
from ..web import redirect, refresh, render, safe_next, toast, toast_headers

router = APIRouter(dependencies=[Depends(current_user)])
VIEW = Depends(require(Permission.ALLOW_DATABASES))
WRITE = Depends(require(Permission.ALLOW_DATABASES_WRITE))
PER_PAGE = (25, 50, 100, 200)
TABS = ("rows", "structure", "sql")
EDIT_SINCE = (5, 2, 0)
EDITABLE = ("mysql", "postgres", "sqlite")  # sqlite: baza pokazowa


def _nodes(panel: Panel) -> list[dict]:
    return panel.db.fetchall("SELECT id, name FROM nodes WHERE status = 'paired' ORDER BY name")


def _apps(panel: Panel) -> list[dict]:
    return panel.db.fetchall("SELECT id, name, node_id FROM apps ORDER BY name")


def _owners(panel: Panel) -> list[dict]:
    return panel.db.fetchall("SELECT id, email FROM users ORDER BY email")


@router.get("/databases")
def databases_page(request: Request, panel: Panel = Depends(get_panel), user: dict = VIEW):
    nodes = panel.db.fetchall("SELECT * FROM nodes WHERE status = 'paired' ORDER BY name")
    return render(request, "databases/list.html", title=t("db.title"), connections=databases.with_reach(panel, databases.connections(panel)), nodes=nodes,
                  apps=_apps(panel), owners=_owners(panel), preset={}, engines=quick_db.ENGINES, picks=resources.suggest(nodes))  # fmt: skip


@router.post("/databases/quick")
async def quick_database(request: Request, panel: Panel = Depends(get_panel), user: dict = WRITE, _: dict = Depends(require(Permission.ALLOW_DEPLOYMENT))):
    """Nowy serwer bazy jednym kliknięciem: losowy login i hasło, wpis w banku i wdrożenie."""
    from .apps import start_deploy

    form = await request.form()
    node = panel.node(_int(form.get("node_id"), 0))
    if not node or node["status"] != "paired":
        raise ValueError(t("msg.pick_paired_node"))
    owner = panel.db.get("users", _int(form.get("owner_id"), 0)) if form.get("owner_id") else None
    if form.get("owner_id") and not owner:
        raise ValueError(t("msg.no_user"))
    backup = bool(form.get("backup")) and has(user, Permission.ALLOW_RISKY_SETTINGS)
    app_id, conn_id = quick_db.create(panel, node, str(form.get("engine") or ""), str(form.get("name") or ""), _int(form.get("memory_mb"), 0) or None,
                                      owner, bool(form.get("outside")), backup)  # fmt: skip
    app = panel.db.get("apps", app_id)
    panel.db.update("apps", app_id, last_job=start_deploy(panel, app).id)
    return redirect(request, f"/databases?login={conn_id}#c{conn_id}", t("quickdb.created"))


@router.get("/databases/discovered")
async def discovered(request: Request, panel: Panel = Depends(get_panel), user: dict = VIEW):
    items = await databases.discovered(panel)
    apps = {row["slug"]: row for row in panel.db.fetchall("SELECT a.id, a.slug, a.name, u.email AS owner FROM apps a LEFT JOIN users u ON u.id = a.owner_id")}
    for item in items:
        item["panel_app"] = apps.get(item.get("app") or "") or apps.get(item.get("stack") or "")
    return render(request, "databases/_discovered.html", items=items, home="/databases")


# --- połączenia ----------------------------------------------------------------------------------------


async def _values(panel: Panel, form: Any, existing: dict | None = None) -> dict:
    values = databases.parse_form(panel, form, existing)
    env_key = str(form.get("env_password") or "")
    if "password" not in values or values["password"] is None:
        if env_key and values.get("app_id") and not form.get("password"):  # hasło z podpowiedzi: ze zmiennych aplikacji, nie z formularza
            app = panel.db.get("apps", values["app_id"])
            secret = databases.env_password(await databases.app_env(panel, app), env_key)
            if secret:
                values["password"] = panel.sealer.seal(secret)
    if "owner_id" in form:  # wybór jest tylko na liście; formularz przy aplikacji nie zmienia właściciela
        owner = _int(form.get("owner_id"), 0)
        if owner and not panel.db.get("users", owner):
            raise ValueError(t("msg.no_user"))
        values["owner_id"] = owner or None
    return values


def _next(form: Any, fallback: str) -> str:
    return safe_next(str(form.get("next") or ""), fallback)


@router.post("/databases/connections")
async def create_connection(request: Request, panel: Panel = Depends(get_panel), user: dict = WRITE):
    form = await request.form()
    conn_id = databases.create(panel, await _values(panel, form))
    return redirect(request, _next(form, f"/databases/c{conn_id}"), t("db.saved"))


@router.post("/databases/connections/test")
async def test_connection(request: Request, panel: Panel = Depends(get_panel), user: dict = WRITE):
    form = await request.form()
    existing = databases.get(panel, int(form["conn_id"])) if str(form.get("conn_id") or "").isdigit() else None
    values = await _values(panel, form, existing)
    if existing and "password" not in values:
        values["password"] = existing.get("password")
    source = databases.connection_source(panel, {"id": 0, **values})
    try:
        data = await databases.call(panel, source, "overview", timeout=30)
    except databases.DbError as exc:
        return toast(t("db.test_failed", error=str(exc)), "err")
    return toast(t("db.test_ok", version=data.get("version", "?"), user=data.get("user", "?")))


@router.post("/databases/connections/{conn_id}")
async def update_connection(conn_id: int, request: Request, panel: Panel = Depends(get_panel), user: dict = WRITE):
    form = await request.form()
    existing = databases.get(panel, conn_id)
    databases.update(panel, conn_id, await _values(panel, form, existing))
    return redirect(request, _next(form, f"/databases/c{conn_id}"), t("db.saved"))


@router.post("/databases/connections/{conn_id}/delete")
async def delete_connection(conn_id: int, request: Request, panel: Panel = Depends(get_panel), user: dict = WRITE):
    form = await request.form()
    databases.delete(panel, conn_id)
    return redirect(request, _next(form, "/databases"), t("db.deleted"))


@router.post("/databases/connections/{conn_id}/link")
async def link_connection(conn_id: int, request: Request, panel: Panel = Depends(get_panel), user: dict = WRITE):
    """Baza, która jest już w banku, dla kolejnej aplikacji."""
    form = await request.form()
    app_id = _int(form.get("app_id"), 0)
    databases.link(panel, conn_id, app_id)
    problem = databases.unreachable(panel, databases.get(panel, conn_id), panel.db.get("apps", app_id))
    return redirect(request, _next(form, "/databases"), problem or t("db.linked"), "warn" if problem else "ok")


@router.post("/databases/connections/{conn_id}/unlink")
async def unlink_connection(conn_id: int, request: Request, panel: Panel = Depends(get_panel), user: dict = WRITE):
    form = await request.form()
    databases.unlink(panel, conn_id, _int(form.get("app_id"), 0))
    return redirect(request, _next(form, "/databases"), t("db.unlinked"))


@router.post("/databases/connections/{conn_id}/login")
def connection_login(conn_id: int, request: Request, panel: Panel = Depends(get_panel), user: dict = WRITE):
    return render(request, "databases/_login.html", login=bank.login(panel, databases.get(panel, conn_id)))


# --- przeglądarka ------------------------------------------------------------------------------------------


def _int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _source(panel: Panel, key: str) -> databases.Source:
    try:
        return databases.resolve(panel, key)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc


def _app_context(panel: Panel, source: databases.Source, app_param: str) -> dict | None:
    app_id = _int(app_param, 0)
    if not app_id and source.app_id and len(databases.app_ids(panel, source.conn["id"])) < 2:  # wspólna baza nie jest „bazą aplikacji X”
        app_id = source.app_id
    return panel.db.get("apps", app_id) if app_id else None


def _editing(source: databases.Source, state: dict, overview: dict, tables: list[dict] | None, rows: dict | None) -> dict[str, Any]:
    """Co wolno zmienić w oglądanej tabeli; `why`: powód, gdy nie da się zmieniać wierszy, `keys`: klucze do wskazania wierszy."""
    out: dict[str, Any] = {"rows": False, "add": False, "why": "", "keys": []}
    if not rows or overview.get("dialect") not in EDITABLE:
        return out
    if not deploy.node_since(source.node, EDIT_SINCE):
        out["why"] = t("guest.old_node", version=".".join(map(str, EDIT_SINCE)))
    elif any(d["system"] for d in overview.get("databases") or [] if d["name"] == state["db"]):
        out["why"] = tr("node.db.edit_system")
    elif any(x["view"] for x in tables or [] if x["name"] == state["table"]):
        out["why"] = tr("node.db.edit_view")
    else:
        keys = rows.get("keys") or [None] * len(rows["rows"])
        out.update(add=True, rows=bool(rows.get("primary")), why="" if rows.get("primary") else tr("node.db.no_key"),
                   keys=[key and {"json": json.dumps(key, ensure_ascii=False), "label": _row_label(key)} for key in keys])  # fmt: skip
    return out


def _row_label(key: dict[str, Any]) -> str:
    text = ", ".join(f"{name} = {'0x' + value['hex'] if isinstance(value, dict) else value}" for name, value in key.items())
    return text if len(text) <= 120 else text[:119] + "…"


async def browser_page(request: Request, panel: Panel, source: databases.Source, home: str, can_write: bool, app: dict | None = None):
    """Widok przeglądarki dla administratora (`/databases`) i konta (`/bank`): różnią się adresem i tym, skąd wzięło się źródło."""
    q = request.query_params
    db, table = q.get("db") or "", q.get("table") or ""
    tab = q.get("tab") if q.get("tab") in TABS else "rows"
    per_page = _int(q.get("per"), 50) if _int(q.get("per"), 50) in PER_PAGE else 50
    state = {"db": db, "table": table, "tab": tab if table or tab == "sql" else "", "page": max(1, _int(q.get("page"), 1)), "per": per_page,
             "order": q.get("order") or "", "dir": "desc" if q.get("dir") == "desc" else "", "col": q.get("col") or "", "q": q.get("q") or "",
             "sys": "1" if q.get("sys") else "", "app": q.get("app") or ""}  # fmt: skip
    base = f"{home}/{source.key}"

    def link(**changes: Any) -> str:
        merged = {**state, **changes}
        if merged.get("page") == 1:
            merged["page"] = ""
        if merged.get("per") == 50:
            merged["per"] = ""
        params = {k: v for k, v in merged.items() if v not in ("", None)}
        return base + ("?" + urlencode(params) if params else "")

    mode = "none" if tab == "sql" else ("structure" if tab == "structure" else "rows")
    data: dict[str, Any] = {}
    error = ""
    try:
        data = await databases.call(
            panel, source, "view", db=db or None, table=table or None, mode=mode, page=state["page"], per_page=per_page,
            order=state["order"] or None, desc=state["dir"] == "desc", column=state["col"] or None, search=state["q"] or None,
        )  # fmt: skip
        error = data.get("error") or ""
    except databases.DbError as exc:
        error = str(exc)
    overview = data.get("overview") or {}
    rows = data.get("rows")
    pages = max(1, math.ceil((rows or {}).get("total", 0) / per_page)) if rows else 1
    postgres = overview.get("dialect") == "postgres"
    default_sql = f"SELECT * FROM {_quoted(table, postgres)} LIMIT 100;" if table else ""
    if overview.get("dialect") == "mongodb":
        default_sql = f"db.getCollection({json.dumps(table, ensure_ascii=False)}).find({{}}).limit(100)" if table else "show collections"
    return render(
        request, "databases/browser.html", title=table or db or source.title, source=source, base=base, state=state, link=link,
        overview=overview, databases=overview.get("databases") or [], tables=data.get("tables"), rows=rows, structure=data.get("structure"),
        pages=pages, per_options=PER_PAGE, error=error, app=app, default_sql=default_sql, system_names=databases.SYSTEM_DATABASES, home=home,
        can_write=can_write, owners=_owners(panel) if can_write and home == "/databases" else [],
        edit=_editing(source, state, overview, data.get("tables"), rows) if can_write else {"rows": False, "add": False, "why": "", "keys": []},
    )  # fmt: skip


async def row_action(request: Request, panel: Panel, source: databases.Source, op: str):
    """Okno edycji wartości, zapis, nowy wiersz i usunięcie; wspólne dla `/databases` i `/bank`."""
    if op not in ("form", "update", "insert", "delete"):
        raise HTTPException(404, t("db.err_missing"))
    if not deploy.node_since(source.node, EDIT_SINCE):
        raise ValueError(t("guest.old_node", version=".".join(map(str, EDIT_SINCE))))
    form = await request.form()
    where = {"db": str(form.get("db") or ""), "table": str(form.get("table") or "")}
    try:
        if op == "insert":
            await databases.call(panel, source, "row/insert", **where, values=_new_values(form))
            return redirect(request, _next(form, f"{'/bank' if request.url.path.startswith('/bank/') else '/databases'}/{source.key}"), t("db.row_added"))
        key = _row_key(form)
        if op == "delete":
            await databases.call(panel, source, "row/delete", **where, key=key)
            return toast(t("db.row_deleted"))
        column = str(form.get("column") or "")
        if op == "form":
            data = await databases.call(panel, source, "row/get", **where, key=key, column=column)
            value = data.get("value")
            crlf = bool(value) and "\r\n" in value and value.count("\n") == value.count("\r\n")  # pole tekstowe zamieni końce linii na \n
            return render(request, "databases/_row_form.html", **where, base=request.url.path.removesuffix("/form"), key=json.dumps(key, ensure_ascii=False),
                          column=data["column"], data=data, value=value, crlf=crlf)  # fmt: skip
        if not form.get("null") and "value" not in form:
            raise ValueError(t("msg.bad_data"))
        text = None if form.get("null") else _lines(form.get("value"), bool(form.get("crlf")))
        saved = await databases.call(panel, source, "row/update", **where, key=key, column=column, value=text, null=text is None)
    except databases.DbError as exc:
        return toast(str(exc), "err", status=400)
    if saved.get("reload"):  # zmienił się klucz wiersza
        return refresh(t("db.row_saved"))
    return render(request, "databases/_row_saved.html", value=saved.get("value"), headers=toast_headers(t("db.row_saved")))


def _row_key(form: Any) -> dict[str, Any]:
    try:
        key = json.loads(str(form.get("key") or ""))
    except ValueError:
        key = None
    if not isinstance(key, dict) or not key:
        raise ValueError(t("msg.bad_data"))
    return key


def _lines(value: Any, crlf: bool = False) -> str:
    text = str(value or "").replace("\r\n", "\n")
    return text.replace("\n", "\r\n") if crlf else text


def _new_values(form: Any) -> dict[str, str | None]:
    """Kolumny nowego wiersza: wpisana wartość albo NULL; „domyślna” pomija kolumnę i wartość daje serwer."""
    columns, modes, values = (form.getlist(name) for name in ("column", "mode", "value"))
    if not len(columns) == len(modes) == len(values) or set(modes) - {"value", "null", "default"}:
        raise ValueError(t("msg.bad_data"))
    return {str(name): None if mode == "null" else _lines(value) for name, mode, value in zip(columns, modes, values) if mode != "default"}


def _quoted(table: str, postgres: bool) -> str:
    if not postgres:
        return "`" + table.replace("`", "``") + "`"
    return ".".join('"' + part.replace('"', '""') + '"' for part in table.split(".", 1))  # tabela spoza `public` to schemat.tabela


async def sql_result(request: Request, panel: Panel, source: databases.Source):
    form = await request.form()
    sql = str(form.get("sql") or "").strip()
    if not sql:
        return toast(t("db.sql_empty"), "warn", status=400)
    max_rows = _int(form.get("max_rows"), 500)
    try:
        result = await databases.call(panel, source, "query", timeout=150, db=str(form.get("db") or "") or None, sql=sql,
                                      max_rows=max(1, min(max_rows, 1000)))  # fmt: skip
    except databases.DbError as exc:
        result = {"results": [], "error": str(exc), "elapsed": None}
    return render(request, "databases/_sql_result.html", result=result)


@router.get("/databases/{key}")
async def browser(key: str, request: Request, panel: Panel = Depends(get_panel), user: dict = VIEW):
    source = _source(panel, key)
    app = _app_context(panel, source, request.query_params.get("app") or "")
    return await browser_page(request, panel, source, "/databases", has(user, Permission.ALLOW_DATABASES_WRITE), app)


@router.post("/databases/{key}/sql")
async def run_sql(key: str, request: Request, panel: Panel = Depends(get_panel), user: dict = WRITE):
    return await sql_result(request, panel, _source(panel, key))


@router.post("/databases/{key}/row/{op}")
async def row(key: str, op: str, request: Request, panel: Panel = Depends(get_panel), user: dict = WRITE):
    return await row_action(request, panel, _source(panel, key), op)


@router.post("/databases/{key}/create")
async def create_database(key: str, request: Request, panel: Panel = Depends(get_panel), user: dict = WRITE):
    form = await request.form()
    try:
        conn_id = await bank.create_database(panel, _source(panel, key), str(form.get("name") or ""), _int(form.get("owner_id"), 0) or None)
    except databases.DbError as exc:
        return toast(str(exc), "err", status=400)
    return redirect(request, f"/databases?login={conn_id}#c{conn_id}", t("bank.created"))


# --- baza aplikacji -------------------------------------------------------------------------------------


@router.get("/apps/{app_id}/database")
async def app_database(app_id: int, request: Request, manage: str = "", panel: Panel = Depends(get_panel), user: dict = VIEW):
    app = panel.db.get("apps", app_id)
    if not app:
        raise HTTPException(404, t("msg.no_app"))
    sources, context = await databases.app_sources(panel, app)
    if len(sources) == 1 and not manage:
        return redirect(request, f"/databases/{sources[0].key}?app={app['id']}")
    suggestion = context["suggestion"] or {}
    choices = [c for c in databases.connections(panel) if app["id"] not in {a["id"] for a in c["apps"]}]
    found = next((c["id"] for c in choices if databases.same_place(c, suggestion, app["node_id"], context["ep"])), None)
    databases.with_reach(panel, [s.conn for s in sources if s.conn])
    preset = {"kind": suggestion.get("kind") or "remote", "node_id": app["node_id"], "endpoint": context["ep"], **suggestion} if suggestion else \
        {"kind": "remote", "node_id": app["node_id"], "endpoint": context["ep"]}  # fmt: skip
    return render(
        request, "databases/app.html", title=t("db.app_title"), app=app, sources=sources, context=context, suggestion=suggestion, choices=choices, found=found,
        preset=preset, nodes=_nodes(panel), apps=_apps(panel), home="/databases",
    )  # fmt: skip
