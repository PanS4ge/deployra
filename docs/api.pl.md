# API Deployry

Plik powstaje z kodu: `python scripts/api_docs.py`. Ta sama dokumentacja, z adresem Twojego panelu, jest w Ustawieniach → API.

API steruje Deployrą ze skryptów, GitHub Actions i własnych programów. Wszystkie adresy zaczynają się od `/api/v1`. Opis dla programów (OpenAPI) jest pod `/api/v1/openapi.json`.

## Początek

Token utworzysz w Ustawieniach → API. Wysyłaj go w nagłówku `Authorization: Bearer dpl_api_…`.

```bash
export TOKEN=dpl_api_…
curl -H "Authorization: Bearer $TOKEN" https://panel.example.com/api/v1
```

- Odpowiedzi i błędy to JSON. Błąd ma zawsze pole `error` z opisem.
- Dłuższe rzeczy (wdrożenie, kopia, usuwanie) zwracają od razu 202 i numer zadania. Sprawdzaj je pod `url` albo dodaj `?wait=30`, żeby chwilę poczekać.
- Kod 200 przy zadaniu znaczy tylko, że się skończyło. Czy się udało, mówi `status`: `ok` albo `error`.
- Token nigdy nie może więcej niż jego właściciel w tej chwili.
- Token do wybranych aplikacji albo projektu nie widzi reszty. Nie zamontuje też dysku węzła ani cudzego wolumenu.
- API nie daje dostępu SSH do węzłów.

## Prawa tokenu

| Prawo | Opis |
|---|---|
| `read` (podgląd) | Lista i stan aplikacji, projektów, stacków, węzłów i hostów proxy. Bez haseł i zmiennych |
| `deploy` (wdrażanie) | Wdrażanie, powrót do starszej wersji i aktualizacja stacka |
| `power` (start, stop, restart) | Uruchamianie, zatrzymywanie i restart |
| `logs` (logi) | Logi aplikacji, stacków i zadań |
| `metrics` (metryki) | Pomiary dla Prometheusa |
| `manage` (zmiana ustawień) | Tworzenie i zmiana aplikacji, projektów, stacków i godzin pracy |
| `env` (zmienne i hasła) | Odczyt i zmiana zmiennych oraz plików compose. To zwykle hasła |
| `backup` (kopie zapasowe) | Lista kopii, nowa kopia i przywracanie |
| `proxy` (hosty proxy) | Dodawanie i zmiana hostów proxy |
| `delete` (usuwanie) | Usuwanie aplikacji, projektów, stacków i hostów proxy |

## Błędy

Przykład: `{"error": "Nie ma takiej aplikacji"}`

| | |
|---|---|
| `400` | Zła wartość w danych |
| `401` | Brak tokenu, zły token albo po terminie |
| `403` | Token albo jego właściciel nie ma tego prawa |
| `404` | Nie ma takiej rzeczy albo ten token jej nie widzi |
| `409` | Teraz się nie da: trwa inne zadanie, węzeł nie odpowiada albo coś jest zajęte |
| `422` | Brak wymaganego pola, zły typ albo literówka w nazwie. `error` podaje nazwy pól |
| `502` | Węzeł zwrócił błąd |
| `504` | Węzeł nie odpowiedział na czas |

## Token, zadania i pomiary

### Sprawdź token

`GET /api/v1`

Mówi, co token może i których aplikacji dotyczy. `apps: null` oznacza wszystkie.

```bash
curl -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1
```

```json
{
  "token": "GitHub Actions",
  "scopes": [
    "deploy",
    "read"
  ],
  "apps": [
    "blog"
  ],
  "project": null
}
```

### Zadania

`GET /api/v1/jobs`

Zadania zlecone tym tokenem i ostatnie zadania aplikacji, które widzi. Bez logów.

| Pole | Typ | Opis |
|---|---|---|
| `limit` | integer | Ile zadań, najwyżej 100 (domyślnie: `20`) |

```bash
curl -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/jobs
```

```json
{
  "jobs": [
    {
      "id": "3f9c2a7be1d04c58",
      "kind": "deploy",
      "title": "Deploy blog",
      "status": "ok",
      "done": true,
      "error": null,
      "created": 1798653851.2,
      "finished": 1798653874.9
    }
  ]
}
```

### Stan zadania

`GET /api/v1/jobs/{job_id}`

`status` to `queued`, `running`, `ok` albo `error`. Pole `log` dostaje token z prawem `logs`.

| Pole | Typ | Opis |
|---|---|---|
| `job_id` \* | string | Numer zadania z pola `job` |
| `wait` | integer | Ile sekund czekać na koniec zadania, najwyżej 50 |

```bash
curl -H "Authorization: Bearer $TOKEN" \
  "https://panel.example.com/api/v1/jobs/3f9c2a7be1d04c58?wait=30"
```

```json
{
  "id": "3f9c2a7be1d04c58",
  "kind": "deploy",
  "title": "Deploy blog",
  "status": "ok",
  "done": true,
  "error": null,
  "created": 1798653851.2,
  "finished": 1798653874.9,
  "log": [
    "…"
  ]
}
```

### Pomiary dla Prometheusa

`GET /api/v1/metrics` · prawo: `metrics`

Zwykły tekst w formacie Prometheusa. Gotowy pulpit Grafany jest w Ustawieniach → API.

```bash
curl -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/metrics
```

```text
# TYPE deployra_app_running gauge
deployra_app_running{app="blog",node="node-1"} 1
```

## Aplikacje

### Lista aplikacji

`GET /api/v1/apps` · prawo: `read`

| Pole | Typ | Opis |
|---|---|---|
| `status` | string | Tylko aplikacje w tym stanie, np. `running` |
| `project` | string | Nazwa projektu albo jego numer |

```bash
curl -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/apps
```

```json
{
  "apps": [
    {
      "id": 12,
      "slug": "blog",
      "name": "Blog",
      "kind": "image",
      "status": "running",
      "domains": [
        "blog.example.com"
      ],
      "node": "node-1",
      "project": "Shop",
      "last_deploy_at": "2026-12-30T18:04:11+00:00",
      "last_error": null,
      "last_job": "3f9c2a7be1d04c58"
    }
  ]
}
```

### Aplikacja i jej ustawienia

`GET /api/v1/apps/{app}` · prawo: `read`

Ze zmiennych widać tylko nazwy. Plik compose dostaje token z prawem `env`, bo bywają w nim hasła.

| Pole | Typ | Opis |
|---|---|---|
| `app` \* | string | Nazwa aplikacji z adresu (`slug`) albo jej numer |

```bash
curl -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/apps/blog
```

```json
{
  "id": 12,
  "slug": "blog",
  "name": "Blog",
  "kind": "image",
  "status": "running",
  "domains": [
    "blog.example.com"
  ],
  "node": "node-1",
  "project": "Shop",
  "last_deploy_at": "2026-12-30T18:04:11+00:00",
  "last_error": null,
  "last_job": "3f9c2a7be1d04c58",
  "config": {
    "image": "ghost:5-alpine",
    "runtime": null,
    "git": null,
    "container_port": 2368,
    "host_port": 20003,
    "volumes": [
      "blog-content:/var/lib/ghost/content"
    ],
    "memory_mb": 512,
    "cpus": null,
    "health_path": null,
    "zero_downtime": false,
    "https": true,
    "force_ssl": true,
    "env_keys": [
      "NODE_ENV"
    ],
    "pinned": false
  },
  "hours": null,
  "usage": {
    "cpu": 1.4,
    "mem": 73400320,
    "containers": 1
  }
}
```

### Dodaj aplikację

`POST /api/v1/apps` · prawo: `manage`

Zapisuje i od razu wdraża. Z `dry_run=true` tylko sprawdza dane i pokazuje drogę ruchu. Token projektu dodaje aplikację do swojego projektu. Prywatne repozytorium dodaj w panelu, bo wymaga konta Git.

| Pole | Typ | Opis |
|---|---|---|
| `dry_run` | boolean | Tylko sprawdź, niczego nie zapisuj |
| `wait` | integer | Ile sekund czekać na koniec zadania, najwyżej 50 |
| `name` \* | string | Nazwa, najwyżej 60 znaków |
| `kind` \* | "image" \| "runtime" \| "compose" \| "git" \| "static" | `image` to obraz Dockera, `runtime` pliki z gotowym środowiskiem, `compose` plik compose, `git` repozytorium z Dockerfile, `static` strona statyczna |
| `node` \* | integer \| string | Nazwa węzła albo jego numer |
| `slug` | string | Nazwa w adresie, domyślnie z `name` |
| `image` | string | Obraz, np. `nginx:1.27-alpine` |
| `command` | string | Polecenie zamiast domyślnego z obrazu |
| `runtime` | string | Środowisko, np. `node-web`, `php`, `python-fastapi`. Błędna nazwa zwraca listę wszystkich |
| `start_command` | string | Polecenie startu dla `runtime` |
| `install_command` | string | Polecenie instalacji zależności dla `runtime` |
| `compose` | string | Cały plik docker-compose.yml |
| `expose_service` | string | Usługa z pliku compose, do której prowadzi domena |
| `git_url` | string | Adres repozytorium |
| `git_branch` | string | Gałąź, domyślnie główna |
| `dockerfile` | string | Ścieżka do Dockerfile w repozytorium |
| `build_context` | string | Folder w repozytorium, z którego się buduje |
| `git_static_dir` | string | Folder z gotową stroną statyczną w repozytorium |
| `container_port` | integer | Port, na którym aplikacja słucha w kontenerze |
| `host_port` | integer | Stały port na węźle. Puste oznacza wolny port z puli |
| `background` | boolean | Bot albo proces w tle: bez portu i domeny |
| `domains` | string[] | Domeny |
| `env` | object | Zmienne: nazwa i wartość |
| `volumes` | string[] | Wolumeny jako `źródło:cel` albo `źródło:cel:ro` |
| `memory_mb` | integer | Limit pamięci w MB |
| `cpus` | number | Limit procesora, np. `0.5` |
| `health_path` | string | Adres testu zdrowia, np. `/health` |
| `zero_downtime` | boolean | Wdrażaj bez przerwy w działaniu |
| `https` | boolean | Wystaw certyfikat i włącz HTTPS (domyślnie: `true`) |
| `force_ssl` | boolean | Przekierowuj HTTP na HTTPS (domyślnie: `true`) |
| `dns` | boolean | Dodaj rekord DNS w Cloudflare |
| `project` | integer \| string | Projekt: nazwa albo numer |
| `deploy` | boolean | Wdróż od razu (domyślnie: `true`) |

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"name": "Blog", "kind": "image", "node": "node-1", "image": "ghost:5-alpine", "container_port": 2368, "domains": ["blog.example.com"], "env": {"NODE_ENV": "production"}, "memory_mb": 512}' \
  https://panel.example.com/api/v1/apps
```

```json
{
  "app": {
    "id": 12,
    "slug": "blog",
    "name": "Blog",
    "kind": "image",
    "status": "deploying",
    "domains": [
      "blog.example.com"
    ],
    "node": "node-1",
    "project": "Shop",
    "last_deploy_at": "2026-12-30T18:04:11+00:00",
    "last_error": null,
    "last_job": "3f9c2a7be1d04c58"
  },
  "warnings": [],
  "job": "3f9c2a7be1d04c58",
  "status": "running",
  "error": null,
  "url": "/api/v1/jobs/3f9c2a7be1d04c58"
}
```

### Zmień aplikację

`PATCH /api/v1/apps/{app}` · prawo: `manage`

Zmienia tylko podane pola i wdraża od nowa. Z `deploy: false` zmiany wejdą przy następnym wdrożeniu. Zmienne mają osobny adres.

| Pole | Typ | Opis |
|---|---|---|
| `app` \* | string | Nazwa aplikacji z adresu (`slug`) albo jej numer |
| `wait` | integer | Ile sekund czekać na koniec zadania, najwyżej 50 |
| `name` | string | Nazwa, najwyżej 60 znaków |
| `image` | string | Obraz, np. `nginx:1.27-alpine` |
| `command` | string | Polecenie zamiast domyślnego z obrazu |
| `start_command` | string | Polecenie startu dla `runtime` |
| `install_command` | string | Polecenie instalacji zależności dla `runtime` |
| `compose` | string | Cały plik docker-compose.yml |
| `git_branch` | string | Gałąź, domyślnie główna |
| `container_port` | integer | Port w kontenerze. `0` to proces w tle bez portu |
| `host_port` | integer | Stały port na węźle. `0` wraca do portu z puli |
| `domains` | string[] | Nowa lista domen. Pusta lista je usuwa |
| `volumes` | string[] | Nowa lista wolumenów jako `źródło:cel` |
| `memory_mb` | integer | Limit pamięci w MB |
| `cpus` | number | Limit procesora, np. `0.5` |
| `health_path` | string | Adres testu zdrowia, np. `/health` |
| `zero_downtime` | boolean | Wdrażaj bez przerwy w działaniu |
| `https` | boolean | Wystaw certyfikat i włącz HTTPS |
| `force_ssl` | boolean | Przekierowuj HTTP na HTTPS |
| `project` | integer \| string | Projekt: nazwa albo numer. `null` wyjmuje aplikację z projektu |
| `deploy` | boolean | Wdróż od razu (domyślnie: `true`) |

```bash
curl -X PATCH -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"image": "ghost:5.90-alpine", "memory_mb": 768}' \
  https://panel.example.com/api/v1/apps/blog
```

```json
{
  "app": {
    "id": 12,
    "slug": "blog",
    "name": "Blog",
    "kind": "image",
    "status": "running",
    "domains": [
      "blog.example.com"
    ],
    "node": "node-1",
    "project": "Shop",
    "last_deploy_at": "2026-12-30T18:04:11+00:00",
    "last_error": null,
    "last_job": "3f9c2a7be1d04c58"
  },
  "job": "3f9c2a7be1d04c58",
  "status": "running",
  "error": null,
  "url": "/api/v1/jobs/3f9c2a7be1d04c58"
}
```

### Usuń aplikację

`DELETE /api/v1/apps/{app}` · prawo: `delete`

Usuwa kontener i domenę. Dane zostają, chyba że podasz `delete_data=true`. Tego nie da się cofnąć.

| Pole | Typ | Opis |
|---|---|---|
| `app` \* | string | Nazwa aplikacji z adresu (`slug`) albo jej numer |
| `delete_data` | boolean | Usuń też dane aplikacji |
| `wait` | integer | Ile sekund czekać na koniec zadania, najwyżej 50 |

```bash
curl -X DELETE -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/apps/blog
```

```json
{
  "job": "3f9c2a7be1d04c58",
  "status": "running",
  "error": null,
  "url": "/api/v1/jobs/3f9c2a7be1d04c58"
}
```

### Wdróż

`POST /api/v1/apps/{app}/deploy` · prawo: `deploy`

Pobiera najnowszy obraz albo commit i stawia kontener od nowa. Drugie wdrożenie w trakcie pierwszego dostaje 409 z numerem trwającego zadania.

| Pole | Typ | Opis |
|---|---|---|
| `app` \* | string | Nazwa aplikacji z adresu (`slug`) albo jej numer |
| `wait` | integer | Ile sekund czekać na koniec zadania, najwyżej 50 |

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  "https://panel.example.com/api/v1/apps/blog/deploy?wait=30"
```

```json
{
  "job": "3f9c2a7be1d04c58",
  "status": "running",
  "error": null,
  "url": "/api/v1/jobs/3f9c2a7be1d04c58"
}
```

### Uruchom aplikację

`POST /api/v1/apps/{app}/start` · prawo: `power`

| Pole | Typ | Opis |
|---|---|---|
| `app` \* | string | Nazwa aplikacji z adresu (`slug`) albo jej numer |

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/apps/blog/start
```

```json
{
  "app": "blog",
  "action": "start",
  "status": "running"
}
```

### Zatrzymaj aplikację

`POST /api/v1/apps/{app}/stop` · prawo: `power`

| Pole | Typ | Opis |
|---|---|---|
| `app` \* | string | Nazwa aplikacji z adresu (`slug`) albo jej numer |

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/apps/blog/stop
```

```json
{
  "app": "blog",
  "action": "stop",
  "status": "stopped"
}
```

### Zrestartuj aplikację

`POST /api/v1/apps/{app}/restart` · prawo: `power`

| Pole | Typ | Opis |
|---|---|---|
| `app` \* | string | Nazwa aplikacji z adresu (`slug`) albo jej numer |

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/apps/blog/restart
```

```json
{
  "app": "blog",
  "action": "restart",
  "status": "running"
}
```

### Logi aplikacji

`GET /api/v1/apps/{app}/logs` · prawo: `logs`

| Pole | Typ | Opis |
|---|---|---|
| `app` \* | string | Nazwa aplikacji z adresu (`slug`) albo jej numer |
| `tail` | integer | Ile ostatnich linii (domyślnie: `100`) |

```bash
curl -H "Authorization: Bearer $TOKEN" \
  "https://panel.example.com/api/v1/apps/blog/logs?tail=50"
```

```json
{
  "app": "blog",
  "tail": 50,
  "lines": [
    "…"
  ]
}
```

### Zużycie procesora i pamięci

`GET /api/v1/apps/{app}/usage` · prawo: `read`

Ostatni pomiar, najwyżej sprzed 3 minut. `cpu` w procentach jednego rdzenia, `mem` w bajtach. `null`, gdy aplikacja nie działa.

| Pole | Typ | Opis |
|---|---|---|
| `app` \* | string | Nazwa aplikacji z adresu (`slug`) albo jej numer |

```bash
curl -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/apps/blog/usage
```

```json
{
  "app": "blog",
  "usage": {
    "cpu": 1.4,
    "mem": 73400320,
    "containers": 1
  }
}
```

## Zmienne środowiskowe

### Odczytaj zmienne

`GET /api/v1/apps/{app}/env` · prawo: `env`

Zwraca nazwy razem z wartościami, więc dawaj to prawo ostrożnie.

| Pole | Typ | Opis |
|---|---|---|
| `app` \* | string | Nazwa aplikacji z adresu (`slug`) albo jej numer |

```bash
curl -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/apps/blog/env
```

```json
{
  "app": "blog",
  "env": {
    "NODE_ENV": "production"
  }
}
```

### Zmień wybrane zmienne

`PATCH /api/v1/apps/{app}/env` · prawo: `env`

Pozostałe zmienne zostają. Gdy nic się nie zmienia, aplikacja nie jest wdrażana od nowa.

| Pole | Typ | Opis |
|---|---|---|
| `app` \* | string | Nazwa aplikacji z adresu (`slug`) albo jej numer |
| `wait` | integer | Ile sekund czekać na koniec zadania, najwyżej 50 |
| `set` | object | Zmienne do dodania albo zmiany |
| `unset` | string[] | Nazwy zmiennych do usunięcia |
| `deploy` | boolean | Wdróż od razu (domyślnie: `true`) |

```bash
curl -X PATCH -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"set": {"LOG_LEVEL": "info"}, "unset": ["DEBUG"]}' \
  https://panel.example.com/api/v1/apps/blog/env
```

```json
{
  "app": {
    "id": 12,
    "slug": "blog",
    "name": "Blog",
    "kind": "image",
    "status": "running",
    "domains": [
      "blog.example.com"
    ],
    "node": "node-1",
    "project": "Shop",
    "last_deploy_at": "2026-12-30T18:04:11+00:00",
    "last_error": null,
    "last_job": "3f9c2a7be1d04c58"
  },
  "job": "3f9c2a7be1d04c58",
  "status": "running",
  "error": null,
  "url": "/api/v1/jobs/3f9c2a7be1d04c58"
}
```

### Zastąp wszystkie zmienne

`PUT /api/v1/apps/{app}/env` · prawo: `env`

Zmienne, których nie ma w `env`, znikają.

| Pole | Typ | Opis |
|---|---|---|
| `app` \* | string | Nazwa aplikacji z adresu (`slug`) albo jej numer |
| `wait` | integer | Ile sekund czekać na koniec zadania, najwyżej 50 |
| `env` \* | object | Zmienne: nazwa i wartość |
| `deploy` | boolean | Wdróż od razu (domyślnie: `true`) |

```bash
curl -X PUT -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"env": {"NODE_ENV": "production", "LOG_LEVEL": "info"}, "deploy": false}' \
  https://panel.example.com/api/v1/apps/blog/env
```

```json
{
  "app": {
    "id": 12,
    "slug": "blog",
    "name": "Blog",
    "kind": "image",
    "status": "running",
    "domains": [
      "blog.example.com"
    ],
    "node": "node-1",
    "project": "Shop",
    "last_deploy_at": "2026-12-30T18:04:11+00:00",
    "last_error": null,
    "last_job": "3f9c2a7be1d04c58"
  },
  "job": null
}
```

## Wersje

### Wdrożone wersje

`GET /api/v1/apps/{app}/versions` · prawo: `read`

Od najnowszej. `exact` mówi, czy da się wrócić dokładnie do tego obrazu albo commita.

| Pole | Typ | Opis |
|---|---|---|
| `app` \* | string | Nazwa aplikacji z adresu (`slug`) albo jej numer |

```bash
curl -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/apps/blog/versions
```

```json
{
  "app": "blog",
  "pinned": false,
  "versions": [
    {
      "id": 41,
      "at": 1798653874.9,
      "current": true,
      "title": "ghost:5-alpine",
      "ref": "9f2c1b7a04de",
      "exact": true,
      "changes": []
    }
  ]
}
```

### Wróć do wersji

`POST /api/v1/apps/{app}/versions/{version_id}/restore` · prawo: `deploy`

Aplikacja zostaje przy tej wersji, dopóki nie wrócisz do najnowszej. `with_settings` wymaga też prawa `manage`.

| Pole | Typ | Opis |
|---|---|---|
| `app` \* | string | Nazwa aplikacji z adresu (`slug`) albo jej numer |
| `version_id` \* | integer | Numer z listy wersji |
| `wait` | integer | Ile sekund czekać na koniec zadania, najwyżej 50 |
| `with_settings` | boolean | Przywróć też ówczesne ustawienia i zmienne |

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"with_settings": false}' \
  https://panel.example.com/api/v1/apps/blog/versions/41/restore
```

```json
{
  "job": "3f9c2a7be1d04c58",
  "status": "running",
  "error": null,
  "url": "/api/v1/jobs/3f9c2a7be1d04c58"
}
```

### Wróć do najnowszej

`POST /api/v1/apps/{app}/versions/latest` · prawo: `deploy`

Wdraża to, na co teraz wskazuje tag albo gałąź.

| Pole | Typ | Opis |
|---|---|---|
| `app` \* | string | Nazwa aplikacji z adresu (`slug`) albo jej numer |
| `wait` | integer | Ile sekund czekać na koniec zadania, najwyżej 50 |

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/apps/blog/versions/latest
```

```json
{
  "job": "3f9c2a7be1d04c58",
  "status": "running",
  "error": null,
  "url": "/api/v1/jobs/3f9c2a7be1d04c58"
}
```

## Godziny pracy

### Odczytaj godziny pracy

`GET /api/v1/apps/{app}/hours` · prawo: `read`

`hours: null` oznacza, że aplikacja działa cały czas.

| Pole | Typ | Opis |
|---|---|---|
| `app` \* | string | Nazwa aplikacji z adresu (`slug`) albo jej numer |

```bash
curl -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/apps/blog/hours
```

```json
{
  "app": "blog",
  "hours": {
    "on": true,
    "zone": "Europe/Warsaw",
    "windows": [
      {
        "days": [
          0,
          1,
          2,
          3,
          4
        ],
        "from": "08:00",
        "to": "18:00"
      }
    ]
  },
  "next": "Stops today at 18:00"
}
```

### Ustaw godziny pracy

`PUT /api/v1/apps/{app}/hours` · prawo: `manage`

Aplikacja włącza się i wyłącza sama. Plan zaczyna działać w ciągu minuty, a ręczny start lub stop trzyma się do najbliższej zmiany z planu.

| Pole | Typ | Opis |
|---|---|---|
| `app` \* | string | Nazwa aplikacji z adresu (`slug`) albo jej numer |
| `windows` \* | object[] | Kiedy aplikacja ma działać, najwyżej 14 przedziałów |
| `windows[].days` \* | integer[] | Dni: `0` to poniedziałek, `6` niedziela |
| `windows[].from` \* | string | Od, np. `08:00` |
| `windows[].to` \* | string | Do, np. `18:00`. Wcześniejsze niż początek znaczy następny dzień, równe całą dobę |
| `zone` | string | Strefa czasowa, np. `Europe/Warsaw`. Puste oznacza zegar serwera |

```bash
curl -X PUT -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"zone": "Europe/Warsaw", "windows": [{"days": [0, 1, 2, 3, 4], "from": "08:00", "to": "18:00"}]}' \
  https://panel.example.com/api/v1/apps/blog/hours
```

```json
{
  "app": "blog",
  "hours": {
    "on": true,
    "zone": "Europe/Warsaw",
    "windows": [
      {
        "days": [
          0,
          1,
          2,
          3,
          4
        ],
        "from": "08:00",
        "to": "18:00"
      }
    ]
  },
  "next": "Stops today at 18:00"
}
```

### Wyłącz godziny pracy

`DELETE /api/v1/apps/{app}/hours` · prawo: `manage`

Aplikacja zostaje w takim stanie, w jakim jest.

| Pole | Typ | Opis |
|---|---|---|
| `app` \* | string | Nazwa aplikacji z adresu (`slug`) albo jej numer |

```bash
curl -X DELETE -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/apps/blog/hours
```

```json
{
  "app": "blog",
  "hours": null,
  "next": null
}
```

## Kopie zapasowe

### Kopie aplikacji

`GET /api/v1/apps/{app}/backups` · prawo: `backup`

| Pole | Typ | Opis |
|---|---|---|
| `app` \* | string | Nazwa aplikacji z adresu (`slug`) albo jej numer |

```bash
curl -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/apps/blog/backups
```

```json
{
  "app": "blog",
  "schedule": {
    "cron": "0 3 * * *",
    "retention": 7,
    "enabled": 1,
    "last_status": "ok",
    "last_run_at": 1798599600.0
  },
  "backups": [
    {
      "name": "vol-4-20261230-030000.tar.gz.enc",
      "size": 10485760,
      "stamp": "20261230-030000"
    }
  ],
  "error": null
}
```

### Zrób kopię teraz

`POST /api/v1/apps/{app}/backups` · prawo: `backup`

Harmonogram kopii ustaw najpierw w panelu. Bez niego odpowiedź to 409.

| Pole | Typ | Opis |
|---|---|---|
| `app` \* | string | Nazwa aplikacji z adresu (`slug`) albo jej numer |
| `wait` | integer | Ile sekund czekać na koniec zadania, najwyżej 50 |

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/apps/blog/backups
```

```json
{
  "job": "3f9c2a7be1d04c58",
  "status": "running",
  "error": null,
  "url": "/api/v1/jobs/3f9c2a7be1d04c58"
}
```

### Przywróć kopię

`POST /api/v1/apps/{app}/backups/restore` · prawo: `backup`

Zastępuje obecne dane aplikacji tymi z kopii.

| Pole | Typ | Opis |
|---|---|---|
| `app` \* | string | Nazwa aplikacji z adresu (`slug`) albo jej numer |
| `wait` | integer | Ile sekund czekać na koniec zadania, najwyżej 50 |
| `name` \* | string | Nazwa kopii z listy |

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"name": "vol-4-20261230-030000.tar.gz.enc"}' \
  https://panel.example.com/api/v1/apps/blog/backups/restore
```

```json
{
  "job": "3f9c2a7be1d04c58",
  "status": "running",
  "error": null,
  "url": "/api/v1/jobs/3f9c2a7be1d04c58"
}
```

## Projekty

### Lista projektów

`GET /api/v1/projects` · prawo: `read`

```bash
curl -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/projects
```

```json
{
  "projects": [
    {
      "id": 3,
      "name": "Shop",
      "color": "violet",
      "note": "",
      "apps": [
        "blog",
        "shop"
      ],
      "stacks": [
        {
          "node": "node-1",
          "ep": "local",
          "name": "monitoring"
        }
      ],
      "databases": [
        "shop-db"
      ]
    }
  ]
}
```

### Projekt

`GET /api/v1/projects/{project}` · prawo: `read`

| Pole | Typ | Opis |
|---|---|---|
| `project` \* | string | Nazwa projektu albo jego numer |

```bash
curl -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/projects/3
```

```json
{
  "id": 3,
  "name": "Shop",
  "color": "violet",
  "note": "",
  "apps": [
    "blog",
    "shop"
  ],
  "stacks": [
    {
      "node": "node-1",
      "ep": "local",
      "name": "monitoring"
    }
  ],
  "databases": [
    "shop-db"
  ]
}
```

### Dodaj projekt

`POST /api/v1/projects` · prawo: `manage`

| Pole | Typ | Opis |
|---|---|---|
| `name` \* | string | Nazwa, najwyżej 60 znaków |
| `color` | string | `violet`, `blue`, `teal`, `green`, `amber`, `red`, `pink` albo `gray` |
| `note` | string | Notatka |

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"name": "Shop", "color": "violet"}' \
  https://panel.example.com/api/v1/projects
```

```json
{
  "id": 3,
  "name": "Shop",
  "color": "violet",
  "note": "",
  "apps": [],
  "stacks": [],
  "databases": []
}
```

### Zmień projekt

`PATCH /api/v1/projects/{project}` · prawo: `manage`

| Pole | Typ | Opis |
|---|---|---|
| `project` \* | string | Nazwa projektu albo jego numer |
| `name` | string | Nazwa, najwyżej 60 znaków |
| `color` | string | `violet`, `blue`, `teal`, `green`, `amber`, `red`, `pink` albo `gray` |
| `note` | string | Notatka |

```bash
curl -X PATCH -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"note": "Online shop"}' \
  https://panel.example.com/api/v1/projects/3
```

```json
{
  "id": 3,
  "name": "Shop",
  "color": "violet",
  "note": "Online shop",
  "apps": [
    "blog",
    "shop"
  ],
  "stacks": [
    {
      "node": "node-1",
      "ep": "local",
      "name": "monitoring"
    }
  ],
  "databases": [
    "shop-db"
  ]
}
```

### Usuń projekt

`DELETE /api/v1/projects/{project}` · prawo: `delete`

Znika tylko projekt i dostęp, który z niego wynikał. Aplikacje, stacki i bazy zostają.

| Pole | Typ | Opis |
|---|---|---|
| `project` \* | string | Nazwa projektu albo jego numer |

```bash
curl -X DELETE -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/projects/3
```

```json
{
  "deleted": "Shop"
}
```

### Uruchom cały projekt

`POST /api/v1/projects/{project}/start` · prawo: `power`

| Pole | Typ | Opis |
|---|---|---|
| `project` \* | string | Nazwa projektu albo jego numer |
| `wait` | integer | Ile sekund czekać na koniec zadania, najwyżej 50 |

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/projects/3/start
```

```json
{
  "job": "3f9c2a7be1d04c58",
  "status": "running",
  "error": null,
  "url": "/api/v1/jobs/3f9c2a7be1d04c58"
}
```

### Zatrzymaj cały projekt

`POST /api/v1/projects/{project}/stop` · prawo: `power`

| Pole | Typ | Opis |
|---|---|---|
| `project` \* | string | Nazwa projektu albo jego numer |
| `wait` | integer | Ile sekund czekać na koniec zadania, najwyżej 50 |

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/projects/3/stop
```

```json
{
  "job": "3f9c2a7be1d04c58",
  "status": "running",
  "error": null,
  "url": "/api/v1/jobs/3f9c2a7be1d04c58"
}
```

### Zrestartuj cały projekt

`POST /api/v1/projects/{project}/restart` · prawo: `power`

| Pole | Typ | Opis |
|---|---|---|
| `project` \* | string | Nazwa projektu albo jego numer |
| `wait` | integer | Ile sekund czekać na koniec zadania, najwyżej 50 |

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/projects/3/restart
```

```json
{
  "job": "3f9c2a7be1d04c58",
  "status": "running",
  "error": null,
  "url": "/api/v1/jobs/3f9c2a7be1d04c58"
}
```

## Stacki

### Lista stacków

`GET /api/v1/stacks` · prawo: `read`

Pyta wszystkie sparowane węzły. Stacki węzła, który nie odpowiada, są pominięte.

| Pole | Typ | Opis |
|---|---|---|
| `node` | string | Nazwa węzła albo jego numer |

```bash
curl -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/stacks
```

```json
{
  "stacks": [
    {
      "node": "node-1",
      "ep": "local",
      "name": "monitoring",
      "project": "Shop"
    }
  ]
}
```

### Stack i jego usługi

`GET /api/v1/stacks/{node}/{name}` · prawo: `read`

Token z prawem `env` dostaje też pola `compose` i `env`.

| Pole | Typ | Opis |
|---|---|---|
| `node` \* | string | Nazwa węzła albo jego numer |
| `name` \* | string | Nazwa stacka |
| `ep` | string | Który Docker węzła: `local` albo `ct-<numer>` na Proxmoxie (domyślnie: `"local"`) |

```bash
curl -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/stacks/node-1/monitoring
```

```json
{
  "node": "node-1",
  "ep": "local",
  "name": "monitoring",
  "project": "Shop",
  "git": false,
  "services": [
    {
      "name": "web",
      "image": "nginx:alpine",
      "running": 1
    }
  ]
}
```

### Zapisz i wdróż stack

`PUT /api/v1/stacks/{node}/{name}` · prawo: `manage`

Tworzy stack albo zastępuje plik istniejącego. Bez pola `env` zostają dotychczasowe zmienne. Stack z repozytorium zmienia się w repozytorium.

| Pole | Typ | Opis |
|---|---|---|
| `node` \* | string | Nazwa węzła albo jego numer |
| `name` \* | string | Nazwa stacka |
| `ep` | string | Który Docker węzła: `local` albo `ct-<numer>` na Proxmoxie (domyślnie: `"local"`) |
| `wait` | integer | Ile sekund czekać na koniec zadania, najwyżej 50 |
| `compose` \* | string | Cały plik docker-compose.yml |
| `env` | object | Zmienne: nazwa i wartość. Bez tego pola zostają obecne |
| `note` | string | Notatka |
| `pull` | boolean | Pobierz przed startem nowe obrazy |

```bash
curl -X PUT -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"compose": "services:\n  web:\n    image: nginx:alpine\n    ports: ['\''20080:80'\'']\n", "env": {"TZ": "Europe/Warsaw"}, "note": "nginx alpine"}' \
  https://panel.example.com/api/v1/stacks/node-1/monitoring
```

```json
{
  "job": "3f9c2a7be1d04c58",
  "status": "running",
  "error": null,
  "url": "/api/v1/jobs/3f9c2a7be1d04c58"
}
```

### Zaktualizuj stack

`POST /api/v1/stacks/{node}/{name}/update` · prawo: `deploy`

Pobiera nowe obrazy, a przy stacku z repozytorium także najnowszy commit.

| Pole | Typ | Opis |
|---|---|---|
| `node` \* | string | Nazwa węzła albo jego numer |
| `name` \* | string | Nazwa stacka |
| `ep` | string | Który Docker węzła: `local` albo `ct-<numer>` na Proxmoxie (domyślnie: `"local"`) |
| `wait` | integer | Ile sekund czekać na koniec zadania, najwyżej 50 |

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/stacks/node-1/monitoring/update
```

```json
{
  "job": "3f9c2a7be1d04c58",
  "status": "running",
  "error": null,
  "url": "/api/v1/jobs/3f9c2a7be1d04c58"
}
```

### Uruchom stack

`POST /api/v1/stacks/{node}/{name}/start` · prawo: `power`

| Pole | Typ | Opis |
|---|---|---|
| `node` \* | string | Nazwa węzła albo jego numer |
| `name` \* | string | Nazwa stacka |
| `ep` | string | Który Docker węzła: `local` albo `ct-<numer>` na Proxmoxie (domyślnie: `"local"`) |
| `wait` | integer | Ile sekund czekać na koniec zadania, najwyżej 50 |

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/stacks/node-1/monitoring/start
```

```json
{
  "job": "3f9c2a7be1d04c58",
  "status": "running",
  "error": null,
  "url": "/api/v1/jobs/3f9c2a7be1d04c58"
}
```

### Zatrzymaj stack

`POST /api/v1/stacks/{node}/{name}/stop` · prawo: `power`

| Pole | Typ | Opis |
|---|---|---|
| `node` \* | string | Nazwa węzła albo jego numer |
| `name` \* | string | Nazwa stacka |
| `ep` | string | Który Docker węzła: `local` albo `ct-<numer>` na Proxmoxie (domyślnie: `"local"`) |
| `wait` | integer | Ile sekund czekać na koniec zadania, najwyżej 50 |

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/stacks/node-1/monitoring/stop
```

```json
{
  "job": "3f9c2a7be1d04c58",
  "status": "running",
  "error": null,
  "url": "/api/v1/jobs/3f9c2a7be1d04c58"
}
```

### Zrestartuj stack

`POST /api/v1/stacks/{node}/{name}/restart` · prawo: `power`

| Pole | Typ | Opis |
|---|---|---|
| `node` \* | string | Nazwa węzła albo jego numer |
| `name` \* | string | Nazwa stacka |
| `ep` | string | Który Docker węzła: `local` albo `ct-<numer>` na Proxmoxie (domyślnie: `"local"`) |
| `wait` | integer | Ile sekund czekać na koniec zadania, najwyżej 50 |

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/stacks/node-1/monitoring/restart
```

```json
{
  "job": "3f9c2a7be1d04c58",
  "status": "running",
  "error": null,
  "url": "/api/v1/jobs/3f9c2a7be1d04c58"
}
```

### Logi stacka

`GET /api/v1/stacks/{node}/{name}/logs` · prawo: `logs`

| Pole | Typ | Opis |
|---|---|---|
| `node` \* | string | Nazwa węzła albo jego numer |
| `name` \* | string | Nazwa stacka |
| `ep` | string | Który Docker węzła: `local` albo `ct-<numer>` na Proxmoxie (domyślnie: `"local"`) |
| `tail` | integer | Ile ostatnich linii (domyślnie: `100`) |
| `service` | string | Tylko ta usługa |

```bash
curl -H "Authorization: Bearer $TOKEN" \
  "https://panel.example.com/api/v1/stacks/node-1/monitoring/logs?tail=50&service=web"
```

```json
{
  "stack": "monitoring",
  "lines": [
    {
      "at": "2026-12-30T18:04:11.120Z",
      "service": "web",
      "line": "…"
    }
  ]
}
```

### Usuń stack

`DELETE /api/v1/stacks/{node}/{name}` · prawo: `delete`

Wolumeny z danymi zostają, chyba że podasz `volumes=true`. Tego nie da się cofnąć.

| Pole | Typ | Opis |
|---|---|---|
| `node` \* | string | Nazwa węzła albo jego numer |
| `name` \* | string | Nazwa stacka |
| `ep` | string | Który Docker węzła: `local` albo `ct-<numer>` na Proxmoxie (domyślnie: `"local"`) |
| `volumes` | boolean | Usuń też wolumeny z danymi |
| `wait` | integer | Ile sekund czekać na koniec zadania, najwyżej 50 |

```bash
curl -X DELETE -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/stacks/node-1/monitoring
```

```json
{
  "job": "3f9c2a7be1d04c58",
  "status": "running",
  "error": null,
  "url": "/api/v1/jobs/3f9c2a7be1d04c58"
}
```

## Węzły

### Lista węzłów

`GET /api/v1/nodes` · prawo: `read`

```bash
curl -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/nodes
```

```json
{
  "nodes": [
    {
      "id": 1,
      "name": "node-1",
      "status": "paired",
      "version": "6.0.0"
    }
  ]
}
```

### Węzeł i jego zasoby

`GET /api/v1/nodes/{node}` · prawo: `read`

`usage` to ostatni pomiar: `cpu`, `ram`, `swap` i `disk` w procentach, reszta w bajtach.

| Pole | Typ | Opis |
|---|---|---|
| `node` \* | string | Nazwa węzła albo jego numer |

```bash
curl -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/nodes/node-1
```

```json
{
  "id": 1,
  "name": "node-1",
  "status": "paired",
  "version": "6.0.0",
  "port_pool": [
    20000,
    29999
  ],
  "apps": [
    "blog"
  ],
  "usage": {
    "cpu": 7.5,
    "ram": 41.0,
    "swap": 0,
    "disk": 38.2,
    "ram_used": 1717986918,
    "ram_total": 4190109696,
    "disk_used": 20401094656,
    "disk_total": 53417607168,
    "load": [
      0.2,
      0.3,
      0.2
    ]
  }
}
```

## Hosty proxy

### Lista hostów proxy

`GET /api/v1/proxy-hosts` · prawo: `read`

Domeny aplikacji też tu są, z nazwą aplikacji w polu `app`.

```bash
curl -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/proxy-hosts
```

```json
{
  "hosts": [
    {
      "id": 7,
      "domains": [
        "app.example.com"
      ],
      "node": "node-1",
      "port": 20005,
      "target": null,
      "https": true,
      "ssl_forced": true,
      "enabled": true,
      "app": null
    }
  ]
}
```

### Dodaj host proxy

`POST /api/v1/proxy-hosts` · prawo: `proxy`

Podaj `node` i `port` albo `target`. Gdy domena nie ma jeszcze certyfikatu, odpowiedź zawiera zadanie, które go wystawia.

| Pole | Typ | Opis |
|---|---|---|
| `wait` | integer | Ile sekund czekać na koniec zadania, najwyżej 50 |
| `domains` \* | string[] | Domeny |
| `node` | integer \| string | Nazwa węzła albo jego numer |
| `port` | integer | Port na węźle |
| `scheme` | "http" \| "https" | Jak bramka łączy się z usługą (domyślnie: `"http"`) |
| `target` | string | Dowolny adres zamiast węzła, np. `http://192.168.1.10:8123` |
| `https` | boolean | Wystaw certyfikat i włącz HTTPS (domyślnie: `true`) |
| `ssl_forced` | boolean | Przekierowuj HTTP na HTTPS (domyślnie: `true`) |
| `websockets` | boolean | Przepuszczaj WebSockety (domyślnie: `true`) |
| `max_body_mb` | integer | Największy wysyłany plik w MB, `0` bez limitu (domyślnie: `100`) |

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"domains": ["app.example.com"], "node": "node-1", "port": 20005}' \
  https://panel.example.com/api/v1/proxy-hosts
```

```json
{
  "host": {
    "id": 7,
    "domains": [
      "app.example.com"
    ],
    "node": "node-1",
    "port": 20005,
    "target": null,
    "https": true,
    "ssl_forced": true,
    "enabled": true,
    "app": null
  },
  "gateway": "OK",
  "job": "3f9c2a7be1d04c58",
  "status": "running",
  "error": null,
  "url": "/api/v1/jobs/3f9c2a7be1d04c58"
}
```

### Zmień host proxy

`PATCH /api/v1/proxy-hosts/{host_id}` · prawo: `proxy`

Zmienia tylko podane pola. Domenę aplikacji zmień przy aplikacji.

| Pole | Typ | Opis |
|---|---|---|
| `host_id` \* | integer | Numer hosta proxy |
| `wait` | integer | Ile sekund czekać na koniec zadania, najwyżej 50 |
| `domains` | string[] | Domeny |
| `node` | integer \| string | Nazwa węzła albo jego numer |
| `port` | integer | Port na węźle |
| `scheme` | "http" \| "https" | Jak bramka łączy się z usługą |
| `target` | string | Dowolny adres zamiast węzła, np. `http://192.168.1.10:8123` |
| `https` | boolean | Wystaw certyfikat i włącz HTTPS |
| `ssl_forced` | boolean | Przekierowuj HTTP na HTTPS |
| `websockets` | boolean | Przepuszczaj WebSockety |
| `max_body_mb` | integer | Największy wysyłany plik w MB, `0` bez limitu |

```bash
curl -X PATCH -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"port": 20006}' \
  https://panel.example.com/api/v1/proxy-hosts/7
```

```json
{
  "host": {
    "id": 7,
    "domains": [
      "app.example.com"
    ],
    "node": "node-1",
    "port": 20006,
    "target": null,
    "https": true,
    "ssl_forced": true,
    "enabled": true,
    "app": null
  },
  "gateway": "OK",
  "job": null
}
```

### Usuń host proxy

`DELETE /api/v1/proxy-hosts/{host_id}` · prawo: `delete`

| Pole | Typ | Opis |
|---|---|---|
| `host_id` \* | integer | Numer hosta proxy |

```bash
curl -X DELETE -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/proxy-hosts/7
```

```json
{
  "deleted": [
    "app.example.com"
  ],
  "gateway": "OK"
}
```
