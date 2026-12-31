"""Przykładowy plugin Deployry: notatki przy aplikacjach i przypomnienia.

Pokazuje po kolei wszystko, co plugin może dodać do panelu. Zacznij od `setup()`, usuń to, czego nie potrzebujesz,
i zmień `id` w `plugin.json` razem z nazwą katalogu. Teksty są w `locales/`, ustawienia opisuje `plugin.json`.
"""

from __future__ import annotations

from typing import Any

from fastapi import Form, Request

from deployra_panel.web import toast

from .store import Store  # własne pliki pluginu importuje się z kropką

CHANGED = {"notes-changed": True}  # zdarzenie `<id>-changed`: karty pluginu i lista na stronie odświeżą się same


def setup(api) -> None:
    store = Store(api)

    def app_by(value: Any) -> dict[str, Any] | None:
        """Aplikacja po numerze albo skrócie (slug)."""
        if not value:
            return None
        app = api.panel.db.fetchone("SELECT id, name FROM apps WHERE id = ? OR slug = ?", [int(value) if str(value).isdigit() else 0, str(value)])
        if not app:
            raise ValueError(api.t("no_app"))
        return app

    # 1. Strona w menu. Bez `permission` otworzyłoby ją każde konto panelu, także bez żadnych uprawnień.
    router = api.router(permission="ALLOW_DEPLOYMENT")
    api.add_nav("title", "/plugins/notes", "sticky", permission="ALLOW_DEPLOYMENT")

    @router.get("")
    def page(request: Request):
        apps = api.panel.db.fetchall("SELECT id, name FROM apps ORDER BY name")
        return api.render(request, "page.html", title=api.t("title"), notes=store.all(), apps=apps)

    @router.get("/list")
    def items(request: Request):
        return api.render(request, "_list.html", notes=store.all())

    @router.post("/add")
    def add(request: Request, text: str = Form(""), due: str = Form(""), app: str = Form("")):
        store.add(text, due, app_by(app), request.state.user["email"])  # ValueError panel sam pokaże jako czerwony komunikat
        return toast(api.t("added"), extra=CHANGED)

    @router.post("/{note_id}/delete")
    def delete(note_id: str):
        store.delete(lambda n: n["id"] != note_id)
        return toast(api.t("deleted"), extra=CHANGED)

    # 2. Karty: na stronie aplikacji i na pulpicie. None chowa kartę.
    def app_card(request: Request, app: dict[str, Any]):
        return api.render(request, "app_card.html", app=app, notes=[n for n in store.all() if n["app_id"] == app["id"]])

    def dashboard_card(request: Request):
        coming = store.coming(api.setting("days_before")) if api.setting("dashboard") else []
        return api.render(request, "_list.html", notes=coming) if coming else None

    api.add_card("app", app_card, "title", "sticky", permission="ALLOW_DEPLOYMENT")
    api.add_card("dashboard", dashboard_card, "coming", "alarm", permission="ALLOW_DEPLOYMENT")

    # 3. Praca w tle: co pół godziny sprawdza terminy.
    def remind() -> None:
        due = [n for n in store.coming(api.setting("days_before")) if not n["reminded"]]
        for note in due:
            api.notify(api.t("reminder", text=note["text"][:200], due=note["due"]), "warn")
        if due:
            store.reminded({n["id"] for n in due})

    api.every(30, remind)

    # 4. Zdarzenia panelu: notatki znikają razem z aplikacją.
    api.on("app.removed", lambda event, data: store.delete(lambda n: n["app_id"] != data["app"]["id"]))

    # 5. Adres dla innych programów, np. CI albo skrótu w telefonie: POST {"text": "…", "due": "2027-01-31", "app": "sklep"}
    def from_hook(data: Any) -> dict[str, Any]:
        data = data if isinstance(data, dict) else {"text": data}
        return {"id": store.add(data.get("text"), data.get("due"), app_by(data.get("app")), "webhook")["id"]}

    api.on_hook("add", from_hook, "hook")

    # 6. Narzędzia dla AI (MCP i asystent w panelu). Opisy czyta model, więc są po angielsku i konkretne.
    def ai_add(args: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
        return store.add(args.get("text"), args.get("due"), app_by(args.get("app")), user["email"])

    api.add_tool("list", "List the notes and reminders kept in the panel, with the app they belong to and the due date.",
                 lambda args, user: store.all(), permission="ALLOW_DEPLOYMENT")  # fmt: skip
    api.add_tool("add", "Add a note, optionally attached to an app and with a due date the panel will remind about.", ai_add, {
        "type": "object",
        "properties": {
            "text": {"type": "string", "description": "Note text"},
            "app": {"type": "string", "description": "App id or slug"},
            "due": {"type": "string", "description": "Due date, YYYY-MM-DD"},
        },
        "required": ["text"],
    }, permission="ALLOW_DEPLOYMENT")  # fmt: skip
