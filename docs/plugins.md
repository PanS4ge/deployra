# Plugins

*[Polska wersja](plugins.pl.md)*

A plugin is a directory with a `plugin.json` file. It can:

- add **app templates** to the wizard (“From a template”): no code needed, just JSON;
- add **language packs**, including a language the panel doesn't ship with;
- have **settings**: you describe them in `plugin.json`, the panel draws the form, checks the values and encrypts secrets;
- run **Python code**: pages with menu entries, cards on the dashboard and the app page, event handlers, work every few minutes,
  addresses for other programs and AI tools.

The quickest start is the example: **Settings → Plugins → Download the example** gives you a ZIP with the *Notes* plugin. You can upload
it right away and then change it to your liking.

Plugins live in `<DEPLOYRA_DATA>/plugins/<id>/` (`/var/lib/deployra-panel/plugins` in the panel container; override with
`DEPLOYRA_PLUGINS_DIR`). Install one by uploading a ZIP in **Settings → Plugins**, or copy the directory there and click
**Rescan**. Built-in plugins (the *App catalog*) can be disabled but not removed.

> Plugin code runs inside the panel process with the panel's full privileges: database, keys, nodes. An uploaded plugin stays
> disabled until someone enables it, and only users with the *risky settings* permission can upload, remove or enable plugins
> that contain code. Install plugins only from authors you trust.

## Layout

```
my-plugin/
├── plugin.json          required
├── plugin.py            optional — code (the "entry" file)
├── store.py             optional — more code files: `from .store import Store`
├── locales/en.json      optional — texts, also new languages (de.json…)
├── templates/page.html  optional — Jinja templates, available as "plugins/my-plugin/page.html"
└── static/logo.svg      optional — served at /plugins/my-plugin/static/logo.svg (logged-in users only)
```

Ready examples:

- [`examples/plugins/notes`](../examples/plugins/notes): notes next to apps and reminders. It uses everything a plugin can do, step by step;
- [`examples/plugins/events-log`](../examples/plugins/events-log): an event log with a webhook, the shortest plugin with code.

To install a plugin from a directory, zip it (`events-log/plugin.json` in the archive is fine) and upload it in the panel.

## plugin.json

```json
{
  "id": "my-plugin",
  "name": {"pl": "Mój plugin", "en": "My plugin"},
  "version": "1.0.0",
  "author": "Me",
  "description": {"en": "What it does"},
  "requires": "1.0.0",
  "entry": "plugin.py",
  "settings": [],
  "app_templates": []
}
```

| Field | |
|---|---|
| `id` | `a-z`, `0-9`, `-`, `_`, 2–40 characters; must match the directory name |
| `name`, `description` | a string or `{"pl": …, "en": …}` |
| `requires` | the lowest Deployra version the plugin works with |
| `entry` | a `.py` file in the plugin directory with a `setup(api)` function |
| `settings` | settings with a ready form, see below |
| `app_templates` | wizard templates, see below |

## Settings

```json
"settings": [
  {"key": "token", "type": "secret", "label": {"pl": "Token API", "en": "API token"}, "required": true},
  {"key": "days", "type": "number", "label": {"en": "How many days ahead"}, "default": 3, "min": 1, "max": 60},
  {"key": "mode", "type": "select", "label": "Mode", "options": {"all": "Everything", "err": {"pl": "Tylko błędy", "en": "Errors only"}}}
]
```

The panel shows them in **Settings → Plugins → the plugin's name**, and the code reads them with `api.setting("days")`.

| Field | |
|---|---|
| `key` | lowercase letters, digits and `_`, starting with a letter |
| `type` | `text`, `textarea`, `number`, `switch`, `select`, `url` or `secret` |
| `label`, `hint`, `placeholder` | the field's name, a hint below it and an example inside |
| `default` | the value until someone saves one |
| `required`, `min`, `max` | a required field and the range of a number |
| `options` | for `select`: value → label |

A `secret` is encrypted in the database and never sent back to the browser. Leaving it empty when saving keeps the previous value.

## App templates

```json
{
  "id": "vaultwarden",
  "name": "Vaultwarden",
  "description": {"en": "Bitwarden-compatible password server"},
  "icon": "key",
  "image": "vaultwarden/server:latest",
  "container_port": 80,
  "env": {"SIGNUPS_ALLOWED": "false", "ADMIN_TOKEN": "${RANDOM}"},
  "volumes": ["vaultwarden:/data"],
  "memory_mb": 128
}
```

- `icon` is a [Bootstrap Icons](https://icons.getbootstrap.com/) name.
- `kind: "compose"` together with `compose` (YAML) and `expose_service` creates a compose app. The `env` values go to the stack's `.env`,
  so the YAML can use `${DB_PASSWORD}` (see Redis in [`plugins_builtin/apps-catalog`](../frontend/deployra_panel/plugins_builtin/apps-catalog/plugin.json)).
- Every `${RANDOM}` in `env` and `compose` becomes a new random secret each time the wizard opens. `${RANDOM_SHORT}` is a 12-character password
  that is easy to retype (e.g. in a game), `${RANDOM_LOGIN}` a random login.
- `fields` shows chosen `env` variables as ordinary form fields: `key`, `label`, `hint`, `link`, `required`, `min_length`. With `"consent": "TRUE"`
  it is a checkbox (e.g. a license); the app can't be installed without ticking it.
- `"category": "games"` with `compose` is a game: it doesn't go through the reverse proxy, it gets its own node ports (TCP and UDP) from the file, and a busy
  port is swapped for a free one. `container_port` is the port players connect to.
- A template only fills in the wizard: the user still picks the node and domain and can change everything before deploying.

## Code

```python
from fastapi import Request


def setup(api):
    router = api.router(permission="ALLOW_DEPLOYMENT")   # routes under /plugins/<id>
    api.add_nav("title", "/plugins/my-plugin", "stars", permission="ALLOW_DEPLOYMENT")

    async def on_deploy(event, data):
        api.logger.info(f"{data['app']['name']} is live")

    api.on("app.deployed", on_deploy)

    @router.get("")
    def page(request: Request):
        return api.render(request, "page.html", title=api.t("title"))
```

| `api.` | |
|---|---|
| `router(permission)` | a FastAPI `APIRouter` with the prefix `/plugins/<id>` |
| `add_nav(label, href, icon, permission)` | a menu entry; `label` is a key from the plugin's pack (`"title"` → `plugin.<id>.title`), plain text or `{"pl": …, "en": …}` |
| `add_card(place, handler, title, icon, permission)` | a card on the dashboard (`"dashboard"`, `handler(request)`) or on the app page (`"app"`, `handler(request, app)`) |
| `on(event, handler)` | `handler(event, data)`; runs in the background, errors only go to the log |
| `every(minutes, handler)` | calls `handler()` every so many minutes (at least 1), the first time 20 s after the start |
| `on_hook(name, handler, label)` | an address for other programs, see below |
| `add_tool(name, description, handler, schema, permission)` | an AI tool, see below |
| `add_app_template(dict)` | a wizard template created in code |
| `setting(key, default)` | a setting from `plugin.json`, or any other data of the plugin kept in the panel database (JSON values) |
| `set_setting(key, value)` | saves it; a `secret` field is encrypted for you |
| `data_dir` | a directory for the plugin's files. `dir` is replaced on update, this one stays |
| `t(key, **params)` | text from the plugin's pack: `api.t("title")` = `t("plugin.<id>.title")` |
| `render(request, template, **context)` | renders `templates/<template>`; templates can `{% extends "base.html" %}` |
| `notify(message, level)` | a panel notification (and the `notification` event) |
| `panel`, `logger`, `dir`, `id` | the panel object (`panel.db`, `panel.config`…), a logger, the plugin directory, its id |

Every function can be sync or `async`. A sync one runs in its own thread, so it may wait for the network or the disk.

POST forms in plugin templates work like the rest of the panel: use `hx-post` (htmx sends the CSRF token by itself). The panel shows a
`ValueError("text")` raised in a route as a red message.

### Permissions

`permission` is the name of a panel permission, e.g. `ALLOW_DEPLOYMENT`, `ALLOW_SETTINGS` or `ALLOW_PROXY`
(the full list is in [`permissions.py`](../frontend/deployra_panel/permissions.py)). **Without it every full panel account can open the page,
card or tool, even one with no permissions at all.** Accounts with “assigned servers only” don't see plugins.

### Cards

The function returns `api.render(request, "card.html", …)`, plain text, or `None` when there should be no card. A card template is just the
inside, without `{% extends %}`, best wrapped in `<div class="card-body">`. A card loads on its own, so its error doesn't break the page.

After changing the data, refresh the cards with the `<id>-changed` event:

```python
from deployra_panel.web import toast

return toast("Saved", extra={"my-plugin-changed": True})
```

### Addresses for other programs

```python
def from_ci(data):                      # parsed JSON or text, at most 1 MB
    if "text" not in data:
        raise ValueError("no text")     # a 400 response with this message
    return {"ok": True}                 # sent back as JSON

api.on_hook("add", from_ci, {"pl": "Dodawanie", "en": "Adding"})
```

The ready address, `https://panel/hooks/plugin/<id>/add/<token>`, is on the plugin's settings page. It works without logging in, so anyone
who knows it can use it. **New address** cancels the previous one.

### AI tools

```python
api.add_tool("add", "Add a note", lambda args, user: save(args["text"], user["email"]),
             {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
             permission="ALLOW_DEPLOYMENT")
```

The tool is called `<id>_add` and works over MCP and in the panel's assistant, with the permissions of the person asking. The model reads the
description, so say exactly what the tool does. The panel's assistant doesn't use tools with `delete` or `remove` in the name.

### Events

| Event | `data` |
|---|---|
| `app.deployed` | `app` (database row), `job` |
| `app.failed` | `app`, `job`, `error` |
| `app.removed` | `app` |
| `monitor.down` / `monitor.up` | `monitor`, `message` |
| `node.paired` | `node` (without the secret) |
| `update.available` | `version`, `current`, `release` |
| `vulns.scanned` | `findings` (vulnerable packages), `new` (newly found in this scan) |
| `backup.done` | `kind` (`database` or `volumes`), `name`, `file`, `size` in bytes |
| `alert` | `rule`, `title`, `text`, `level` — every alert enabled in Settings → Alerts: a node is offline, the disk is full, a backup failed, a certificate expires… The end of an alert has `level` = `ok` |
| `notification` | `message`, `level` — every panel notification |
| `*` | all of the above |
| `settings.saved` | nothing; only the plugin whose settings were saved gets it, and only under this name |

The `app` row contains the app spec with its environment variables and the Git webhook secret. Don't send it anywhere as is
(*Event log* sends only the name, slug and status).

### Enabling and disabling

Disabling takes effect immediately: pages return 404, everything the plugin added disappears and its background work stops. An **update**
doesn't need a panel restart either: upload the new ZIP and an enabled plugin runs the new version right away, with the same settings. When you
change the files directly on the server, click the arrows next to the plugin. Don't start your own threads, the panel can't stop them; use
`every()` for background work.

If `setup()` fails, the plugin stays disabled and the error shows in Settings → Plugins; fix it and enable it again.
**Removing** a plugin also deletes its settings and its `data_dir`.

## Languages

Files in `locales/` are merged with the panel packs. Put your own texts under `plugin.<id>.…`:

```json
{"plugin": {"my-plugin": {"title": "My plugin"}}}
```

A pack for a language the panel doesn't have (e.g. `locales/de.json` with `"_language": "Deutsch"`) adds that language to the switcher.
Keys missing from it fall back to English. Start from `frontend/deployra_panel/locales/en.json` and
`shared/deployra_common/locales/en.json`; a language plugin doesn't need any code.
