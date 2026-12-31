import io
import json
import re
import shutil
import time
import zipfile
from datetime import date, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from deployra_common.passwords import hash_password
from deployra_panel import plugins
from deployra_panel.i18n import catalog
from deployra_panel.permissions import Permission
from deployra_panel.services.mcp_server import registry

EXAMPLES = Path(__file__).resolve().parents[2] / "examples" / "plugins"

DEMO_CODE = '''
from fastapi import Request

received = []


def setup(api):
    router = api.router()
    api.add_nav("title", "/plugins/demo", "stars")
    api.on("app.deployed", lambda event, data: received.append((event, data)))
    api.add_app_template({"id": "echo", "name": "Echo", "image": "ealen/echo-server", "container_port": 80, "env": {"KEY": "${RANDOM}"}})

    @router.get("")
    def page(request: Request):
        return api.render(request, "page.html", title=api.t("title"), value=api.setting("value", "none"))
'''


def write_plugin(root: Path, plugin_id: str, manifest: dict | None = None, code: str | None = None, files: dict | None = None) -> Path:
    path = root / plugin_id
    path.mkdir(parents=True)
    (path / "plugin.json").write_text(json.dumps({"id": plugin_id, "name": plugin_id.title(), **(manifest or {})}), encoding="utf-8")
    if code is not None:
        (path / "plugin.py").write_text(code, encoding="utf-8")
    for name, content in (files or {}).items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(content, encoding="utf-8")
    return path


def demo(root: Path) -> Path:
    return write_plugin(root, "demo", {"entry": "plugin.py"}, DEMO_CODE, {
        "templates/page.html": '{% extends "base.html" %}{% block content %}<p id="demo">{{ t("plugin.demo.hello", value=value) }}</p>{% endblock %}',
        "locales/pl.json": json.dumps({"plugin": {"demo": {"title": "Demo PL", "hello": "Cześć {value}"}}}),
        "locales/en.json": json.dumps({"plugin": {"demo": {"title": "Demo EN", "hello": "Hello {value}"}}}),
        "static/hello.txt": "static ok",
    })  # fmt: skip


def zip_bytes(entries: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, content in entries.items():
            zf.writestr(name, content)
    return buffer.getvalue()


def add_node(panel) -> None:
    panel.db.insert("nodes", name="dom", transport="direct", api_url="http://10.0.0.2:2750", status="paired")


def test_builtin_catalog_fills_the_wizard(admin):
    add_node(admin.app.state.panel)
    page = admin.get("/settings/plugins").text
    assert "Katalog aplikacji" in page and "wbudowany" in page

    wizard = admin.get("/apps/new").text
    assert "MariaDB" in wizard and "apps-catalog:postgres" in wizard and "apps-catalog:minecraft" not in wizard

    prefilled = admin.get("/apps/new?template=apps-catalog:postgres").text
    assert "postgres:17-alpine" in prefilled and 'name="env_key" value="POSTGRES_PASSWORD"' in prefilled and "${RANDOM}" not in prefilled

    redis = admin.app.state.panel.plugins.app_template("apps-catalog:redis")
    assert redis["kind"] == "compose" and "${REDIS_PASSWORD}" in redis["source"]["compose"]
    password = redis["env"].strip().split("=", 1)[1]
    assert len(password) >= 24 and "RANDOM" not in password
    assert admin.app.state.panel.plugins.app_template("apps-catalog:nope") is None


def test_disabling_builtin_hides_templates(admin):
    add_node(admin.app.state.panel)
    assert admin.post("/settings/plugins/apps-catalog/disable").status_code == 204
    assert "MariaDB" not in admin.get("/apps/new").text
    assert admin.get("/apps/new?template=apps-catalog:gitea").status_code == 200  # nieznany szablon = pusty kreator
    assert admin.post("/settings/plugins/apps-catalog/delete").status_code == 400  # wbudowanego nie usuwamy
    admin.post("/settings/plugins/apps-catalog/enable")
    assert "MariaDB" in admin.get("/apps/new").text


def test_code_plugin_lifecycle(admin, config):
    panel = admin.app.state.panel
    add_node(panel)
    demo(config.plugins_dir)
    assert admin.post("/settings/plugins/rescan").status_code == 204
    plugin = panel.plugins.plugins["demo"]
    assert not plugin.enabled and plugin.capabilities == ["code", "locales", "pages"]
    assert admin.get("/plugins/demo").status_code == 404  # kod wgranego pluginu nie startuje sam

    assert admin.post("/settings/plugins/demo/enable").status_code == 204
    assert plugin.enabled and plugin.loaded and plugin.error is None
    page = admin.get("/plugins/demo", headers={"HX-Request": ""})
    assert page.status_code == 200 and "Cześć none" in page.text and 'href="/plugins/demo"' in page.text and "Demo PL" in page.text
    assert admin.get("/plugins/demo/static/hello.txt").text == "static ok"
    assert admin.get("/plugins/demo/static/..%2Fplugin.py").status_code == 404
    assert "demo:echo" in admin.get("/apps/new").text

    panel.plugins.emit("app.deployed", app={"name": "web"}, job="j1")
    received = plugin.module.received
    for _ in range(50):
        if received:
            break
        time.sleep(0.05)
    assert received == [("app.deployed", {"app": {"name": "web"}, "job": "j1"})]

    assert admin.post("/settings/plugins/demo/disable").status_code == 204
    assert admin.get("/plugins/demo").status_code == 404
    assert admin.get("/plugins/demo/static/hello.txt").status_code == 404
    assert 'href="/plugins/demo"' not in admin.get("/").text
    panel.plugins.emit("app.deployed", app={"name": "web"}, job="j2")
    time.sleep(0.2)
    assert len(received) == 1

    # stan przetrwa restart panelu
    assert panel.db.setting("plugins")["disabled"] == ["demo"]


def test_broken_plugins_do_not_break_the_panel(admin, config):
    panel = admin.app.state.panel
    write_plugin(config.plugins_dir, "boom", {"entry": "plugin.py"}, "def setup(api):\n    raise RuntimeError('kaboom')\n")
    write_plugin(config.plugins_dir, "nosetup", {"entry": "plugin.py"}, "x = 1\n")
    write_plugin(config.plugins_dir, "mismatch", {"id": "other"})
    write_plugin(config.plugins_dir, "badentry", {"entry": "../evil.py"})
    write_plugin(config.plugins_dir, "future", {"requires": "99.0.0"})
    (config.plugins_dir / "nojson").mkdir()
    panel.plugins.discover()

    assert admin.post("/settings/plugins/boom/enable").status_code == 204
    boom = panel.plugins.plugins["boom"]
    assert not boom.enabled and "kaboom" in boom.error and not boom.loaded
    admin.post("/settings/plugins/nosetup/enable")
    assert "setup(api)" in panel.plugins.plugins["nosetup"].error

    for plugin_id in ("mismatch", "badentry", "future", "nojson"):
        plugin = panel.plugins.plugins[plugin_id]
        assert plugin.manifest is None and plugin.error, plugin_id
        assert admin.post(f"/settings/plugins/{plugin_id}/enable").status_code == 400
    assert "99.0.0" in panel.plugins.plugins["future"].error

    page = admin.get("/settings/plugins")
    assert page.status_code == 200 and "kaboom" in page.text
    assert admin.get("/").status_code == 200


def test_zip_upload_installs_disabled_and_rejects_traversal(admin, config):
    panel = admin.app.state.panel
    archive = zip_bytes({
        "zipped/plugin.json": json.dumps({"id": "zipped", "name": "Zipped", "entry": "plugin.py"}),
        "zipped/plugin.py": "def setup(api):\n    api.add_nav('Zipped', '/plugins/zipped')\n",
    })  # fmt: skip
    response = admin.post("/settings/plugins/upload", files={"file": ("zipped.zip", archive, "application/zip")})
    assert response.status_code == 204
    assert (config.plugins_dir / "zipped" / "plugin.py").is_file()
    assert not panel.plugins.plugins["zipped"].enabled
    assert not list(config.plugins_dir.glob(".zipped-*"))

    evil = zip_bytes({"plugin.json": json.dumps({"id": "evil", "name": "Evil"}), "../../escape.txt": "x"})
    response = admin.post("/settings/plugins/upload", files={"file": ("evil.zip", evil, "application/zip")})
    assert response.status_code == 400 and "evil" not in panel.plugins.plugins
    assert not (config.plugins_dir.parent / "escape.txt").exists() and not (config.plugins_dir / "evil").exists()

    for bad in (b"not a zip", zip_bytes({"readme.txt": "?"}), zip_bytes({"plugin.json": "{"})):
        assert admin.post("/settings/plugins/upload", files={"file": ("bad.zip", bad, "application/zip")}).status_code == 400
    assert admin.post("/settings/plugins/upload", files={"file": ("bad.tar", b"x", "application/x-tar")}).status_code == 400
    builtin = zip_bytes({"plugin.json": json.dumps({"id": "apps-catalog", "name": "Fake"})})
    assert admin.post("/settings/plugins/upload", files={"file": ("b.zip", builtin, "application/zip")}).status_code == 400

    assert admin.post("/settings/plugins/zipped/delete").status_code == 204
    assert not (config.plugins_dir / "zipped").exists() and "zipped" not in panel.plugins.plugins


def test_plugin_can_add_a_language(admin, config):
    panel = admin.app.state.panel
    write_plugin(config.plugins_dir, "lang-de", files={"locales/de.json": json.dumps({"_language": "Deutsch", "nav": {"apps": "Anwendungen"}})})
    panel.plugins.discover()
    assert "de" not in catalog.languages
    admin.post("/settings/plugins/lang-de/enable")
    assert "de" in catalog.languages and catalog.names()["de"] == "Deutsch"

    assert admin.post("/language", data={"lang": "de"}).status_code == 204
    page = admin.get("/", headers={"HX-Request": ""}).text
    assert '<html lang="de"' in page and "Anwendungen" in page and "Settings" in page  # brakujące klucze spadają na angielski
    admin.post("/language", data={"lang": "pl"})

    admin.post("/settings/plugins/lang-de/disable")
    assert "de" not in catalog.languages


def install_example(admin, config, monkeypatch, name: str):
    """Przykład z repo. `requires` wskazuje wydanie, w którym te możliwości się pojawią, więc udajemy właśnie je."""
    monkeypatch.setattr(plugins, "__version__", json.loads((EXAMPLES / name / "plugin.json").read_text(encoding="utf-8"))["requires"])
    shutil.copytree(EXAMPLES / name, config.plugins_dir / name, ignore=shutil.ignore_patterns("__pycache__"))
    manager = admin.app.state.panel.plugins
    manager.discover()
    assert admin.post(f"/settings/plugins/{name}/enable").status_code == 204
    assert manager.plugins[name].error is None and manager.plugins[name].enabled
    return manager.plugins[name]


def test_example_events_plugin(admin, config, monkeypatch):
    panel = admin.app.state.panel
    install_example(admin, config, monkeypatch, "events-log")
    assert "Dziennik zdarzeń" in admin.get("/").text

    assert admin.post("/plugins/events-log/test").status_code == 200
    for _ in range(50):
        page = admin.get("/plugins/events-log", headers={"HX-Request": ""}).text
        if "notification" in page:
            break
        time.sleep(0.05)
    assert "notification" in page and "Test pluginu" in page

    save = "/settings/plugins/events-log/settings"
    assert admin.post(save, data={"webhook": "ftp://x"}).status_code == 400
    assert admin.post(save, data={"webhook": "https://ntfy.sh/deployra"}).status_code == 204
    assert panel.db.setting("plugin.events-log.webhook") == "https://ntfy.sh/deployra"


# --- ustawienia, karty, praca w tle, adresy i narzędzia ---------------------------------------------


FULL_CODE = '''
from .helper import VERSION

seen, ticks, saved = [], [], []


def setup(api):
    router = api.router(permission="ALLOW_SETTINGS")
    api.add_nav("Pełny", "/plugins/full", permission="ALLOW_SETTINGS")

    @router.get("")
    def page():
        return {"version": VERSION}

    api.add_card("dashboard", lambda request: "<b>pulpit</b>", "Karta")
    api.add_card("app", lambda request, app: app["name"] if app["name"] != "ukryta" else None)
    api.add_card("dashboard", lambda request: 1 / 0, "Zepsuta", permission="ALLOW_SETTINGS")
    api.every(5, lambda: ticks.append(1))
    api.on("settings.saved", lambda event, data: saved.append(event))
    api.on("*", lambda event, data: seen.append(event))

    def hook(data):
        if data == "zle":
            raise ValueError("nie tak")
        if data == "bum":
            raise RuntimeError("tajny szczegół")
        return {"got": data}

    api.on_hook("add", hook, {"pl": "Dodawanie", "en": "Adding"})
    api.add_tool("echo", "Returns the text", lambda args, user: {"text": args["text"], "who": user["email"]}, permission="ALLOW_DEPLOYMENT")
    (api.data_dir / "stan.txt").write_text("x")
'''
FIELDS = [
    {"key": "token", "type": "secret", "label": "Token"},
    {"key": "days", "type": "number", "label": "Dni", "default": 3, "min": 1, "max": 30, "required": True},
    {"key": "loud", "type": "switch", "label": "Głośno", "default": True},
    {"key": "mode", "type": "select", "label": "Tryb", "options": {"a": "Pierwszy", "b": {"pl": "Drugi", "en": "Second"}}},
    {"key": "url", "type": "url", "label": "Adres"},
]
MANIFEST = {"entry": "plugin.py", "settings": FIELDS}


@pytest.fixture
def full(admin, config, monkeypatch):
    monkeypatch.setattr(plugins, "FIRST_RUN", 0)
    write_plugin(config.plugins_dir, "full", MANIFEST, FULL_CODE, {"helper.py": "VERSION = 1\n"})
    manager = admin.app.state.panel.plugins
    manager.discover()
    assert admin.post("/settings/plugins/full/enable").status_code == 204
    assert manager.plugins["full"].error is None
    return manager.plugins["full"]


def viewer(admin, permissions: str = "") -> TestClient:
    panel = admin.app.state.panel
    panel.db.insert("users", email="gosc@example.com", password_hash=hash_password("haslo-goscia-1"), permissions=permissions, created_at="x", undeletable=0)
    other = TestClient(admin.app, follow_redirects=False)
    assert other.post("/login", data={"email": "gosc@example.com", "password": "haslo-goscia-1"}).status_code in (204, 303)
    return other


def wait_for(check) -> bool:
    end = time.time() + 10
    while time.time() < end:
        if check():
            return True
        time.sleep(0.05)
    return False


def test_events_in_code_and_docs_match():
    """Zdarzenie z dokumentacji, którego kod nie zna, wywraca `setup()` pluginu."""
    package = Path(plugins.__file__).parent
    emitted = {name for path in package.rglob("*.py") for name in re.findall(r"plugins\.emit\(\s*\"([a-z.]+)\"", path.read_text(encoding="utf-8"))}
    emitted |= {"monitor.up", "monitor.down"}  # uptime wybiera jedno z dwóch
    assert emitted == set(plugins.EVENTS)
    for name in ("plugins.md", "plugins.pl.md"):
        doc = (EXAMPLES.parents[1] / "docs" / name).read_text(encoding="utf-8")
        table = [line for line in doc.splitlines() if line.startswith("| `")]
        assert not [event for event in (*plugins.EVENTS, *plugins.OWN_EVENTS) if not any(f"`{event}`" in line for line in table)], name
        api = {n for n in vars(plugins.PluginAPI) if not n.startswith("_")}
        assert not [n for n in api if not re.search(rf"^\| .*`{n}\b", doc, re.M)], name


def test_settings_form(admin, full):
    panel = admin.app.state.panel
    value = lambda key: panel.plugins.value(full, key)  # noqa: E731
    save = "/settings/plugins/full/settings"
    assert (value("days"), value("loud"), value("token"), value("mode")) == (3, True, None, None)  # wartości z opisu
    page = admin.get("/settings/plugins/full", headers={"HX-Request": ""}).text
    assert "Drugi" in page and 'value="3"' in page and 'href="/settings/plugins/full"' in admin.get("/settings/plugins").text

    good = {"token": "tajny-token", "days": "7", "mode": "b", "url": "https://example.com/x"}
    for bad in ({"days": ""}, {"days": "nan"}, {"days": "31"}, {"mode": "c"}, {"url": "javascript:alert(1)"}, {"url": "http://"}):
        assert admin.post(save, data={**good, **bad}).status_code == 400, bad
    assert value("days") == 3 and value("token") is None  # błąd w jednym polu niczego nie zapisuje

    assert admin.post(save, data=good).status_code == 204
    assert (value("days"), value("loud"), value("token"), value("mode")) == (7, False, "tajny-token", "b")
    assert "tajny-token" not in json.dumps(panel.db.settings()) and "tajny-token" not in admin.get("/settings/plugins/full").text
    assert wait_for(lambda: full.module.saved == ["settings.saved"]) and "settings.saved" not in full.module.seen

    admin.post(save, data={**good, "token": "", "days": "8"})
    assert value("token") == "tajny-token" and value("days") == 8  # puste pole nie kasuje sekretu
    admin.post(save, data={**good, "token": "", "clear_token": "1"})
    assert value("token") is None


def test_cards_and_permissions(admin, full):
    panel = admin.app.state.panel
    node = panel.db.insert("nodes", name="dom", transport="direct", api_url="http://10.0.0.2:2750", status="paired")
    ids = [panel.db.insert("apps", name=name, slug=name, kind="image", node_id=node, status="running", spec={}, created_at="x") for name in ("sklep", "ukryta")]
    home = admin.get("/", headers={"HX-Request": ""}).text
    assert "/plugins/full/_card/0" in home and "/plugins/full/_card/2" in home and "/plugins/full/_card/1" not in home
    card = admin.get("/plugins/full/_card/0").text
    assert "Karta" in card and "&lt;b&gt;pulpit&lt;/b&gt;" in card  # zwykły tekst nie staje się HTML-em
    assert "sklep" in admin.get(f"/plugins/full/_card/1?app={ids[0]}").text
    assert admin.get(f"/plugins/full/_card/1?app={ids[1]}").text == ""  # None chowa kartę
    assert admin.get("/plugins/full/_card/1?app=999").status_code == 404
    broken = admin.get("/plugins/full/_card/2")
    assert broken.status_code == 200 and "ZeroDivision" not in broken.text and "var(--err-t)" in broken.text
    assert admin.get("/plugins/full/_card/99").text == ""
    assert admin.get("/plugins/full").json() == {"version": 1} and 'href="/plugins/full"' in home

    guest = viewer(admin)  # konto bez uprawnień
    home = guest.get("/").text
    assert 'href="/plugins/full"' not in home and "/plugins/full/_card/0" in home and "/plugins/full/_card/2" not in home
    assert guest.get("/plugins/full").status_code == 403 and guest.get("/plugins/full/_card/2").status_code == 403
    for path in ("/settings/plugins/full", "/settings/plugins/example.zip"):
        assert guest.get(path).status_code == 403


def test_hook_needs_only_its_address(admin, full):
    panel = admin.app.state.panel
    path = "/hooks/plugin/full/add/" + panel.plugins.hook_token(full, "add")
    page = admin.get("/settings/plugins/full").text
    assert "https://deploy.example.com" + path in page and "Dodawanie" in page
    assert path.rsplit("/", 1)[1] not in json.dumps(panel.db.settings())  # w bazie tylko zaszyfrowany
    outside = TestClient(admin.app, follow_redirects=False)
    assert outside.post(path, json={"a": 1}).json() == {"got": {"a": 1}} and outside.post(path, content="tekst").json() == {"got": "tekst"}
    assert outside.post(path, content="zle").status_code == 400 and outside.post(path, content="zle").json() == {"detail": "nie tak"}
    broken = outside.post(path, content="bum")
    assert broken.status_code == 500 and "tajny" not in broken.text
    assert outside.post(path, content=b"x" * (1024 * 1024 + 1)).status_code == 413
    for wrong in (path[:-1], "/hooks/plugin/full/add/%C5%82", path.replace("/add/", "/inny/"), path.replace("/full/", "/brak/")):
        assert outside.post(wrong, json={}).status_code == 404, wrong

    assert admin.post("/settings/plugins/full/hooks/add/renew").status_code == 204
    assert outside.post(path, json={}).status_code == 404
    fresh = "/hooks/plugin/full/add/" + panel.plugins.hook_token(full, "add")
    assert outside.post(fresh, json={}).status_code == 200
    admin.post("/settings/plugins/full/disable")
    assert outside.post(fresh, json={}).status_code == 404


@pytest.mark.anyio
async def test_tools_follow_permissions_and_the_plugin(admin, full, config):
    panel = admin.app.state.panel
    names = lambda user: [tool["name"] for tool in registry.list_tools(user)]  # noqa: E731
    boss, guest = {"email": "a@example.com", "permissions": Permission.FULL_ACCESS.value}, {"email": "b@example.com", "permissions": ""}
    assert "full_echo" in names(boss) and "full_echo" not in names(guest)
    result = await registry.call_tool(panel, boss, "full_echo", {"text": "hej"})
    assert json.loads(result["content"][0]["text"]) == {"text": "hej", "who": "a@example.com"}
    assert (await registry.call_tool(panel, guest, "full_echo", {"text": "hej"}))["isError"]
    admin.post("/settings/plugins/full/disable")
    assert "full_echo" not in names(boss)

    # plugin nie podmieni narzędzia panelu
    write_plugin(config.plugins_dir, "deployra", {"entry": "plugin.py"}, "def setup(api):\n    api.add_tool('list_apps', 'x', lambda a, u: 1)\n")
    panel.plugins.discover()
    admin.post("/settings/plugins/deployra/enable")
    assert "deployra_list_apps" in panel.plugins.plugins["deployra"].error and "deployra_list_apps" in names(boss)


def test_background_work_stops_with_the_plugin(admin, full, monkeypatch):
    module, work = full.module, list(full.running)
    assert wait_for(lambda: module.ticks) and len(work) == 1
    admin.post("/settings/plugins/full/disable")
    assert wait_for(lambda: all(task.cancelled() for task in work)) and full.running == []


def test_new_version_works_without_restart(admin, full, config):
    panel = admin.app.state.panel
    routes = len(admin.app.router.routes)
    new = {"full/plugin.json": json.dumps({"id": "full", "name": "Pełny", "version": "2.0.0", **MANIFEST}), "full/plugin.py": FULL_CODE, "full/helper.py": "VERSION = 2\n"}
    upload = lambda files: admin.post("/settings/plugins/upload", files={"file": ("full.zip", zip_bytes(files), "application/zip")})  # noqa: E731
    panel.plugins.set_value(full, "days", 9)
    assert upload(new).status_code == 204
    assert admin.get("/plugins/full").json() == {"version": 2} and len(admin.app.router.routes) == routes
    assert panel.plugins.value(full, "days") == 9 and (full.manifest.version, len(full.tools), len(full.running)) == ("2.0.0", 1, 1)

    (config.plugins_dir / "full" / "helper.py").write_text("VERSION = 3\n", encoding="utf-8")  # ten sam rozmiar i sekunda co wcześniej
    assert admin.post("/settings/plugins/full/reload").status_code == 204
    assert admin.get("/plugins/full").json() == {"version": 3}

    # zepsuta wersja: plugin się wyłącza, niczego po sobie nie zostawia, a panel mówi dlaczego
    response = upload({**new, "full/plugin.py": FULL_CODE + "    raise RuntimeError('kaboom')\n"})
    assert "kaboom" in panel.plugins.plugins["full"].error and "err" in response.headers.get("set-cookie", "") + response.headers.get("HX-Trigger", "")
    assert admin.get("/plugins/full").status_code == 404 and not panel.plugins.plugins["full"].enabled
    assert "full_echo" not in registry._tools and len(admin.app.router.routes) < routes

    shutil.rmtree(config.plugins_dir / "full")
    panel.plugins.discover()
    assert "full" not in panel.plugins.plugins


def test_update_replaces_templates(admin):
    code = "def setup(api):\n    api.add_card('dashboard', lambda request: api.render(request, 'a.html'))\n"

    def upload(templates):
        files = {"plugin.json": json.dumps({"id": "tpl", "name": "T", "entry": "plugin.py"}), "plugin.py": code, **templates}
        return admin.post("/settings/plugins/upload", files={"file": ("t.zip", zip_bytes(files), "application/zip")}).status_code

    assert upload({"templates/a.html": "wersja-1"}) == 204
    admin.post("/settings/plugins/tpl/enable")
    for i in range(1, 4):
        assert f"wersja-{i}" in admin.get("/plugins/tpl/_card/0").text
        assert upload({"templates/a.html": f"wersja-{i + 1}"}) == 204
    admin.get("/plugins/tpl/_card/0")
    assert upload({}) == 204  # szablon był już w pamięci, a w nowej wersji go nie ma
    assert "var(--err-t)" in admin.get("/plugins/tpl/_card/0").text


def test_removal_takes_settings_and_data(admin, full, config):
    panel = admin.app.state.panel
    panel.db.set_setting("plugin.fuller.x", 1)  # podobna nazwa innego pluginu
    admin.post("/settings/plugins/full/settings", data={"days": "5", "token": "t"})
    assert (config.data_dir / "plugin-data" / "full" / "stan.txt").is_file()
    assert admin.post("/settings/plugins/full/delete").status_code == 204
    assert [k for k in panel.db.settings() if k.startswith("plugin.")] == ["plugin.fuller.x"]
    assert not (config.data_dir / "plugin-data" / "full").exists() and admin.get("/plugins/full").status_code == 404


def test_example_notes_plugin(admin, config, monkeypatch):
    panel = admin.app.state.panel
    monkeypatch.setattr(plugins, "FIRST_RUN", 3600)
    plugin = install_example(admin, config, monkeypatch, "notes")
    node = panel.db.insert("nodes", name="dom", transport="direct", api_url="http://10.0.0.2:2750", status="paired")
    app = panel.db.insert("apps", name="Sklep", slug="sklep", kind="image", node_id=node, status="running", spec={}, created_at="x")
    items = lambda: panel.plugins.value(plugin, "items", [])  # noqa: E731
    soon, later = (date.today() + timedelta(days=1)).isoformat(), (date.today() + timedelta(days=30)).isoformat()

    assert admin.get("/plugins/notes/_card/1").text == ""  # bez terminów karty na pulpicie nie ma
    assert admin.post("/plugins/notes/add", data={"text": "Odnowić <b>domenę</b>", "due": soon, "app": str(app)}).status_code == 200
    admin.post("/plugins/notes/add", data={"text": "Na potem", "due": later})
    for bad in ({"text": " "}, {"text": "x", "due": "jutro"}, {"text": "x", "app": "nie-ma"}):
        assert admin.post("/plugins/notes/add", data=bad).status_code == 400, bad
    page = admin.get("/plugins/notes", headers={"HX-Request": ""}).text
    assert "Odnowić &lt;b&gt;domenę" in page and page.index("Odnowić") < page.index("Na potem")
    card = admin.get(f"/plugins/notes/_card/0?app={app}").text
    assert "Odnowić" in card and "Na potem" not in card and 'hx-post="/plugins/notes/add"' in card
    home = admin.get("/plugins/notes/_card/1").text
    assert "Zbliżające się terminy" in home and "Odnowić" in home and "Na potem" not in home

    _, remind = plugin.timers[0]
    remind(), remind()
    texts = [n["message"] for n in panel.db.fetchall("SELECT message FROM notifications")]
    assert len([x for x in texts if "Odnowić" in x]) == 1 and not [x for x in texts if "Na potem" in x]  # przypomina raz

    outside = TestClient(admin.app, follow_redirects=False)
    hook = "/hooks/plugin/notes/add/" + panel.plugins.hook_token(plugin, "add")
    assert outside.post(hook, json={"text": "Z CI", "app": "sklep"}).status_code == 200 and outside.post(hook, json={"text": ""}).status_code == 400
    assert {n["text"]: n["app_id"] for n in items()}["Z CI"] == app
    assert {"notes_list", "notes_add"} <= set(registry._tools)

    admin.post("/settings/plugins/notes/settings", data={"days_before": "40"})  # przełącznik pulpitu wyłączony
    assert admin.get("/plugins/notes/_card/1").text == ""
    panel.plugins.emit("app.removed", app={"id": app, "name": "Sklep"})
    assert wait_for(lambda: [n["text"] for n in items()] == ["Na potem"])
    assert admin.post(f"/plugins/notes/{items()[0]['id']}/delete").status_code == 200 and items() == []
    assert viewer(admin).get("/plugins/notes").status_code == 403


def test_example_can_be_downloaded_and_installed(admin, monkeypatch):
    archive = admin.get("/settings/plugins/example.zip")
    assert archive.status_code == 200 and "example.zip" in admin.get("/settings/plugins").text
    names = zipfile.ZipFile(io.BytesIO(archive.content)).namelist()
    assert "notes/plugin.json" in names and not [n for n in names if "__pycache__" in n]
    monkeypatch.setattr(plugins, "__version__", "99.0.0")
    assert admin.post("/settings/plugins/upload", files={"file": ("notes.zip", archive.content, "application/zip")}).status_code == 204
    assert admin.app.state.panel.plugins.plugins["notes"].manifest
