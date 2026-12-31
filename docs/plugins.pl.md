# Pluginy

*[English version](plugins.md)*

Plugin to katalog z plikiem `plugin.json`. Może:

- dodać **szablony aplikacji** do kreatora („Z szablonu”) — bez kodu, sam JSON;
- dodać **paczki językowe**, także języka, którego panel nie ma;
- mieć **ustawienia**: opisujesz je w `plugin.json`, a formularz, sprawdzanie i szyfrowanie sekretów robi panel;
- uruchomić **kod Pythona**: strony z pozycją w menu, karty na pulpicie i stronie aplikacji, reakcje na zdarzenia, praca co kilka
  minut, adresy dla innych programów i narzędzia dla AI.

Najszybciej zacząć od przykładu: **Ustawienia → Pluginy → Pobierz przykład** daje ZIP z pluginem *Notatki*. Można go od razu
wgrać, a potem przerobić po swojemu.

Pluginy leżą w `<DEPLOYRA_DATA>/plugins/<id>/` (w kontenerze panelu `/var/lib/deployra-panel/plugins`; zmienisz to przez
`DEPLOYRA_PLUGINS_DIR`). Instalacja: wgraj ZIP w **Ustawienia → Pluginy** albo skopiuj katalog i kliknij **Odśwież**.
Wbudowane pluginy (*Katalog aplikacji*) można wyłączyć, ale nie usunąć.

> Kod pluginu działa w procesie panelu z jego pełnymi uprawnieniami: baza, klucze, węzły. Wgrany plugin jest wyłączony, dopóki
> ktoś go nie włączy, a wgrać, usunąć albo włączyć plugin z kodem może tylko użytkownik z uprawnieniem do *ryzykownych ustawień*.
> Instaluj pluginy tylko od autorów, którym ufasz.

## Układ

```
moj-plugin/
├── plugin.json          wymagany
├── plugin.py            opcjonalny — kod (plik "entry")
├── store.py             opcjonalne — kolejne pliki kodu: `from .store import Store`
├── locales/pl.json      opcjonalne — teksty, także nowe języki (de.json…)
├── templates/page.html  opcjonalne — szablony Jinja, dostępne jako "plugins/moj-plugin/page.html"
└── static/logo.svg      opcjonalne — pod /plugins/moj-plugin/static/logo.svg (dla zalogowanych)
```

Gotowe przykłady:

- [`examples/plugins/notes`](../examples/plugins/notes): notatki przy aplikacjach i przypomnienia. Używa po kolei wszystkiego, co plugin może;
- [`examples/plugins/events-log`](../examples/plugins/events-log): dziennik zdarzeń z webhookiem, najkrótszy plugin z kodem.

Żeby zainstalować plugin z katalogu, spakuj go do ZIP (może być `events-log/plugin.json` w archiwum) i wgraj w panelu.

## plugin.json

```json
{
  "id": "moj-plugin",
  "name": {"pl": "Mój plugin", "en": "My plugin"},
  "version": "1.0.0",
  "author": "Ja",
  "description": {"pl": "Co robi"},
  "requires": "1.0.0",
  "entry": "plugin.py",
  "settings": [],
  "app_templates": []
}
```

| Pole | |
|---|---|
| `id` | `a-z`, `0-9`, `-`, `_`, 2–40 znaków; musi być nazwą katalogu |
| `name`, `description` | napis albo `{"pl": …, "en": …}` |
| `requires` | najniższa wersja Deployry, z którą plugin działa |
| `entry` | plik `.py` w katalogu pluginu z funkcją `setup(api)` |
| `settings` | ustawienia z gotowym formularzem, niżej |
| `app_templates` | szablony do kreatora, niżej |

## Ustawienia

```json
"settings": [
  {"key": "token", "type": "secret", "label": {"pl": "Token API", "en": "API token"}, "required": true},
  {"key": "days", "type": "number", "label": {"pl": "Ile dni wcześniej"}, "default": 3, "min": 1, "max": 60},
  {"key": "mode", "type": "select", "label": "Tryb", "options": {"all": "Wszystko", "err": {"pl": "Tylko błędy", "en": "Errors only"}}}
]
```

Panel pokazuje je w **Ustawienia → Pluginy → nazwa pluginu**, a kod czyta przez `api.setting("days")`.

| Pole | |
|---|---|
| `key` | małe litery, cyfry i `_`, zaczyna się literą |
| `type` | `text`, `textarea`, `number`, `switch`, `select`, `url` albo `secret` |
| `label`, `hint`, `placeholder` | nazwa pola, podpowiedź pod nim i przykład w środku |
| `default` | wartość, dopóki nikt niczego nie zapisał |
| `required`, `min`, `max` | pole wymagane i zakres liczby |
| `options` | dla `select`: wartość → etykieta |

`secret` leży w bazie zaszyfrowany, a panel nigdy nie odsyła go do przeglądarki. Puste pole przy zapisie zostawia poprzednią wartość.

## Szablony aplikacji

```json
{
  "id": "vaultwarden",
  "name": "Vaultwarden",
  "description": {"pl": "Serwer haseł zgodny z Bitwarden"},
  "icon": "key",
  "image": "vaultwarden/server:latest",
  "container_port": 80,
  "env": {"SIGNUPS_ALLOWED": "false", "ADMIN_TOKEN": "${RANDOM}"},
  "volumes": ["vaultwarden:/data"],
  "memory_mb": 128
}
```

- `icon` to nazwa z [Bootstrap Icons](https://icons.getbootstrap.com/).
- `kind: "compose"` razem z `compose` (YAML) i `expose_service` tworzy aplikację compose. Wartości z `env` trafiają do `.env` stacka,
  więc YAML może używać `${DB_PASSWORD}` (zobacz Redis w [`plugins_builtin/apps-catalog`](../frontend/deployra_panel/plugins_builtin/apps-catalog/plugin.json)).
- Każde `${RANDOM}` w `env` i `compose` zamienia się na nowy losowy sekret przy każdym otwarciu kreatora. `${RANDOM_SHORT}` to 12-znakowe hasło
  łatwe do przepisania (np. w grze), a `${RANDOM_LOGIN}` losowy login.
- `fields` pokazuje wybrane zmienne z `env` jako zwykłe pola: `key`, `label`, `hint`, `link`, `required`, `min_length`. Z `"consent": "TRUE"`
  to pole wyboru (np. zgoda na licencję), bez którego aplikacji nie da się zainstalować.
- `"category": "games"` razem z `compose` to gra: nie idzie przez reverse proxy, dostaje na węźle własne porty (TCP i UDP) z pliku, a zajęty port
  zamienia się na wolny. `container_port` to port, z którym łączą się gracze.
- Szablon tylko wypełnia kreator: węzeł i domenę użytkownik wybiera sam i przed wdrożeniem może wszystko zmienić.

## Kod

```python
from fastapi import Request


def setup(api):
    router = api.router(permission="ALLOW_DEPLOYMENT")   # trasy pod /plugins/<id>
    api.add_nav("title", "/plugins/moj-plugin", "stars", permission="ALLOW_DEPLOYMENT")

    async def on_deploy(event, data):
        api.logger.info(f"{data['app']['name']} działa")

    api.on("app.deployed", on_deploy)

    @router.get("")
    def page(request: Request):
        return api.render(request, "page.html", title=api.t("title"))
```

| `api.` | |
|---|---|
| `router(permission)` | `APIRouter` FastAPI z prefiksem `/plugins/<id>` |
| `add_nav(label, href, icon, permission)` | pozycja w menu; `label` to klucz z paczki pluginu (`"title"` → `plugin.<id>.title`), zwykły tekst albo `{"pl": …, "en": …}` |
| `add_card(place, handler, title, icon, permission)` | karta na pulpicie (`"dashboard"`, `handler(request)`) albo na stronie aplikacji (`"app"`, `handler(request, app)`) |
| `on(event, handler)` | `handler(event, data)`; działa w tle, błędy idą tylko do logu |
| `every(minutes, handler)` | wywołuje `handler()` co tyle minut (najmniej 1), pierwszy raz 20 s po starcie |
| `on_hook(name, handler, label)` | adres dla innych programów, niżej |
| `add_tool(name, description, handler, schema, permission)` | narzędzie dla AI, niżej |
| `add_app_template(dict)` | szablon do kreatora tworzony w kodzie |
| `setting(key, default)` | ustawienie z `plugin.json` albo dowolne inne dane pluginu w bazie panelu (wartości JSON) |
| `set_setting(key, value)` | zapis; pole typu `secret` szyfruje się samo |
| `data_dir` | katalog na pliki pluginu. `dir` znika przy aktualizacji, a ten zostaje |
| `t(key, **params)` | tekst z paczki pluginu: `api.t("title")` = `t("plugin.<id>.title")` |
| `render(request, template, **context)` | renderuje `templates/<template>`; szablony mogą robić `{% extends "base.html" %}` |
| `notify(message, level)` | powiadomienie panelu (i zdarzenie `notification`) |
| `panel`, `logger`, `dir`, `id` | obiekt panelu (`panel.db`, `panel.config`…), logger, katalog pluginu, jego id |

Każda funkcja może być zwykła albo `async`. Zwykła działa w osobnym wątku, więc może czekać na sieć albo dysk.

Formularze POST w szablonach pluginu działają jak reszta panelu: używaj `hx-post` (htmx sam dokleja token CSRF). `ValueError("tekst")`
rzucony w trasie panel pokazuje jako czerwony komunikat.

### Uprawnienia

`permission` to nazwa uprawnienia panelu, np. `ALLOW_DEPLOYMENT`, `ALLOW_SETTINGS` albo `ALLOW_PROXY`
(wszystkie są w [`permissions.py`](../frontend/deployra_panel/permissions.py)). **Bez niego stronę, kartę i narzędzie otworzy każde pełne
konto panelu, także takie bez żadnych uprawnień.** Konta „tylko przypisane serwery” nie widzą pluginów wcale.

### Karty

Funkcja zwraca `api.render(request, "karta.html", …)`, zwykły tekst albo `None`, gdy karty ma nie być. Szablon karty to sam środek,
bez `{% extends %}`, najlepiej w `<div class="card-body">`. Karta ładuje się osobno, więc jej błąd nie psuje strony.

Po zmianie danych odśwież karty zdarzeniem `<id>-changed`:

```python
from deployra_panel.web import toast

return toast("Zapisano", extra={"moj-plugin-changed": True})
```

### Adresy dla innych programów

```python
def from_ci(data):                      # odczytany JSON albo tekst, najwyżej 1 MB
    if "text" not in data:
        raise ValueError("brak text")   # odpowiedź 400 z tym opisem
    return {"ok": True}                 # wraca jako JSON

api.on_hook("add", from_ci, {"pl": "Dodawanie", "en": "Adding"})
```

Gotowy adres, `https://panel/hooks/plugin/<id>/add/<token>`, jest w ustawieniach pluginu. Działa bez logowania, więc kto go zna, może
go użyć. Przycisk **Nowy adres** unieważnia poprzedni.

### Narzędzia dla AI

```python
api.add_tool("add", "Add a note", lambda args, user: save(args["text"], user["email"]),
             {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
             permission="ALLOW_DEPLOYMENT")
```

Narzędzie nazywa się `<id>_add` i działa przez MCP oraz w asystencie panelu, z uprawnieniami osoby, która pyta. Opis czyta model, więc
napisz w nim konkretnie, co narzędzie robi. Asystent w panelu nie używa narzędzi z `delete` albo `remove` w nazwie.

### Zdarzenia

| Zdarzenie | `data` |
|---|---|
| `app.deployed` | `app` (wiersz z bazy), `job` |
| `app.failed` | `app`, `job`, `error` |
| `app.removed` | `app` |
| `monitor.down` / `monitor.up` | `monitor`, `message` |
| `node.paired` | `node` (bez sekretu) |
| `update.available` | `version`, `current`, `release` |
| `vulns.scanned` | `findings` (podatne paczki), `new` (nowo znalezione w tym skanie) |
| `backup.done` | `kind` (`database` albo `volumes`), `name`, `file`, `size` w bajtach |
| `alert` | `rule`, `title`, `text`, `level` — każdy alert włączony w Ustawienia → Alerty: węzeł nie odpowiada, mało miejsca, kopia się nie udała, certyfikat wygasa… Koniec alertu ma `level` = `ok` |
| `notification` | `message`, `level` — każde powiadomienie panelu |
| `*` | wszystkie powyższe |
| `settings.saved` | nic; dostaje je tylko plugin, którego ustawienia ktoś zapisał, i tylko pod tą nazwą |

Wiersz `app` zawiera specyfikację aplikacji z jej zmiennymi środowiskowymi i sekret webhooka Gita. Nie wysyłaj go nigdzie w całości
(*Dziennik zdarzeń* wysyła tylko nazwę, slug i status).

### Włączanie i wyłączanie

Wyłączenie działa od razu: strony zwracają 404, znika wszystko, co plugin dodał, i kończy się jego praca w tle. **Aktualizacja** też nie
wymaga restartu panelu: wgraj nowy ZIP, a włączony plugin od razu zacznie działać w nowej wersji, z tymi samymi ustawieniami. Gdy
zmieniasz pliki wprost na serwerze, kliknij strzałki przy pluginie. Własnych wątków nie uruchamiaj, bo panel ich nie zatrzyma; od
pracy w tle jest `every()`.

Gdy `setup()` rzuci błąd, plugin zostaje wyłączony, a błąd widać w Ustawienia → Pluginy; po poprawce włącz go jeszcze raz.
**Usunięcie** kasuje też ustawienia pluginu i jego `data_dir`.

## Języki

Pliki z `locales/` dokładają się do paczek panelu. Własne teksty trzymaj pod `plugin.<id>.…`:

```json
{"plugin": {"moj-plugin": {"title": "Mój plugin"}}}
```

Paczka języka, którego panel nie ma (np. `locales/de.json` z `"_language": "Deutsch"`), dodaje ten język do przełącznika.
Brakujące w niej klucze spadają na angielski. Zacznij od `frontend/deployra_panel/locales/en.json` i
`shared/deployra_common/locales/en.json`; plugin językowy nie potrzebuje żadnego kodu.
