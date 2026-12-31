"""Pluginy panelu: katalog z `plugin.json` i (opcjonalnie) kodem Pythona.

Plugin może:
- dodać strony (router FastAPI pod /plugins/<id>/…) i pozycje w menu,
- reagować na zdarzenia (wdrożenie, awaria monitora, alert, każde powiadomienie…) i działać co kilka minut,
- mieć ustawienia opisane w `plugin.json` (panel sam rysuje formularz i szyfruje sekrety),
- pokazać kartę na pulpicie albo na stronie aplikacji,
- dostać adres, na który inne programy wysyłają dane, i dodać narzędzia dla AI (MCP i asystent),
- dorzucić szablony aplikacji do kreatora („Z szablonu”),
- dostarczyć paczki językowe — także zupełnie nowy język,
- mieć własne szablony Jinja (`templates/` → "plugins/<id>/…") i pliki (`static/` → /plugins/<id>/static/…).

Kod pluginu działa w procesie panelu z pełnymi uprawnieniami, więc pluginy wgrane przez
użytkownika są domyślnie wyłączone, a kod wyłączonego pluginu nigdy się nie wykonuje.
Wyłączenie i wgranie nowej wersji działają od razu, bez restartu panelu.
"""

from __future__ import annotations

import asyncio
import importlib.util
import inspect
import json
import math
import re
import secrets
import shutil
import sys
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, Response
from jinja2 import BaseLoader, TemplateNotFound
from loguru import logger
from markupsafe import Markup
from pydantic import BaseModel, Field, ValidationError, field_validator

from deployra_common import i18n as i18n_core
from deployra_common.updates import is_newer

from . import __version__
from .i18n import catalog, lang, t
from .permissions import Permission, has

MANIFEST = "plugin.json"
PLUGIN_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{1,39}$")
NAME = re.compile(r"^[a-z][a-z0-9_]{0,39}$")  # ustawienia, adresy i narzędzia
EVENTS = ("app.deployed", "app.failed", "app.removed", "monitor.down", "monitor.up", "node.paired", "update.available", "vulns.scanned",
          "backup.done", "alert", "notification")
OWN_EVENTS = ("settings.saved",)  # dostaje je tylko plugin, którego dotyczą; „*” ich nie obejmuje
PLACES = ("dashboard", "app")
BUILTIN_DIR = Path(__file__).parent / "plugins_builtin"
MAX_ZIP = 20 * 1024 * 1024
FIRST_RUN = 20  # sekundy od startu pluginu do pierwszego uruchomienia `every()`: panel ma czas wstać
EASY = "abcdefghjkmnpqrstuvwxyz23456789"  # bez znaków, które łatwo pomylić przy przepisywaniu


class TemplateField(BaseModel):
    """Zmienna z `env`, którą instalacja pokazuje jako zwykłe pole. Z `consent` to zgoda: bez zaznaczenia nic się nie zainstaluje."""

    key: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,79}$")
    label: str | dict[str, str]
    hint: str | dict[str, str] = ""
    link: str = Field(default="", pattern=r"^(https://[^\s\"'<>]+)?$")  # np. tekst licencji albo strona, na której powstaje token
    required: bool = False
    min_length: int = Field(default=0, ge=0, le=200)
    consent: str = ""  # wartość zmiennej po zaznaczeniu zgody


class AppTemplate(BaseModel):
    """Gotowa aplikacja do kreatora. `${RANDOM}` w env/compose zamienia się na losowy sekret, `${RANDOM_SHORT}` na krótkie hasło
    do przepisania w grze, a `${RANDOM_LOGIN}` na losowy login."""

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,39}$")
    name: str | dict[str, str]
    description: str | dict[str, str] = ""
    icon: str = Field(default="box", pattern=r"^[a-z0-9-]{1,40}$")
    kind: Literal["image", "compose"] = "image"
    image: str = ""
    container_port: int | None = Field(default=None, ge=1, le=65535)
    compose: str = ""
    expose_service: str = ""
    env: dict[str, str] = Field(default_factory=dict)
    fields: list[TemplateField] = Field(default_factory=list)
    volumes: list[str] = Field(default_factory=list)
    memory_mb: int | None = Field(default=None, ge=16)
    slug: str = ""
    category: str = "general"
    listed: bool = True  # False: tylko pod bezpośrednim linkiem (np. Minecraft ma własną stronę)


class SettingField(BaseModel):
    """Ustawienie pluginu. Panel rysuje pole, sprawdza wartość i zapisuje; `secret` leży w bazie zaszyfrowany."""

    key: str = Field(pattern=NAME.pattern)
    type: Literal["text", "textarea", "number", "switch", "select", "url", "secret"] = "text"
    label: str | dict[str, str]
    hint: str | dict[str, str] = ""
    placeholder: str = ""
    default: Any = None
    required: bool = False
    min: float | None = None
    max: float | None = None
    options: dict[str, str | dict[str, str]] = Field(default_factory=dict)  # select: wartość → etykieta

    def parse(self, raw: Any) -> Any:
        """Wartość z formularza; ValueError z tekstem dla użytkownika."""
        if self.type == "switch":
            return bool(raw)
        name, text = localized(self.label), str(raw or "").strip()
        if not text:
            if self.required:
                raise ValueError(t("plugins.setting_missing", name=name))
            return None if self.type == "number" else ""
        if len(text) > (20_000 if self.type == "textarea" else 2_000):
            raise ValueError(t("plugins.setting_long", name=name))
        if self.type == "number":
            try:
                number = float(text.replace(",", "."))
            except ValueError:
                number = math.nan
            if not math.isfinite(number):
                raise ValueError(t("plugins.setting_number", name=name))
            if (self.min is not None and number < self.min) or (self.max is not None and number > self.max):
                raise ValueError(t("plugins.setting_range", name=name, min="−∞" if self.min is None else f"{self.min:g}",
                                   max="∞" if self.max is None else f"{self.max:g}"))  # fmt: skip
            return int(number) if number.is_integer() else number
        if self.type == "select" and text not in self.options:
            raise ValueError(t("plugins.setting_option", name=name))
        if self.type == "url":
            try:
                parts = urlsplit(text)
                good = parts.scheme in ("http", "https") and bool(parts.hostname)
            except ValueError:
                good = False
            if not good:
                raise ValueError(t("plugins.setting_url", name=name))
        return text


class Manifest(BaseModel):
    id: str
    name: str | dict[str, str]
    version: str = "0.1.0"
    description: str | dict[str, str] = ""
    author: str = ""
    homepage: str = ""
    requires: str = ""  # najniższa wersja Deployry, np. "1.1.0"
    entry: str | None = None  # plik Pythona z funkcją setup(api)
    settings: list[SettingField] = Field(default_factory=list, max_length=60)
    app_templates: list[AppTemplate] = Field(default_factory=list)

    @field_validator("id")
    @classmethod
    def _id(cls, value: str) -> str:
        if not PLUGIN_ID.match(value):
            raise ValueError("a-z 0-9 - _ (2–40)")
        return value

    @field_validator("entry")
    @classmethod
    def _entry(cls, value: str | None) -> str | None:
        if value and (not value.endswith(".py") or "/" in value or "\\" in value or value.startswith(".")):
            raise ValueError("<file>.py")
        return value


def problem(exc: Exception) -> str:
    """Krótki opis błędu manifestu do pokazania w panelu."""
    if isinstance(exc, ValidationError):
        return "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors())[:300]
    return str(exc).splitlines()[0][:300] if str(exc) else type(exc).__name__


def read_fields(template: dict[str, Any], form: Any) -> dict[str, str]:
    """Zmienne z pól szablonu; ValueError, gdy brakuje zgody albo wymaganej wartości."""
    out: dict[str, str] = {}
    for item in template.get("fields") or []:
        raw = form.get(f"field_{item['key']}")
        if item["consent"]:
            if not raw:
                raise ValueError(t("marketplace.consent_missing", name=item["label"]))
            out[item["key"]] = item["consent"]
            continue
        value = " ".join(str(item["value"] if raw is None else raw).split())
        if item["required"] and not value:
            raise ValueError(t("marketplace.field_missing", name=item["label"]))
        if value and len(value) < item["min_length"]:
            raise ValueError(t("marketplace.field_short", name=item["label"], count=item["min_length"]))
        out[item["key"]] = value
    return out


def localized(value: str | dict[str, str]) -> str:
    """Tekst z manifestu: zwykły napis albo {"pl": …, "en": …}."""
    if isinstance(value, dict):
        return value.get(lang()) or value.get("en") or next(iter(value.values()), "")
    return value


def permission_of(value: Permission | str | None) -> Permission | None:
    """Uprawnienie podane przez plugin: wprost albo nazwą, np. "ALLOW_SETTINGS"."""
    if value is None or isinstance(value, Permission):
        return value
    if value not in Permission.__members__:
        raise ValueError(f"nieznane uprawnienie {value!r}; dostępne: {', '.join(Permission.__members__)}")
    return Permission[value]


async def invoke(handler: Callable[..., Any], *args: Any) -> Any:
    """Funkcja pluginu: `async` od razu, zwykła w wątku, żeby nie zatrzymała panelu."""
    if inspect.iscoroutinefunction(handler):
        return await handler(*args)
    result = await run_in_threadpool(handler, *args)
    return await result if inspect.isawaitable(result) else result


@dataclass
class Card:
    place: str
    handler: Callable[..., Any]
    title: str | dict[str, str]
    icon: str
    permission: Permission | None


@dataclass
class Plugin:
    id: str
    path: Path
    builtin: bool
    manifest: Manifest | None = None
    error: str | None = None
    enabled: bool = False
    loaded: bool = False
    module: Any = None
    nav: list[dict[str, Any]] = field(default_factory=list)
    handlers: dict[str, list[Callable[..., Any]]] = field(default_factory=dict)
    templates: list[AppTemplate] = field(default_factory=list)
    cards: list[Card] = field(default_factory=list)
    hooks: dict[str, tuple[Callable[..., Any], str | dict[str, str]]] = field(default_factory=dict)
    tools: list[str] = field(default_factory=list)
    timers: list[tuple[float, Callable[..., Any]]] = field(default_factory=list)
    routers: list[APIRouter] = field(default_factory=list)
    routes: list[Any] = field(default_factory=list)  # to, co FastAPI dołożyło do panelu; znika przy wyłączeniu
    running: list[Any] = field(default_factory=list)  # działające `every()`

    @property
    def name(self) -> str:
        return localized(self.manifest.name) if self.manifest else self.id

    @property
    def description(self) -> str:
        return localized(self.manifest.description) if self.manifest else ""

    @property
    def capabilities(self) -> list[str]:
        caps = []
        if self.manifest and self.manifest.entry:
            caps.append("code")
        if (self.path / "locales").is_dir():
            caps.append("locales")
        if self.manifest and self.manifest.settings:
            caps.append("settings")
        if self.app_templates:
            caps.append("templates")
        if (self.path / "templates").is_dir():
            caps.append("pages")
        return caps

    @property
    def configurable(self) -> bool:
        return bool(self.manifest and self.manifest.settings) or bool(self.hooks)

    @property
    def app_templates(self) -> list[AppTemplate]:
        return [*(self.manifest.app_templates if self.manifest else []), *self.templates]


class PluginAPI:
    """To dostaje funkcja `setup(api)` pluginu."""

    def __init__(self, manager: PluginManager, plugin: Plugin) -> None:
        self._manager, self._plugin = manager, plugin
        self.id = plugin.id
        self.dir = plugin.path
        self.panel = manager.panel
        self.logger = logger.bind(plugin=plugin.id)

    @property
    def data_dir(self) -> Path:
        """Katalog na własne pliki pluginu. Katalog z kodem (`dir`) znika przy aktualizacji, ten zostaje."""
        path = self.panel.config.data_dir / "plugin-data" / self.id
        path.mkdir(parents=True, exist_ok=True)
        return path

    def router(self, permission: Permission | str | None = None) -> APIRouter:
        """Router pod /plugins/<id>. Bez `permission` otworzy go każde pełne konto panelu, także takie bez żadnych uprawnień."""
        from .deps import current_user, require

        perm = permission_of(permission)

        def guard() -> None:
            if not self._plugin.enabled:
                raise HTTPException(404)

        router = APIRouter(prefix=f"/plugins/{self.id}", dependencies=[Depends(require(perm) if perm else current_user), Depends(guard)])
        self._plugin.routers.append(router)
        return router

    def add_nav(self, label: str | dict[str, str], href: str, icon: str = "puzzle", permission: Permission | str | None = None) -> None:
        """Pozycja w menu. `label`: klucz z paczki pluginu ("title" → plugin.<id>.title), tekst albo {"pl": …, "en": …}."""
        self._plugin.nav.append({"label": label, "href": href, "icon": icon, "permission": permission_of(permission)})

    def add_card(self, place: str, handler: Callable[..., Any], title: str | dict[str, str] = "", icon: str = "puzzle",
                 permission: Permission | str | None = None) -> None:  # fmt: skip
        """Karta na pulpicie (`handler(request)`) albo na stronie aplikacji (`handler(request, app)`).

        Funkcja zwraca `api.render(…)`, zwykły tekst albo None, gdy karty ma nie być. Karta ładuje się osobno, więc błąd
        pluginu nie psuje strony, i odświeża się po zdarzeniu htmx `<id>-changed`."""
        if place not in PLACES:
            raise ValueError(f"nieznane miejsce {place!r}; dostępne: {', '.join(PLACES)}")
        self._plugin.cards.append(Card(place, handler, title, icon, permission_of(permission)))

    def on(self, event: str, handler: Callable[..., Any]) -> None:
        if event not in (*EVENTS, *OWN_EVENTS, "*"):
            raise ValueError(f"nieznane zdarzenie {event!r}; dostępne: {', '.join((*EVENTS, *OWN_EVENTS))}")
        self._plugin.handlers.setdefault(event, []).append(handler)

    def every(self, minutes: float, handler: Callable[[], Any]) -> None:
        """Uruchamia `handler()` co `minutes` minut, pierwszy raz chwilę po starcie. Błąd trafia do logu i nie przerywa."""
        if minutes < 1:
            raise ValueError("every(): najmniej co minutę")
        self._plugin.timers.append((minutes, handler))

    def on_hook(self, name: str, handler: Callable[[Any], Any], label: str | dict[str, str] = "") -> None:
        """Tajny adres dla innych programów: POST na niego wywołuje `handler(dane)`, a wynik wraca jako JSON.

        `dane` to odczytany JSON albo tekst. Adres widać w Ustawienia → Pluginy → <plugin>; tam też można go zmienić."""
        if not NAME.match(name):
            raise ValueError(f"nazwa adresu {name!r}: a-z 0-9 _")
        self._plugin.hooks[name] = (handler, label)

    def add_tool(self, name: str, description: str, handler: Callable[[dict[str, Any], dict[str, Any]], Any],
                 schema: dict[str, Any] | None = None, permission: Permission | str | None = None) -> None:  # fmt: skip
        """Narzędzie `<id>_<name>` dla AI: przez MCP i w asystencie panelu. Wywołuje `handler(argumenty, konto)`.

        `schema` to JSON Schema argumentów. Bez `permission` użyje go każde konto z dostępem do MCP."""
        from .services.mcp_server import registry

        full = f"{self.id}_{name}".replace("-", "_")
        if not NAME.match(name) or len(full) > 64:
            raise ValueError(f"nazwa narzędzia {full!r}: a-z 0-9 _, razem z id najwyżej 64 znaki")

        async def run(_panel: Any, user: dict[str, Any], args: dict[str, Any]) -> Any:
            return await invoke(handler, args, user)

        registry.add(full, description, schema or {"type": "object", "properties": {}}, run, permission_of(permission))
        self._plugin.tools.append(full)

    def add_app_template(self, template: dict[str, Any]) -> None:
        self._plugin.templates.append(AppTemplate.model_validate(template))

    def setting(self, key: str, default: Any = None) -> Any:
        """Ustawienie pluginu. Dla opisanych w `plugin.json` bez zapisanej wartości wraca `default` z opisu, a sekret jest odszyfrowany."""
        return self._manager.value(self._plugin, key, default)

    def set_setting(self, key: str, value: Any) -> None:
        self._manager.set_value(self._plugin, key, value)

    def t(self, key: str, /, **params: Any) -> str:
        return t(f"plugin.{self.id}.{key}", **params)

    def render(self, request: Request, template: str, **context: Any) -> Any:
        from .web import render

        return render(request, f"plugins/{self.id}/{template}", **context)

    def notify(self, message: str, level: str = "info") -> None:
        self.panel.notify(message, level)


class PluginTemplateLoader(BaseLoader):
    """Szablony włączonych pluginów jako "plugins/<id>/<plik>" — mogą rozszerzać base.html."""

    def __init__(self, manager: PluginManager) -> None:
        self.manager = manager

    def get_source(self, environment: Any, template: str) -> tuple[str, str, Callable[[], bool]]:
        parts = template.split("/", 2)
        if len(parts) != 3 or parts[0] != "plugins":
            raise TemplateNotFound(template)
        plugin = self.manager.plugins.get(parts[1])
        if not plugin or not plugin.enabled:
            raise TemplateNotFound(template)
        root = (plugin.path / "templates").resolve()
        path = (root / parts[2]).resolve()
        if root not in path.parents or not path.is_file():
            raise TemplateNotFound(template)
        mtime = path.stat().st_mtime

        def fresh() -> bool:
            try:
                return path.stat().st_mtime == mtime
            except OSError:  # nowa wersja pluginu nie ma już tego szablonu
                return False

        return path.read_text(encoding="utf-8"), str(path), fresh


class PluginManager:
    def __init__(self, panel: Any, user_dir: Path, builtin_dir: Path = BUILTIN_DIR) -> None:
        self.panel = panel
        self.user_dir = user_dir
        self.builtin_dir = builtin_dir
        self.plugins: dict[str, Plugin] = {}
        self._app: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._tasks: set[Any] = set()  # pętla trzyma tylko słabe referencje, więc bez tego zadanie mogłoby zniknąć w trakcie
        self.discover()

    # --- odkrywanie i stan ---------------------------------------------------------------

    def _state(self) -> dict[str, list[str]]:
        state = self.panel.db.setting("plugins") or {}
        return {"enabled": list(state.get("enabled", [])), "disabled": list(state.get("disabled", []))}

    def _save_state(self, plugin_id: str, enabled: bool) -> None:
        state = self._state()
        state["enabled"] = [i for i in state["enabled"] if i != plugin_id] + ([plugin_id] if enabled else [])
        state["disabled"] = [i for i in state["disabled"] if i != plugin_id] + ([] if enabled else [plugin_id])
        self.panel.db.set_setting("plugins", state)

    def discover(self) -> None:
        state = self._state()
        found: dict[str, Plugin] = {}
        for builtin, root in ((True, self.builtin_dir), (False, self.user_dir)):
            if not root.is_dir():
                continue
            for path in sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith((".", "_"))):
                plugin = self.plugins.get(path.name) or Plugin(id=path.name, path=path, builtin=builtin)
                try:
                    manifest = Manifest.model_validate(json.loads((path / MANIFEST).read_text(encoding="utf-8")))
                    if manifest.id != path.name:
                        raise ValueError(t("plugins.id_mismatch", id=manifest.id, dir=path.name))
                    if manifest.requires and is_newer(manifest.requires, __version__):
                        raise ValueError(t("plugins.requires", version=manifest.requires, current=__version__))
                    plugin.manifest, plugin.error = manifest, (plugin.error if plugin.loaded else None)
                except (OSError, ValueError, ValidationError) as exc:
                    plugin.manifest, plugin.error = None, problem(exc)
                default = builtin and plugin.id not in state["disabled"]
                plugin.enabled = plugin.manifest is not None and (plugin.id in state["enabled"] or default)
                found.setdefault(plugin.id, plugin)
        for plugin in self.plugins.values():
            if plugin.loaded and not (plugin.id in found and plugin.enabled):  # katalog zniknął albo plugin.json jest zepsuty
                plugin.enabled = False
                self._unload(plugin)
        self.plugins = found
        self._refresh_locales()

    def _refresh_locales(self) -> None:
        """Paczki językowe włączonych pluginów: po paczkach panelu, przed paczką serwerową."""
        own, server = catalog.dirs[0], catalog.dirs[-1]
        extra = [p.path / "locales" for p in self.plugins.values() if p.enabled and (p.path / "locales").is_dir()]
        catalog.dirs[:] = [own, *extra, server]
        catalog._packs.clear()

    # --- ładowanie kodu ---------------------------------------------------------------------

    def start(self, app: Any) -> None:
        self._app = app
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            self._loop = None
        for plugin in self.plugins.values():
            if plugin.enabled:
                self._load(plugin)

    def _load(self, plugin: Plugin) -> None:
        if plugin.loaded or plugin.manifest is None:
            return
        plugin.loaded = True
        if not plugin.manifest.entry:
            return
        try:
            name = self._module(plugin)
            # katalog pluginu jest pakietem, więc `from .plik import …` działa
            spec = importlib.util.spec_from_file_location(name, plugin.path / plugin.manifest.entry, submodule_search_locations=[str(plugin.path)])
            if spec is None or spec.loader is None:
                raise ImportError(plugin.manifest.entry)
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            spec.loader.exec_module(module)
            setup = getattr(module, "setup", None)
            if not callable(setup):
                raise AttributeError(t("plugins.no_setup"))
            plugin.module = module
            setup(PluginAPI(self, plugin))
            if self._app is not None:
                before = {id(route) for route in self._app.router.routes}
                for router in plugin.routers:
                    self._app.include_router(router)
                plugin.routes = [route for route in self._app.router.routes if id(route) not in before]
            for minutes, handler in plugin.timers:
                if task := self._spawn(self._repeat(plugin, minutes, handler)):
                    plugin.running.append(task)
            logger.info(f"Plugin {plugin.id} {plugin.manifest.version} załadowany")
        except Exception as exc:  # noqa: BLE001 — zepsuty plugin nie może wywrócić panelu
            # sprzątamy to, co setup zdążył zarejestrować — po poprawce można włączyć jeszcze raz
            plugin.error = f"{type(exc).__name__}: {exc}"[:300]
            plugin.enabled = False
            self._unload(plugin)
            logger.error(f"Plugin {plugin.id}: {plugin.error}")

    @staticmethod
    def _module(plugin: Plugin) -> str:
        return f"deployra_plugin_{plugin.id.replace('-', '_')}"

    def _unload(self, plugin: Plugin) -> None:
        """Zabiera z panelu wszystko, co plugin dodał, i zapomina jego kod; następne włączenie czyta pliki od nowa."""
        from .services.mcp_server import registry

        for task in plugin.running:
            self._cancel(task)
        for name in plugin.tools:
            registry.drop(name)
        if self._app is not None and plugin.routes:
            gone = {id(route) for route in plugin.routes}
            router = self._app.router
            router.routes[:] = [route for route in router.routes if id(route) not in gone]
            getattr(router, "_mark_routes_changed", lambda: None)()  # nowszy FastAPI pamięta listę tras
        name = self._module(plugin)
        for module in [m for m in sys.modules if m == name or m.startswith(name + ".")]:
            del sys.modules[module]
        if not plugin.builtin:  # Python porównuje czas pliku co do sekundy, więc świeżą poprawkę mógłby pominąć
            shutil.rmtree(plugin.path / "__pycache__", ignore_errors=True)
        plugin.nav, plugin.handlers, plugin.templates, plugin.cards, plugin.hooks = [], {}, [], [], {}
        plugin.tools, plugin.timers, plugin.routers, plugin.routes, plugin.running = [], [], [], [], []
        plugin.loaded, plugin.module = False, None

    def stop(self) -> None:
        """Zamykanie panelu."""
        for plugin in self.plugins.values():
            if plugin.loaded:
                self._unload(plugin)

    def enable(self, plugin_id: str) -> Plugin:
        plugin = self._get(plugin_id)
        if plugin.manifest is None:
            raise ValueError(plugin.error or plugin_id)
        plugin.enabled, plugin.error = True, None
        self._save_state(plugin_id, True)
        self._refresh_locales()
        self._load(plugin)
        if plugin.error:
            self._save_state(plugin_id, False)
        return plugin

    def disable(self, plugin_id: str) -> Plugin:
        plugin = self._get(plugin_id)
        plugin.enabled = False
        self._save_state(plugin_id, False)
        self._unload(plugin)
        self._refresh_locales()
        return plugin

    def reload(self, plugin_id: str) -> Plugin:
        """Czyta pliki pluginu od nowa, np. po zmianie kodu w katalogu na serwerze."""
        plugin = self._get(plugin_id)
        self._unload(plugin)
        self.discover()
        plugin = self._get(plugin_id)
        return self.enable(plugin_id) if plugin.enabled else plugin

    def _get(self, plugin_id: str) -> Plugin:
        plugin = self.plugins.get(plugin_id)
        if plugin is None:
            raise LookupError(t("plugins.not_found"))
        return plugin

    # --- instalacja z ZIP ---------------------------------------------------------------------

    def install_zip(self, archive: Path) -> Plugin:
        """Rozpakowuje plugin do katalogu użytkownika. Nowy zostaje wyłączony, a włączony wcześniej od razu działa w nowej wersji."""
        if archive.stat().st_size > MAX_ZIP:
            raise ValueError(t("plugins.zip_too_big"))
        try:
            with zipfile.ZipFile(archive) as zf:
                names = [n for n in zf.namelist() if not n.endswith("/")]
                manifest_names = [n for n in names if n.split("/")[-1] == MANIFEST and n.count("/") <= 1]
                if len(manifest_names) != 1:
                    raise ValueError(t("plugins.zip_no_manifest"))
                prefix = manifest_names[0][: -len(MANIFEST)]
                manifest = Manifest.model_validate(json.loads(zf.read(manifest_names[0]).decode("utf-8")))
                target = self.user_dir / manifest.id
                if manifest.id in self.plugins and self.plugins[manifest.id].builtin:
                    raise ValueError(t("plugins.zip_builtin", id=manifest.id))
                staging = self.user_dir / f".{manifest.id}-{secrets.token_hex(4)}"
                staging.mkdir(parents=True)
                try:
                    for info in zf.infolist():
                        if info.is_dir() or not info.filename.startswith(prefix):
                            continue
                        rel = info.filename[len(prefix):]
                        dest = (staging / rel).resolve()
                        if staging.resolve() not in dest.parents or (info.external_attr >> 16) & 0o170000 == 0o120000:
                            raise ValueError(t("plugins.zip_unsafe", name=info.filename))
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        dest.write_bytes(zf.read(info))
                    old = self.plugins.get(manifest.id)
                    was_enabled = bool(old and old.enabled)
                    if old:
                        self._unload(old)
                    if target.exists():
                        shutil.rmtree(target)
                    staging.rename(target)
                finally:
                    shutil.rmtree(staging, ignore_errors=True)
        except (zipfile.BadZipFile, json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise ValueError(t("plugins.zip_bad", error=exc)) from None
        except ValidationError as exc:
            raise ValueError(t("plugins.zip_bad", error=problem(exc))) from None
        self.discover()
        plugin = self.plugins[manifest.id]
        return self.enable(plugin.id) if was_enabled and plugin.manifest else plugin

    def remove(self, plugin_id: str) -> None:
        plugin = self._get(plugin_id)
        if plugin.builtin:
            raise ValueError(t("plugins.builtin_remove"))
        self.disable(plugin_id)
        shutil.rmtree(plugin.path, ignore_errors=True)
        shutil.rmtree(self.panel.config.data_dir / "plugin-data" / plugin_id, ignore_errors=True)
        for key in self.panel.db.settings():
            if key.startswith(f"plugin.{plugin_id}."):
                self.panel.db.execute("DELETE FROM settings WHERE skey = ?", [key])
        self.plugins.pop(plugin_id, None)

    # --- ustawienia i adresy --------------------------------------------------------------------

    @staticmethod
    def _field(plugin: Plugin, key: str) -> SettingField | None:
        return next((f for f in (plugin.manifest.settings if plugin.manifest else []) if f.key == key), None)

    def value(self, plugin: Plugin, key: str, default: Any = None) -> Any:
        spec, raw = self._field(plugin, key), self.panel.db.setting(f"plugin.{plugin.id}.{key}")
        if spec and spec.type == "secret":
            raw = self._unseal(raw)
        if raw is None and default is None and spec:
            return bool(spec.default) if spec.type == "switch" else spec.default
        return default if raw is None else raw

    def set_value(self, plugin: Plugin, key: str, value: Any) -> None:
        spec = self._field(plugin, key)
        if spec and spec.type == "secret":
            value = self.panel.sealer.seal(value)
        self.panel.db.set_setting(f"plugin.{plugin.id}.{key}", value)

    def _unseal(self, raw: Any) -> str | None:
        try:
            return self.panel.sealer.unseal(raw)
        except Exception:  # noqa: BLE001 — wartość z kopii panelu, który miał inny klucz
            return None

    def save_settings(self, plugin_id: str, form: Any) -> Plugin:
        """Zapis formularza: najpierw sprawdza wszystkie pola, więc błąd w jednym niczego nie zmienia."""
        plugin = self._get(plugin_id)
        values: dict[str, Any] = {}
        for spec in plugin.manifest.settings if plugin.manifest else []:
            raw = form.get(spec.key)
            if spec.type == "secret":
                if form.get(f"clear_{spec.key}"):
                    raw = ""
                elif not str(raw or "").strip() and self.value(plugin, spec.key):
                    continue  # puste pole zostawia zapisany sekret
            values[spec.key] = spec.parse(raw)
        for key, value in values.items():
            self.set_value(plugin, key, value)
        for handler in plugin.handlers.get("settings.saved", []):
            self._dispatch(plugin, handler, "settings.saved", {})
        return plugin

    def hook_token(self, plugin: Plugin, name: str, fresh: bool = False) -> str:
        key = f"plugin.{plugin.id}.hook.{name}"
        token = None if fresh else self._unseal(self.panel.db.setting(key))
        if not token:
            token = secrets.token_urlsafe(32)
            self.panel.db.set_setting(key, self.panel.sealer.seal(token))
        return token

    def hook_list(self, plugin: Plugin, base: str) -> list[dict[str, str]]:
        return [{"name": name, "label": self._label(plugin, label) or name, "url": f"{base}/hooks/plugin/{plugin.id}/{name}/{self.hook_token(plugin, name)}"}
                for name, (_, label) in plugin.hooks.items()]  # fmt: skip

    async def call_hook(self, plugin_id: str, name: str, token: str, data: Any) -> Any:
        plugin = self.plugins.get(plugin_id)
        hook = plugin.hooks.get(name) if plugin and plugin.enabled else None
        if not hook or not secrets.compare_digest(token.encode(), (await run_in_threadpool(self.hook_token, plugin, name)).encode()):
            raise HTTPException(404)
        try:
            return await invoke(hook[0], data)
        except ValueError as exc:  # plugin odrzuca dane z podaniem powodu
            raise HTTPException(400, str(exc)[:300]) from None
        except Exception as exc:  # noqa: BLE001
            logger.error(f"Plugin {plugin_id} (adres {name}): {type(exc).__name__}: {exc}")
            raise HTTPException(500, t("plugins.hook_failed")) from None

    # --- zdarzenia i praca w tle ----------------------------------------------------------------

    def _spawn(self, work: Any) -> Any:
        """Zadanie w pętli panelu, także z wątku (trasy synchroniczne)."""
        try:
            task: Any = asyncio.get_running_loop().create_task(work)
        except RuntimeError:
            if self._loop is None or self._loop.is_closed():
                work.close()
                return None
            task = asyncio.run_coroutine_threadsafe(work, self._loop)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _cancel(self, task: Any) -> None:
        if self._loop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(task.cancel)

    async def _repeat(self, plugin: Plugin, minutes: float, handler: Callable[[], Any]) -> None:
        await asyncio.sleep(FIRST_RUN)
        while True:
            i18n_core.current.set(self.panel.default_language or i18n_core.DEFAULT)  # tekstów z tła nikt konkretny nie zamówił
            try:
                await invoke(handler)
            except Exception as exc:  # noqa: BLE001 — błąd pluginu nie może przerwać panelu
                logger.error(f"Plugin {plugin.id} (co {minutes:g} min): {type(exc).__name__}: {exc}")
            await asyncio.sleep(minutes * 60)

    def emit(self, event: str, **data: Any) -> None:
        """Wywołuje obsługę zdarzenia we włączonych pluginach — w tle, błędy tylko do logu."""
        for plugin in list(self.plugins.values()):
            if not plugin.enabled:
                continue
            for handler in plugin.handlers.get(event, []) + plugin.handlers.get("*", []):
                self._dispatch(plugin, handler, event, data)

    def _dispatch(self, plugin: Plugin, handler: Callable[..., Any], event: str, data: dict[str, Any]) -> None:
        async def call() -> None:
            try:
                await invoke(handler, event, data)
            except Exception as exc:  # noqa: BLE001 — błąd pluginu nie może przerwać panelu
                logger.error(f"Plugin {plugin.id} ({event}): {type(exc).__name__}: {exc}")

        self._spawn(call())

    # --- dla interfejsu -----------------------------------------------------------------------

    @staticmethod
    def _label(plugin: Plugin, value: str | dict[str, str]) -> str:
        """Tekst od pluginu: klucz z jego paczki, zwykły napis albo {"pl": …, "en": …}."""
        if isinstance(value, dict):
            return localized(value)
        key = f"plugin.{plugin.id}.{value}"
        text = catalog.raw(key)
        return value if text == key else text

    def nav_items(self, user: dict[str, Any] | None) -> list[dict[str, str]]:
        return [{**item, "label": self._label(p, item["label"])} for p in self.plugins.values() if p.enabled and p.loaded
                for item in p.nav if user and (not item["permission"] or has(user, item["permission"]))]  # fmt: skip

    def cards(self, place: str, user: dict[str, Any] | None) -> list[dict[str, Any]]:
        return [{"plugin": p.id, "index": i} for p in self.plugins.values() if p.enabled
                for i, card in enumerate(p.cards) if card.place == place and user and (not card.permission or has(user, card.permission))]  # fmt: skip

    async def card(self, request: Request, plugin_id: str, index: int, app_id: int | None) -> Response:
        """Treść jednej karty. Pusta odpowiedź chowa kartę (`.plugin-card:empty`)."""
        from .deps import Forbidden
        from .web import render

        plugin = self.plugins.get(plugin_id)
        card = plugin.cards[index] if plugin and plugin.enabled and 0 <= index < len(plugin.cards) else None
        if not card:
            return HTMLResponse("")  # wyłączony, gdy strona była już otwarta
        if card.permission and not has(request.state.user, card.permission):
            raise Forbidden()
        args = [request]
        if card.place == "app":
            app = await run_in_threadpool(self.panel.db.get, "apps", app_id or 0)
            if not app:
                raise HTTPException(404)
            args.append(app)
        error = ""
        try:
            body = await invoke(card.handler, *args)
        except Exception as exc:  # noqa: BLE001 — karta pokaże błąd, reszta strony działa
            logger.error(f"Plugin {plugin.id} (karta {card.place}): {type(exc).__name__}: {exc}")
            body, error = None, t("plugins.card_failed", name=plugin.name)
        if body is None and not error:
            return HTMLResponse("")
        if isinstance(body, Response):
            body = Markup(bytes(body.body).decode("utf-8"))  # noqa: S704 — HTML z szablonu pluginu, już z ucieczką znaków
        return await run_in_threadpool(render, request, "partials/plugin_card.html", heading=self._label(plugin, card.title) or plugin.name, icon=card.icon, body=body, error=error)

    def app_templates(self) -> list[dict[str, Any]]:
        out = []
        for plugin in self.plugins.values():
            if not plugin.enabled:
                continue
            for tpl in plugin.app_templates:
                if not tpl.listed:
                    continue
                out.append({
                    "key": f"{plugin.id}:{tpl.id}",
                    "id": tpl.id,
                    "plugin": plugin.name,
                    "name": localized(tpl.name),
                    "description": localized(tpl.description),
                    "icon": tpl.icon,
                    "kind": tpl.kind,
                    "category": getattr(tpl, "category", "general") or "general",
                    "container_port": tpl.container_port,
                    "memory_mb": tpl.memory_mb,
                    "volumes": tpl.volumes,
                })
        return sorted(out, key=lambda item: item["name"].lower())

    def app_template(self, key: str) -> dict[str, Any] | None:
        """Szablon gotowy do wypełnienia kreatora (z podstawionymi sekretami ${RANDOM})."""
        plugin_id, _, tpl_id = key.partition(":")
        plugin = self.plugins.get(plugin_id)
        if not plugin or not plugin.enabled:
            return None
        tpl = next((x for x in plugin.app_templates if x.id == tpl_id), None)
        if tpl is None:
            return None

        def fill(text: str) -> str:
            text = text.replace("${RANDOM_LOGIN}", f"u_{secrets.token_hex(5)}")
            text = re.sub(r"\$\{RANDOM_SHORT\}", lambda _: "".join(secrets.choice(EASY) for _ in range(12)), text)
            return re.sub(r"\$\{RANDOM\}", lambda _: secrets.token_urlsafe(24), text)

        env = {k: fill(v) for k, v in tpl.env.items()}
        return {
            "key": key,
            "id": tpl.id,
            "fields": [{**f.model_dump(), "label": localized(f.label), "hint": localized(f.hint), "value": env.get(f.key, "")} for f in tpl.fields],
            "category": getattr(tpl, "category", "general") or "general",
            "icon": tpl.icon,
            "description": localized(tpl.description),
            "kind": tpl.kind, "name": localized(tpl.name), "slug": tpl.slug or tpl.id, "container_port": tpl.container_port,
            "source": {"kind": tpl.kind, "image": tpl.image, "compose": fill(tpl.compose), "expose_service": tpl.expose_service},
            "env": "".join(f"{k}={v}\n" for k, v in env.items()), "volumes": "".join(f"{v}\n" for v in tpl.volumes),
            "memory_mb": tpl.memory_mb,
        }  # fmt: skip


def static_route(manager: PluginManager) -> APIRouter:
    """/plugins/<id>/static/<plik> i /plugins/<id>/_card/<n> — pliki statyczne i karty włączonych pluginów (po zalogowaniu)."""
    from .deps import current_user

    router = APIRouter(dependencies=[Depends(current_user)])

    @router.get("/plugins/{plugin_id}/static/{path:path}")
    def plugin_static(plugin_id: str, path: str) -> FileResponse:
        plugin = manager.plugins.get(plugin_id)
        if not plugin or not plugin.enabled:
            raise HTTPException(404)
        root = (plugin.path / "static").resolve()
        file = (root / path).resolve()
        if root not in file.parents or not file.is_file():
            raise HTTPException(404)
        return FileResponse(file)

    @router.get("/plugins/{plugin_id}/_card/{index}")
    async def plugin_card(request: Request, plugin_id: str, index: int, app: int | None = None) -> Response:
        return await manager.card(request, plugin_id, index, app)

    return router

