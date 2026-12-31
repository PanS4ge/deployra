# Deployra ✦

[English](README.md) · **Polski**

**Coolify dla LowEndów.** Jedno miejsce do deployu: aplikacja → domena → DNS → certyfikat → tunel do domu.
Zastępuje zestaw *strona z FTP + Portainer + Nginx Proxy Manager (×2 z WireGuardem)* i działa na 512 MB RAM.

```
                      Internet (80/443 albo Cloudflare Tunnel)
                                   │
 ┌──────────── VPS ────────────────▼──────────────────────────┐
 │ Deployra-WG   hub WireGuard 10.66.0.1 · nginx · lego · cloudflared │
 └──────┬──────────────────────────────┬──────────────────────┘
        │ tunel WG                     │ tunel WG
 ┌──────▼─────────────┐        ┌───────▼──────────────────────┐
 │ Deployra (panel)   │──wg──► │ Deployra Backend 10.66.0.N   │
 │ gdziekolwiek       │ HMAC   │ Docker, stacki, aplikacje,   │
 └────────────────────┘        │ Git, SFTP, terminal, Proxmox │
                               └──────────────────────────────┘
```

Ruch publiczny idzie **jednym skokiem**: `nginx na bramce → wg0 → węzeł → kontener` (zamiast NPM → NPM-z-WG → host).

## Co potrafi

| Obszar | Funkcje |
|---|---|
| **Aplikacje** | kreator: obraz Dockera, **wklejone polecenie `docker run`**, docker-compose, strona statyczna (ZIP + SFTP), repozytorium Git (z Dockerfile albo bez niego, z podłączonym kontem GitHub, Gitea, Forgejo lub GitLab, automatycznym wdrożeniem po zmianie i **podglądem pull requestów** pod osobnym adresem) · domena, rekord DNS w Cloudflare, Let's Encrypt i test przez tunel w jednym kroku · **historia 15 wersji** z powrotem jednym kliknięciem · opcjonalnie **bez przestojów** · zmienne na etapie budowania, edytor `.env`, zmienne współdzielone · zadania cykliczne (cron) w kontenerze · **internet przez WireGuard**: przełącznik na stronie aplikacji kieruje ruch wychodzący kontenera przez Twój plik `wg0.conf` albo serwer WireGuard bramki, a gdy tunel padnie, aplikacja traci internet zamiast pokazać IP węzła (nie dotyczy stacków compose) · **usypianie**: strona bez odwiedzin zatrzymuje się i zwalnia RAM, a pierwsze wejście ją budzi · **szybkie ustawienia**: podpinasz plik JSON/YAML/TOML/`.env` z kontenera i zmieniasz wybrane wartości ze strony aplikacji · **jeden adres SFTP dla wszystkich węzłów**: bramka daje jeden port, a login wybiera węzeł, więc klient nie potrzebuje WireGuarda (logowanie hasłem) |
| **Hangar (katalog aplikacji)** | bazy danych i **serwery gier** jednym kliknięciem (Minecraft, Terraria, Valheim, Factorio, Palworld, Satisfactory, Counter-Strike 2, 7 Days to Die, Necesse, Enshrouded), a dalej wyszukiwarka ponad tysiąca projektów z [selfh.st](https://selfh.st/apps/): panel znajduje polecenie instalacji w repozytorium projektu i wypełnia nim kreator |
| **Docker** (zamiast Portainera) | kontenery, logi i statystyki na żywo, terminal w przeglądarce, obrazy, wolumeny, sieci, stacki compose (**z pliku albo prosto z repozytorium Git**, kopie zapasowe, automatyczne aktualizacje obrazów, profile, akcje na pojedynczych usługach, historia wersji i **powrót do działającej wersji**, wspólne logi, wgrywanie plików obok `compose.yaml`: Dockerfile, kod, konfiguracja, ZIP) · menedżer plików (także całe foldery: wgrywanie i pobieranie jako ZIP; działa też w kontenerze, który się wywalił: przeglądasz, edytujesz i wgrywasz pliki, a potem uruchamiasz go ponownie) · **zamiana kontenera albo stacka na aplikację Deployry** (także z Portainera) bez ruszania wolumenów · szybkie akcje dla baz i webserwerów (zrzut SQL, VACUUM, procesy, `df -h`) |
| **Proxmox** | backend na hoście Proxmoxa pokazuje **każdy kontener LXC z Dockerem** — bez instalowania agenta w każdym CT |
| **Proxy** (zamiast NPM) | hosty proxy, przekierowania, hosty 404, własna strona 404 dla nieznanych domen (plik HTML pokazywany przez bramkę), streamy TCP/UDP, listy dostępu, własne lokacje, surowy `advanced` nginx z automatycznym rollbackiem · HTTP/3 (QUIC) · **logowanie Deployra** przed dowolną aplikacją · **diagnostyka domeny krok po kroku** (DNS, certyfikat, droga do aplikacji, HTTPS z zewnątrz — każdy problem z podpowiedzią) i **samonaprawa HTTPS** (domena bez certyfikatu dostaje go sama) · dla każdej domeny **blokada krajów**, **limit zapytań** z jednego adresu i **przerwa techniczna** ze stroną „zaraz wracamy” |
| **Import z NPM** | z pliku `database.sqlite` (razem z hasłami list dostępu) albo przez API; mapowanie starych adresów na węzły; certyfikaty przenoszone albo wystawiane na nowo |
| **Tunel** | hub WireGuard, dołączanie węzłów tokenem, routing podsieci LAN (NAS, Home Assistant…), węzły widzą się nawzajem · kilka bramek, także czysty nginx bez WireGuarda · węzły za **zewnętrznym WireGuardem** (wg-easy) |
| **Serwer WireGuard** (zamiast wg-easy) | klienci VPN dla ludzi i urządzeń w bramce: konfiguracje i kody QR, włączanie/wyłączanie, daty wygaśnięcia, ruch, alert, gdy wybrany klient zniknie · zawsze włączony, po awarii wstaje sam · działa na bramce, bez osobnego kontenera |
| **Cloudflare** | rekordy A/AAAA per host (bez wildcarda), certyfikaty wildcard (DNS-01), **Cloudflare Tunnel** (cloudflared — bez publicznego IP i otwartych portów) |
| **Odwiedziny** | unikalni i powracający per domena, wykresy jak w Cloudflare — bez ciasteczek, bez botów, liczone na bramce z logów nginx |
| **Podatności (CVE)** | skan oprogramowania w kontenerach (PHP, Node, Python, nginx, bazy… z metadanych obrazów) i zależności aplikacji (composer.lock, package-lock.json, poetry.lock…) w bazie OSV.dev, oznaczenie wykorzystywanych w atakach (CISA KEV), alerty i naprawa jednym kliknięciem (wdrożenie ze świeżym obrazem), ukrywanie tego, co Cię nie obchodzi — bez klucza API |
| **Aktualizacje aplikacji** | nowy build tego samego tagu (`php:8.3-apache`, `ghost:5-alpine`) i nowsze wersje przypiętych tagów (`grafana:11.2.0` → `11.3.0`) — strzałka na ikonie aplikacji albo automatyczna aktualizacja, do wyboru w ustawieniach i per aplikacja |
| **Ruch i bezpieczeństwo** | topka adresów IP z krajem i ISP (DB-IP Lite), podejrzane adresy (zalew zapytań, skanery, szukanie dziur), bany w nginx i firewallu (ipset), opcjonalny auto-ban z białą listą · **przegląd zabezpieczeń**: bazy otwarte na świat, konta bez 2FA, brak kopii, strony bez HTTPS |
| **Uptime** (à la Uptime Kuma) | monitory aplikacji, kontenerów, węzłów i URL, uptime 24 h / 7 dni / 30 dni, powiadomienia (panel, Discord, ntfy, Slack) · **publiczna strona statusu** wybranych usług pod własnym linkiem, bez logowania |
| **Panel** | FastAPI + Jinja2 + htmx + Alpine (bez NiceGUI, bez kroku build), **siedem motywów** (jasny, ciemne i „jak w systemie”), osobno dla każdego konta, użytkownicy i uprawnienia, SQLite albo MySQL/MariaDB z **przeniesieniem działającego panelu na własny MySQL** · **szybkie szukanie** (Ctrl+K) · na telefonie dolny pasek i ikona na ekranie głównym |
| **Logowanie** | hasło, **klucze dostępu (passkey)**: odcisk palca, twarz, telefon albo klucz USB, **konto Google, GitHub, Discord albo własny serwer OpenID Connect** (podajesz własne klucze aplikacji) · 2FA z aplikacji albo e-mailem · tymi samymi kontami można wejść na strony za logowaniem Deployra |
| **Poczta** | podłączasz skrzynkę, którą już masz (SMTP, opcjonalnie IMAP): aktywacja nowych kont linkiem, reset hasła, kody 2FA i ostrzeżenia o koncie, a przez IMAP panel widzi, że wiadomość nie dotarła |
| **Asystent AI** | czat w rogu panelu, który sprawdza i działa tymi samymi narzędziami co serwer MCP (nigdy nie usuwa) — Claude, ChatGPT, Gemini, OpenRouter, Mistral, Groq, DeepSeek, Grok, lokalna Ollama albo dowolne API zgodne z OpenAI; ukryty, dopóki nie dodasz klucza (Ustawienia → Asystent AI) |
| **Języki** | polski i angielski — każdy użytkownik wybiera swój przyciskiem na górnym pasku, zapisuje się przy koncie; nowy język to jeden plik JSON |
| **Aplikacje z plików** | wrzucasz ZIP (albo SFTP), a Deployra to uruchamia: PHP + Apache, Python (skrypt, Flask, FastAPI, Django), Node.js (skrypt, Express, Next/Nuxt/Astro), Bun, Deno, Go, Rust, Ruby, Java (.jar), .NET, shell — zależności instalują się same |
| **Zasoby i alerty** | podzespoły każdego węzła (maszyna, procesor, RAM, dyski, karta graficzna) · historia CPU / RAM / dysku węzłów i aplikacji, progi z czasem trwania, wykrywanie OOM i pętli restartów · działa też tam, gdzie dostawca nie daje limitów RAM/CPU (mikr.us i inne LXC, OpenVZ, Docker bez roota): węzeł sam to wykrywa i pomija tylko te limity · powiadomienia do panelu, webhooka, Discorda, Slacka, Telegrama, ntfy, Gotify, Pushovera albo e-mailem — kanały wybierasz osobno dla każdej reguły · **gdy padnie sam panel**, powiadomi o tym bramka |
| **Koszty i transfer** | transfer każdego węzła w okresie rozliczeniowym z prognozą i alertem przed limitem, terminy opłat z przypomnieniem i miesięczny koszt wszystkich serwerów |
| **Godziny pracy** | aplikacja włącza się i wyłącza sama o wybranych porach, osobno dla dni tygodnia, np. serwer gry tylko po południu |
| **Budowanie na innym węźle** | mocniejszy serwer buduje obraz z Dockerfile, a mały dostaje gotowy i tylko go uruchamia |
| **Podział RAM-u** | opcjonalnie na węźle: Deployra obserwuje zużycie i bez restartów zabiera nadmiar limitu aplikacjom, które go nie używają, a dokłada tym, którym brakuje |
| **Konta dla znajomych** | konto tylko z przypisanymi serwerami albo **konto na węzeł**: kolega ma ten sam kreator co Ty (obraz Dockera, compose, strona, Git, PHP/Python/Node i inny kod z plików, szablony, `docker run`) na wybranych węzłach; liczba aplikacji, RAM, CPU i dysk osobno: limit albo bez limitu. Strona dostaje subdomenę z domen, na które pozwolisz, albo własną domenę kolegi: Deployra pokazuje, jaki rekord DNS dodać, pilnuje go i sama włącza HTTPS. Strony idą przez reverse proxy, a bazy są tylko wewnętrzne, więc otwarte porty węzła zostają dla gier. Jego aplikacje widzą tylko siebie nawzajem, a administrator widzi wszystkie razem z właścicielem |
| **Przenoszenie aplikacji** | jednym kliknięciem aplikacja z plikami, wolumenami i kontami SFTP jedzie na inny węzeł, domena przełącza się sama, nieudane przenosiny się wycofują; opcjonalnie automatycznie z węzła, któremu kończy się RAM |
| **Klonowanie aplikacji** | druga, niezależna kopia aplikacji na tym samym albo innym węźle, z danymi lub bez: własna nazwa, porty i wolumeny, oryginał bez zmian |
| **Zapasowy węzeł** | zatrzymana kopia aplikacji czeka na drugim serwerze; gdy główny przestaje odpowiadać, domena sama przełącza się na nią, a potem wraca. Dla aplikacji bez wolumenów i bez compose |
| **Bank danych** | bazy MySQL/MariaDB, PostgreSQL i MongoDB w jednym miejscu: z pakietu hostingu, z aplikacji i zakładane jednym kliknięciem z losowym loginem. Podgląd tabel, edycja wierszy, jedna baza dla kilku aplikacji. Każde konto widzi tylko swoje, administrator wszystkie |
| **Powiadomienia na telefon** | alerty jako zwykłe powiadomienia przeglądarki, także gdy panel jest zamknięty, bez dodatkowej aplikacji i konta |
| **Udostępnianie plików** | wrzucasz plik i dostajesz link do pobrania na wybranej domenie: z hasłem, limitem pobrań i datą końca. Plik leży na wybranym węźle i sam znika |
| **Projekty** | aplikacje, stacki i bazy jednej rzeczy w jednym miejscu, także z różnych węzłów: wspólne włączanie i zatrzymywanie, dostęp dla osoby do całego projektu i token API tylko do niego |
| **API** | `/api/v1`: aplikacje, zmienne, wersje, godziny pracy, kopie, projekty, stacki i hosty proxy. Token robi tylko to, co zaznaczysz, i tylko na wybranych aplikacjach albo w jednym projekcie · [dokumentacja](docs/api.pl.md) także w panelu, z przykładami, i plik OpenAPI · gotowy przykład dla GitHub Actions · **metryki dla Prometheusa** i gotowy pulpit Grafany |
| **Kopie zapasowe** | **cały panel w jednym zaszyfrowanym pliku**, z którego postawisz go od nowa na innym serwerze, dane aplikacji i stacków oraz **bazy danych aplikacji** (PostgreSQL, MySQL/MariaDB, MongoDB) według harmonogramu na S3/R2/MinIO, SFTP, FTP albo dysk — z retencją, pobieraniem, przywracaniem i **testem kopii**, który sprawdza, czy da się je odtworzyć |
| **Porządek na dysku** | węzeł sam usuwa stary cache budowania i nieużywane obrazy, które da się pobrać ponownie; wolumeny, kontenery i poprzednia wersja aplikacji zostają. Konta znajomych mogą mieć limit dysku |
| **Mapa** | graf całej infrastruktury: panel → bramki → węzły → kontenery LXC → aplikacje → domeny, ze stanem każdego elementu |
| **Pluginy** | szablony aplikacji do kreatora (wbudowane: PostgreSQL, MariaDB, MySQL, Redis, MongoDB), paczki językowe, kod Pythona z własnymi stronami, kartami, zadaniami cyklicznymi, webhookami i narzędziami dla AI |
| **Aktualizacje** | panel sprawdza wydania, pokazuje baner „Dostępna aktualizacja” i na „Aktualizuj” podmienia w tle węzły, każdą bramkę i siebie (albo robi to sam, jeśli włączysz automat) · usługi węzłów (wejście, strony statyczne) odświeżają obrazy z tej samej tabeli |

## Szybki start

Samouczek krok po kroku (DNS, firewall, pierwsza aplikacja, alerty): [docs/tutorial.pl.md](docs/tutorial.pl.md). Co jest czym i jak robić
codzienne rzeczy: [docs/guide.pl.md](docs/guide.pl.md). Cała dokumentacja: [docs/](docs/README.pl.md).

Wymagania: Linux z Dockerem i pluginem compose. Gotowe obrazy (amd64 + arm64) są w GHCR — nic nie budujesz.
Który plik z `deploy/` do czego służy, opisuje [deploy/README.md](deploy/README.md).

### 1. VPS — bramka i panel

```bash
git clone https://github.com/PanS4ge/deployra.git && cd deployra
DEPLOYRA_PUBLIC_HOST=vps.example.com docker compose -f deploy/vps.compose.yml up -d
docker logs deployra-wg | grep "Kod synchronizacji"   # z DEPLOYRA_LANG=en: "Sync code"
docker logs deployra-panel 2>&1 | grep "Kod konfiguracji"   # kod do pierwszej konfiguracji panelu (/setup)
```

Otwórz panel (np. przez `ssh -L 8080:127.0.0.1:8080 vps`), przejdź konfigurację, a potem w **Tunel** wpisz adres `127.0.0.1:51821`, kod
i zaznacz „Panel działa na tym samym serwerze co bramka”. Panel wystawisz publicznie, dodając host proxy `deploy.example.com → 127.0.0.1:8080`.

Porty na firewallu VPS: `80/tcp`, `443/tcp`, `443/udp` (HTTP/3), `51820/udp`, `51821/tcp` (bootstrap — wystarczy na czas dołączania węzłów).

Panel może też stać gdzie indziej (`deploy/panel.compose.yml`): wtedy sam zestawi tunel do bramki. Panel razem z aplikacjami na jednej
maszynie (np. w domu), a na VPS-ie sama bramka: `deploy/panel-node.compose.yml` — panel sparuje węzeł obok siebie automatycznie.

### 2. Węzeł (np. domowy serwer)

W panelu: **Węzły → Dodaj węzeł**. Wybierasz, jak panel ma się z nim łączyć, i dostajesz jedno polecenie do wklejenia na serwerze:

- **serwer z publicznym adresem**: panel łączy się wprost. Gdy dostawca otwiera tylko niektóre porty, wypisz je: pierwszy dostanie
  węzeł, drugi wszystkie strony naraz (ingress). Przy jednym porcie albo żadnym wybierz jeden z dwóch sposobów niżej;
- **serwer bez publicznego IP**: przez tunel WireGuard bramki, np. domowy serwer za NAT-em;
- **serwer w Twoim VPN**: klient WireGuard powstaje razem z węzłem, polecenie zapisuje jego konfigurację i włącza tunel. Domena trafia
  wtedy do bramki Deployry, a stamtąd tunelem do serwera. Gdy serwer nie ma internetu, potrzebuje jeszcze tego samego tunelu jako wyjścia.

Z repozytorium, bez klikania (token daje panel):

```bash
DEPLOYRA_GATEWAY=vps.example.com:51821 DEPLOYRA_JOIN=dplr1.… docker compose -f deploy/node.compose.yml up -d
```

Węzeł generuje własny klucz WireGuard (prywatny nie opuszcza maszyny), dołącza do bramki, a panel sam dokończy parowanie.

### 3. Proxmox VE

- z Dockerem na hoście: `docker compose -f deploy/proxmox.compose.yml up -d`
- bez Dockera na hoście: `sudo bash deploy/install-native.sh` (usługa systemd, sam klient Dockera do stacków)

Backend znajdzie działające CT (`/proc/*/cgroup`), ich gniazda Dockera (`/proc/<pid>/root/run/docker.sock`) i nazwy (`/etc/pve/lxc/*.conf`).
W panelu na stronie węzła pojawi się przełącznik **Host / CT 101 · nextcloud / …**. Aplikacje wdrożone do CT są osiągalne pod IP kontenera —
dodaj jego podsieć w „Podsieciach LAN” węzła, żeby bramka do niego trafiła.

**Bez instalowania czegokolwiek na Proxmoxie:** może nim zarządzać inny węzeł po SSH. Ustawienia węzła → **Proxmox po SSH**: wklejasz jedno
polecenie w powłoce Proxmoxa (dodaje klucz węzła), wpisujesz adres i porównujesz odcisk klucza hosta. Panel pokazuje potem kontenery LXC
i maszyny, włącza je i wyłącza, otwiera terminal i stawia aplikacje w CT z Dockerem. Klucz prywatny nie opuszcza węzła. Przez SSH idzie tylko
zarządzanie: do stron węzeł musi sam sięgać adresu IP kontenera, więc pasuje to do węzła w tej samej sieci co Proxmox, podłączonego tunelem
i z podsiecią CT w „Podsieciach LAN”.

### 4. Węzeł za zewnętrznym WireGuardem (wg-easy)

Gdy serwer ma już własny WireGuard, **Węzły → Dodaj węzeł → Zewnętrzny WireGuard**: wpisz adres węzła w tej sieci (np. `10.8.0.1`),
podsieć i — jeśli węzeł ma dzielić sieć z kontenerem WireGuarda — jego nazwę (`wg-easy`). Panel otworzy stronę z gotowym compose
(`network_mode: "container:wg-easy"` albo sieć hosta), sprawdzi, czy widzi API węzła i czy bramka ma tunel z trasą do tej sieci
(**Tunel → Zewnętrzny WireGuard**: klient z wg-easy dla bramki), a na końcu sparuje węzeł kodem z `docker logs deployra-backend`.
Klientów w wg-easy dodajesz sam.

## Aktualizacje

Panel co 6 godzin sprawdza wydania w `PanS4ge/deployra` (Ustawienia → Aktualizacje, tam też zmienisz źródło). Gdy jest nowa wersja,
pokazuje baner z wyborem **Aktualizuj / Później / Pomiń tę wersję**. „Aktualizuj” uruchamia zadanie w tle: najpierw węzły (równolegle),
potem bramka, na końcu panel, a każdy krok czeka, aż komponent wstanie w nowej wersji. Jeśli coś się nie uda, panel zostaje w starej wersji.

Węzeł podmienia się sam: backend uruchamia na chwilę swoją kopię, która pobiera nowy obraz, podmienia kontener, a gdy nowa wersja
nie wstanie — przywraca starą, po czym znika. Węzeł, który sam tego nie potrafi (nie widzi swojego kontenera, stary obraz),
ma w tabeli komponentów tryb **aktualizator z panelu**: panel stawia na nim przez API kontenerów taki sam kontener aktualizatora
z nowym obrazem (z `docker.sock` i wolumenem danych węzła) — działa też na bardzo starych węzłach. Panel i bramka nie mają `docker.sock`, więc od 1.3.0 ich kontener podmienia **węzeł
Deployry z tej samej maszyny** (panel wysyła żądanie, węzeł stawia kontener na nowej wersji, sprawdza healthcheck i w razie problemu
wraca do poprzedniej). Węzeł starszy niż 1.3.0 jest najpierw aktualizowany sam. Bramka na maszynie bez węzła i starsze instalacje
korzystają jeszcze z kontenera `*-updater`; bez żadnego z nich zostaje „Pull and redeploy”. W tabeli komponentów widać, czym
zaktualizuje się dany komponent, a przy „brak” — dlaczego. Tryby:

- **obrazy z GHCR** (domyślnie): `docker compose pull` + `up -d`;
- **ze źródeł** (`DEPLOYRA_IMAGES=deployra` w `deploy/.env`): `git` przewija repozytorium do taga `vX.Y.Z`, potem `build` + `up -d`;
- **Proxmox bez Dockera**: `install-native.sh --update` przez `systemd-run`.

### Wydawanie nowej wersji

1. Podbij `__version__` w `shared/`, `backend/`, `gateway/` i `frontend/` (`*/__init__.py`) oraz `version` w `shared/pyproject.toml`.
2. `git tag v1.1.0 && git push origin main v1.1.0`.

GitHub Actions ([.github/workflows/build.yml](.github/workflows/build.yml)) puszcza testy, buduje cztery obrazy dla `amd64` i `arm64`,
wypycha je do `ghcr.io/pans4ge/deployra-*` (`1.1.0`, `1.1`, `latest`) i tworzy wydanie z notatkami. Zwykły push uruchamia tylko testy;
obrazy `:edge` z `main` zbudujesz ręcznie (Actions → Build → Run workflow).

Gdy repozytorium jest prywatne, panel nie zobaczy wydań przez API GitHuba — wtedy sprawdza tagi publicznego obrazu
`ghcr.io/pans4ge/deployra-panel`. Paczki w GHCR muszą być publiczne, żeby działał zwykły `docker pull` bez logowania.

## Języki

Panel mówi po polsku i angielsku. Każdy użytkownik wybiera język w menu konta (zapisuje się przy koncie), domyślny ustawisz
w Ustawieniach → Ogólne albo zmienną `DEPLOYRA_LANG`; bez tego panel bierze język z przeglądarki. Bramka i węzły dostają język
użytkownika z każdym żądaniem, więc błędy i logi wdrożeń też przychodzą po angielsku. `DEPLOYRA_LANG` (pl / en) ustawia też
język logów kontenerów i stron dla odwiedzających („nieznany host”, zaślepka nowej strony).

W kodzie i szablonach są tylko klucze (`t("nodes.add")`), teksty leżą w paczkach:

- `frontend/deployra_panel/locales/<język>.json` — panel,
- `shared/deployra_common/locales/<język>.json` — bramka, węzeł i wspólny kod (walidacja, parowanie).

Nowy język: skopiuj oba `en.json` jako np. `de.json` i przetłumacz wartości — panel sam doda go do przełącznika. Język może też
przyjść jako [plugin](docs/plugins.pl.md#języki). Brakujące klucze spadają na angielski, a potem na polski. Test `frontend/tests/test_i18n.py` pilnuje, żeby paczki miały te same klucze i parametry, a każda strona
wyrenderowana po angielsku nie zawierała polskich liter.

## Ruch i bezpieczeństwo

Bramka liczy zapytania per adres IP z tych samych logów nginx co statystyki odwiedzin. Strona **Ruch i bezpieczeństwo** pokazuje:

- **topkę adresów IP** (24 h / 7 dni, per domena) z krajem i operatorem — z darmowych baz DB-IP Lite, które bramka pobiera co miesiąc
  (`DEPLOYRA_GEOIP=off` wyłącza);
- **podejrzane adresy** z ostatnich 5 minut: zalew zapytań (ponad próg na minutę), skanery (≥ 80% błędów 4xx) i szukanie dziur
  (`/.env`, `/wp-login.php`, `/.git/` …);
- **bany** na adres albo podsieć — na 1 h, dzień, 7 dni albo na stałe. nginx pokazuje stronę „Dostęp zablokowany” (403), co działa też dla ruchu przez
  Cloudflare; gdy jest `ipset`, bramka dodatkowo odrzuca pakiety w firewallu (`DEPLOYRA_BAN_FIREWALL=off` wyłącza);
- **auto-ban** (domyślnie wyłączony) dla adresów ponad progiem, z białą listą adresów, których nigdy nie banujemy.

Surowe adresy IP trzymamy 7 dni (`DEPLOYRA_IP_RETENTION_DAYS`) — adres IP to dana osobowa.

## Aktualizacje aplikacji

**Ustawienia → Aktualizacje aplikacji** decyduje, co Deployra robi z nowszymi obrazami (co 3–24 h albo **Sprawdź teraz**):

- **Wyłączone** — nic nie sprawdza;
- **Pokaż strzałkę** (domyślnie) — zielona strzałka w rogu ikony aplikacji, ostrzeżenie na jej stronie, przycisk **Aktualizuj** i powiadomienie
  z reguły alertu **Aktualizacje aplikacji**;
- **Aktualizuj sam** — nowe buildy tego samego tagu są wdrażane automatycznie, po kolei, w jednym zadaniu; z opcją „także wersje
  poprawkowe” również przypięte tagi w obrębie X.Y (`11.2.0` → `11.2.3`). Większych skoków wersji Deployra sama nie robi.

Każda aplikacja może mieć własny tryb (edycja aplikacji albo tabela w ustawieniach) — np. automatycznie dla stron, a bazy danych tylko
ze strzałką. W tabeli zaznaczone aplikacje aktualizujesz po kolei (**Aktualizuj zaznaczone**) albo ignorujesz — zignorowana aktualizacja
wraca, gdy pojawi się nowszy build albo wersja.

Jak to działa: węzeł podaje digesty obrazów kontenerów (aplikacje „z plików” — obraz języka, z którego zbudowano obraz bazowy), a panel
pyta rejestr zapytaniem HEAD o manifest tagu — tak jak Watchtower, więc Docker Hub nie liczy tego do limitu pobrań. Dla tagu z dokładną
wersją czyta też listę tagów i szuka nowszych wersji o tym samym kształcie (`29.0.7-apache` → `29.0.9-apache`, bez wersji testowych).
Prywatne rejestry działają z danymi z **Ustawienia → Rejestry**. Aktualizacja to ponowne wdrożenie ze świeżym obrazem (w compose podmieniamy
dokładny `image:`); aplikacje z Gita budują się z Dockerfile'a, więc ich nie sprawdzamy. `DEPLOYRA_IMAGE_CHECKS=off` wyłącza sprawdzanie.

Tak samo działają **stacki compose**: strzałka na liście, pasek **Aktualizuj** na stronie stacka i osobny tryb dla każdego. Gdy po aktualizacji
usługi nie wstaną, stack wraca do poprzednich obrazów.

## Podatności (CVE)

Strona **Podatności** pokazuje znane dziury w tym, co działa na węzłach — np. PHP2Shell (CVE-2026-109618, CVE-2026-109619) w PHP 5.4–8.5.
Co 6 godzin (albo po **Skanuj teraz**) panel:

1. pyta każdy węzeł o spis oprogramowania. Węzeł niczego nie uruchamia w kontenerach (działa też na zatrzymanych) — wersje bierze z metadanych
   obrazu: zmiennych oficjalnych obrazów (`PHP_VERSION`, `NODE_VERSION`, `PG_VERSION`, `MARIADB_VERSION`…, także odziedziczonych — WordPress
   i Nextcloud stoją na obrazie PHP), z etykiety `org.opencontainers.image.version` albo dokładnego tagu (`grafana/grafana:11.2.0`). Dla aplikacji
   „z plików” i z Gita czyta też pliki lock: `composer.lock`, `package-lock.json`, `yarn.lock`, `requirements.txt` (`==`), `poetry.lock`,
   `uv.lock`, `Pipfile.lock`, `go.mod`, `Cargo.lock`, `Gemfile.lock` oraz to, co instalacja naprawdę wgrała (`vendor/composer/installed.json`,
   `node_modules/.package-lock.json`, venv);
2. sprawdza wersje w [OSV.dev](https://osv.dev) (oprogramowanie z obrazów to ekosystem „Bitnami”, zależności — Packagist, npm, PyPI, Go,
   crates.io, RubyGems). Nie trzeba klucza API ani konta;
3. oznacza podatności z katalogu [CISA KEV](https://www.cisa.gov/known-exploited-vulnerabilities-catalog) (wykorzystywane w atakach),
   podaje wagę (z bazy źródłowej albo z wektora CVSS 3) i wersję, w której wszystko jest załatane.

Krytyczne i wykorzystywane w atakach podatności pokazują pasek u góry panelu, aplikacja ma ostrzeżenie na swojej stronie, a reguła alertu
**Znane podatności (CVE)** wysyła powiadomienie na wybrane kanały (próg wagi — w ustawieniach na stronie Podatności).

**Napraw** wdraża aplikację ponownie ze świeżo pobranym obrazem: aplikacje z obrazu i compose robią `pull`, aplikacje z Gita budują się
z `--pull`, a aplikacje „z plików” przebudowują obraz środowiska (np. `php:8.3-apache` z rozszerzeniami) — bez tego obraz bazowy zostaje
w wersji z pierwszego wdrożenia. Potem panel skanuje jeszcze raz. Gdy poprawka jest dopiero w nowszej gałęzi (np. PHP 8.0 → 8.2), skan
szuka w rejestrze tagu z poprawką w tym samym wariancie (`php:8.0-apache` → `php:8.2-apache`, `8.0.30-apache` → `8.2.35-apache`) i pokazuje
go przy pozycji — **Napraw** zmienia wtedy obraz aplikacji, po starcie sprawdza HTTP (aplikacje z domeną: kod < 500), a przy błędzie wraca
do starego obrazu. Po udanej zmianie stary obraz jest usuwany (o ile nikt go nie używa), a przejęty kontener spoza Deployry — też (po teście).
Kontenery spoza aplikacji Deployry aktualizujesz sam (strona kontenera albo stack). Kontenery samej Deployry (panel, węzeł, bramka) mają
zamiast **Napraw** przycisk **Aktualizuj Deployrę** — łata je nowe wydanie. Gdy część dziur łata dopiero nowsza gałąź, kolumna
„Poprawione w” pokazuje najpierw poprawkę z obecnej gałęzi (np. Python 3.13.17 → 3.13.18, reszta w 3.15.0).

**Ignoruj** chowa paczkę, dopóki nie pojawi się dla niej nowa podatność. Kilka aplikacji naraz: zaznacz je i wybierz **Napraw zaznaczone**
(po kolei w jednym zadaniu — nieudana nie zatrzymuje reszty, na końcu jeden ponowny skan) albo **Ignoruj zaznaczone**. Węzeł, który nie odpowiada, zostawia swoje wyniki bez zmian
(brak spisu to nie naprawa). `DEPLOYRA_VULN_CHECKS=off` wyłącza automatyczne skanowanie (np. panel bez internetu).

Ograniczenia: pakiety systemowe obrazu (apt/apk, np. OpenSSL) nie są skanowane, a oprogramowanie bez zmiennej z wersją i bez znanego
tagu nie zostanie rozpoznane.

## Listy dostępu i logowanie przed aplikacją

Lista dostępu ma trzy tryby logowania (do tego reguły IP allow/deny i „wystarczy jeden warunek”):

| Tryb | Jak wygląda | Zabezpieczenia |
|---|---|---|
| **Bez logowania** | tylko reguły IP | — |
| **Logowanie Deployra** | własna strona logowania na hoście aplikacji (`/__deployra_auth/login`) | konta listy i/lub konta panelu, opcjonalne 2FA (TOTP), limity prób, blokada konta, ban IP na bramce, sesje do odwołania |
| **Okienko przeglądarki** | klasyczne okno Basic Auth z nginx | tylko hasło (bez 2FA i limitów) |

**Konta listy** zakłada się w edycji listy: login + hasło (przycisk generuje mocne), opcjonalnie 2FA — panel pokazuje sekret
i adres `otpauth://` raz, do przekazania osobie. Te same konta działają w obu trybach (hasło trzymane jako scrypt i apr1).

Logowanie Deployra działa w całości na hoście aplikacji, więc nie wymaga publicznej domeny panelu i przechodzi przez dowolny
łańcuch (internet → bramka brzegowa → hub → węzeł → serwer WireGuard). Bramka przekazuje `/__deployra_auth/…` do panelu przez
tunel z tokenem bramki — bez niego panel odrzuca żądania, więc hasła da się zgadywać tylko przez bramkę, z jej limitami:
- rosnące opóźnienie po 5 błędach na konto, blokada konta na 15 min po 10 (alert „Konto listy dostępu zablokowane”),
- 20 błędów na godzinę z jednego adresu = ban na bramce na godzinę,
- ciasteczko `__Host-dpl_fs` (HttpOnly, Secure, tylko ten host), w bazie tylko skrót tokenu sesji; wyłączenie konta, zmiana
  hasła albo trybu kończy sesje od razu; „Wyloguj wszystkich” w edycji listy,
- strona logowania bez JavaScriptu, ze ścisłym CSP, tokenem CSRF i sprawdzaniem `Origin`.

Aplikacja dostaje nagłówek `X-Deployra-User` (login konta albo e-mail konta panelu); od klienta ten nagłówek jest zawsze czyszczony.
Ciasteczka logowania aplikacja nie widzi. Stron za logowaniem nie zapamiętuje Cloudflare, a cache bramki jest osobny dla każdej osoby.

**Adresy bez zabezpieczeń** wpisuje się na liście, po jednym w linii. Bramka przepuszcza je od razu do aplikacji, bez pytania
o logowanie i bez reguł IP, więc strona może być zamknięta, a link do filmu publiczny:

| Wpis | Co otwiera |
|---|---|
| `/public/link` | dokładnie ten adres |
| `/film/*` | wszystko pod `/film/` |
| `/api/*/podglad` | `*` w środku zastępuje jeden człon adresu |
| `/**/*.css` | `**` przechodzi też przez ukośniki |

Adresy, które aplikacja mogłaby odczytać inaczej niż bramka (`..`, `//`, `;`, zakodowane kropki i ukośniki), zawsze wymagają logowania.

**Stałe klucze** są dla programów i skryptów na stronach z logowaniem Deployra. Klucz tworzy się na liście, działa do usunięcia
i może obejmować całą stronę albo tylko wybrane adresy:

```bash
curl -H 'X-Deployra-Key: dpl_key_…' https://app.example.com/api/lista
```

Można go też dopisać do linku: `https://app.example.com/film.mp4?dpl_key=dpl_key_…`. Bramka wycina klucz, zanim żądanie trafi do
aplikacji. Klucz w linku albo kodzie strony widzi każdy odwiedzający, więc tam ogranicz go do wybranych adresów.

Adresy bez zabezpieczeń i klucze wymagają bramki w wersji 5.3.2.
**Wspólne hasło** listy wpuszcza bez konta (nagłówek ma wtedy wartość `(passphrase)`); nie łączy się z wymaganym 2FA.
Opcja **Konta panelu też mogą wchodzić** (z zawężeniem do wybranych) zostawia logowanie kontem panelu — wtedy potrzebna jest domena
panelu. Starsze listy z hasłami Basic przechodzą na konta same przy starcie panelu.

## Proxy przez węzeł (łańcuch)

Host proxy może celować w **adres za węzłem** (np. usługę `10.8.0.2:3923` w sieci serwera WireGuard działającego na węźle):
internet → bramka brzegowa → hub → węzeł → serwer WG. Przy zapisie hosta z opcją **Przez węzeł** panel sam dopisuje podsieć adresu
(domyślnie /24) w trzech miejscach: hub (AllowedIPs peera), węzeł (NAT na żywo, bez restartu tunelu) i bramka brzegowa (trasy).
NAT na węźle nie zakłada interfejsu wyjściowego, więc działa też dla sieci za `wg0` serwera WG albo mostem Dockera.

Cel **Sieć lokalna węzła** (np. `192.168.0.29:80`) działa też na węźle bez tunelu: bramka wysyła ruch do węzła, a mały nginx na nim
podaje go dalej w swojej sieci. Bez tras i podsieci; na razie tylko po http.

**Test trasy** w formularzu hosta sprawdza każdy odcinek osobno: panel → węzeł (API), węzeł → cel (TCP, z interfejsem, którym idzie
ruch), bramka → cel (HTTP jak nginx) — i podpowiada, co poprawić. **Konfiguracja na bramkach** pokazuje, co nginx każdej bramki ma
na dysku dla tego hosta, a zapis hosta mówi, która bramka nie przyjęła konfiguracji.

## WebSSH i terminal

**Terminal kontenera** jest w nagłówku aplikacji (bez chodzenia przez Pliki). Działa przez Cloudflare i nginx bez zrywania (ping co
25 s), łączy się sam po przerwie, ma kopiuj/wklej (Ctrl+Shift+C/V, prawy przycisk), rozmiar czcionki, wybór użytkownika i katalogu.
Na węźle terminal nie zajmuje wątku z puli, więc kilka terminali naraz nie przytyka węzła.

**WebSSH** (przycisk w nagłówku węzła; wyszarzony bez danych SSH) — powłoka na samym serwerze węzła. W Ustawieniach węzła → SSH:
adres (domyślnie adres w tunelu), login i hasło albo klucz prywatny (zaszyfrowane, nigdy nie wracają do przeglądarki). Panel łączy się
po SSH bezpośrednio, więc szyfrowanie jest od końca do końca także dla węzłów bez tunelu. Klucz hosta: najpierw **Sprawdź klucz
hosta** i akceptacja odcisku (porównaj z `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`); klucz jest sprawdzany przed wysłaniem
hasła, a jego zmiana przerywa połączenie. Otwarcie powłoki wymaga uprawnienia **WebSSH** i ponownego potwierdzenia hasłem (i 2FA)
co 15 min; sesja zamyka się po 30 min bezczynności; start i koniec trafiają do dziennika.

## Kopie wolumenów

W aplikacji karta **Kopie wolumenów**: harmonogram (cron), ile kopii trzymać, opcjonalne zatrzymanie aplikacji na czas kopii.
Węzeł pakuje wolumeny, pliki strony i stack (jak przy przenoszeniu), panel szyfruje paczkę (AES-256-GCM w kawałkach, klucz z
`secret.key` panelu — obcięcie albo zmiana pliku wychodzą przy odczycie) i wysyła do magazynu kopii (Ustawienia → Kopia: S3/R2,
SFTP, FTP, dysk). **Przywróć** zatrzymuje aplikację, wgrywa dane i ją uruchamia. Bez `secret.key` kopii nie da się odczytać —
jest w pełnej kopii panelu (niżej). Nieudane kopie, zadania cykliczne, wygasające certyfikaty i niedostępne bramki mają własne alerty.

Tę samą kartę ma każdy **stack compose** (zakładka **Kopie**).

**Sprawdź kopię** wysyła ją na węzeł, rozpakowuje obok i sprawdza wszystkie pliki, a potem usuwa. Prawdziwych danych nie rusza. Można to
włączyć raz w tygodniu; nieudana próba wysyła alert.

Kopie nie zatkają małego serwera: pracują z niskim priorytetem procesora, po jednej naraz na węźle, a przed startem sprawdzają wolne miejsce
i przerywają, gdy zaczyna go brakować. Aplikacja zatrzymana na czas kopii rusza zaraz po spakowaniu danych.

## Pełna kopia panelu

**Ustawienia → Kopia zapasowa → Pełna kopia panelu** robi jeden plik `.dpb` zaszyfrowany Twoim hasłem: konta, aplikacje, stacki, domeny,
ustawienia, pluginy i `secret.key`. Nie ma w nim historii wykresów i dziennika.

- Na nowym serwerze: na pierwszym ekranie wybierz **Mam pełną kopię panelu** i podaj kod z logów, plik i hasło.
- Na działającym panelu: ta sama strona, **Przywracanie**. Obecny stan zapisuje się obok, w `before-restore-*.dpb`.
- **Hasło automatycznych kopii** sprawia, że kopie wysyłane co 6/12/24 h na magazyn też są pełne i zaszyfrowane.

Bez hasła pliku nie otworzy nikt, więc trzymaj je poza serwerem. Magazyn „dysk lokalny” ze ścieżką `./backups` leży w danych panelu; inną
ścieżkę trzeba podłączyć do kontenera panelu jako wolumen.

## HTTP/3

Host proxy z certyfikatem może mieć włączone **HTTP/3** (QUIC): bramka dodaje `listen 443 quic` i nagłówek `Alt-Svc`, o ile jej
nginx ma moduł `http_v3` (oficjalne obrazy 1.25+). Na firewallu trzeba otworzyć `443/udp`; gdy UDP nie przechodzi, przeglądarka
zostaje przy HTTP/2.

## Logi

**Logi** przeszukują logi kontenerów na wszystkich węzłach naraz — bez Elasticsearcha i bez dodatkowego RAM-u (czytane z Dockera
na żądanie). Składnia: `błąd timeout` (wszystkie słowa), `"fraza"`, `/regex/`, `-słowo`, `app:`, `container:`, `node:`, `level:error|warn`;
zakres 15 min – 7 dni, wykres trafień w czasie, kliknięcie kontenera zawęża wyniki.

## Miejsce na dysku

**Węzeł → Obrazy → Automatyczne sprzątanie dysku** (domyślnie włączone): raz na dobę znikają obrazy bez nazwy i stary cache budowania,
a gdy dysk przekroczy ustawiony próg (80%), także nieużywane obrazy, które można pobrać ponownie. Wolumeny, kontenery, poprzednia
wersja aplikacji i obrazy zbudowane poza Deployrą zostają.

Kontom na węzeł można ustawić **limit dysku** razem na wszystkie aplikacje. Od 90% dostajesz alert, od 100% konto nie doda aplikacji
ani plików, a od 120% jego aplikacje mogą być zatrzymywane.

## Mapa

**Mapa** rysuje infrastrukturę jako graf (force-graph): panel, bramki, węzły, kontenery LXC, aplikacje i domeny, z kolorem stanu
na obwódce i przepływem ruchu na połączeniach. Kliknięcie otwiera dany element; układ swobodny, warstwowy albo promienisty,
typy elementów można ukrywać.

## Aplikacje z plików

**Aplikacje → Nowa → Z plików** pokazuje gotowe środowiska. Wybierasz jedno, wgrywasz ZIP (albo nie — dostaniesz pliki startowe),
wskazujesz węzeł i domenę. Pliki lądują na węźle w `/srv/deployra/sites/<slug>` (dostępne też przez SFTP), jednorazowy kontener
instaluje zależności (`pip`, `npm`, `bundle`, `go build`, `cargo`…), a aplikacja startuje z oficjalnego obrazu języka z podmontowanymi plikami.

| Środowisko | Start | Port |
|---|---|---|
| PHP + Apache | `index.php`, `.htaccess` (mod_rewrite, mysqli, pdo_mysql) | 80 |
| Python / Flask / FastAPI / Django | `python main.py` / `gunicorn app:app` / `uvicorn main:app` / `gunicorn project.wsgi` | — / 8000 |
| Node.js / Express / Next, Nuxt, Astro | `node index.js` / `npm start` / `npm run build` + `npm start` | — / 3000 |
| Bun · Deno · Go · Rust | `bun run index.ts` · `deno run main.ts` · `go build` · `cargo build` | 3000 · 8000 · 8080 · 8080 |
| Ruby · Java · .NET · shell | `rackup` · `java -jar *.jar` · `dotnet App.dll` · `sh run.sh` | 9292 · 8080 · 8080 · — |

Bez portu = proces w tle (bot, worker, skrypt), bez domeny. Polecenie startowe i instalacji można nadpisać, a dla Pythona, Flaska,
FastAPI, Node.js, Buna, Ruby i shella wystarczy wpisać **plik startowy** (np. `bot.py`).
`data/` (trwałe dane, np. SQLite) i `.deployra/` (pamięć podręczna) zostają przy wgraniu nowego ZIP-a; nowy ZIP wdraża aplikację
ponownie (PHP widzi zmiany od razu).

## Aplikacje z Gita

**Ustawienia → Git** podłącza konto GitHub, Gitea, Forgejo albo GitLab tokenem. W kreatorze wybierasz wtedy repozytorium i gałąź
z listy, a Deployra sama ustawia powiadomienia o zmianach: nowy commit w gałęzi od razu wdraża aplikację.

- **Bez Dockerfile**: węzeł rozpoznaje język po plikach (PHP, Python, Node.js, Bun, Deno, Go, Rust, Ruby…) i uruchamia kod w tym
  samym środowisku co „Aplikacje z plików”. Gdy w repozytorium jest `Dockerfile`, używa jego. Wdrożenie nadpisuje pliki wgrane ręcznie
  wersją z repozytorium, z wyjątkiem katalogu `data/`.
- **Podgląd pull requestów**: każdy pull request dostaje osobną kopię aplikacji pod własnym adresem, odświeża się po zmianach i znika
  po zamknięciu. Pull requesty z forków są pomijane, bo uruchamiałyby cudzy kod.
- **Budowanie na innym węźle**: budowanie z Dockerfile potrafi zająć cały mały serwer. W ustawieniach węzła (**Budowanie obrazów**)
  albo pojedynczej aplikacji wybierasz mocniejszy serwer. On buduje, a obraz trafia do węzła z aplikacją. Oba węzły muszą mieć
  wersję 6.0.0 i ten sam rodzaj procesora (amd64 albo arm64). Aplikacje znajomych z kontem na węzeł zawsze budują się u siebie.

## Usypianie aplikacji

Strona, której nikt nie odwiedza, zatrzymuje się i zwalnia pamięć. Pierwsze wejście ją budzi: odwiedzający widzi informację, że
aplikacja śpi, a gdy wstanie, strona sama się otwiera. W **Ustawieniach** wybierasz, czy śpią tylko wskazane aplikacje, wszystkie czy
żadna, i po jakim czasie, a na karcie aplikacji ustawiasz to dla niej osobno. Boty, bazy, gry i strony statyczne nigdy nie śpią.
Bramka musi mieć wersję 5.2.0 lub nowszą.

## Godziny pracy

Na stronie aplikacji, w karcie **Godziny pracy**, wybierasz dni i godziny, w których ma działać, np. serwer gry od 14:00 do 23:00.
Poza nimi jest zatrzymana i nie zużywa pamięci. Gdy włączysz ją albo wyłączysz ręcznie, zostanie tak do najbliższej zmiany z planu.
Godziny liczą się w Twojej strefie czasowej, a gdy aplikacja kilka razy nie da się przełączyć, przychodzi alert.

## Projekty

**Projekty** zbierają w jednym miejscu aplikacje, stacki compose i bazy, które należą do siebie, nawet z różnych węzłów. Jednym
przyciskiem uruchomisz, zrestartujesz albo zatrzymasz wszystko. Możesz dać komuś dostęp do projektu: widzi wtedy wszystkie jego
aplikacje, także dodane później. Stacki i bazy widzi tylko administracja. Usunięcie projektu nie usuwa tego, co w nim było.

## Wdrożenia bez przestojów

Opcja **Bez przestojów** przy aplikacji (obraz, Git, z plików — z opublikowanym portem): węzeł stawia nowy kontener obok starego
na wolnym porcie, czeka, aż wstanie i — jeśli podasz **ścieżkę sprawdzania zdrowia** (np. `/up`) — aż odpowie kodem poniżej 500.
Dopiero wtedy panel przełącza bramkę na nowy port, a stary kontener znika po 10 s (dokończenie trwających połączeń). Gdy nowa wersja
nie wstanie, stara działa dalej bez przerwy. Domyślnie wyłączone: przez chwilę oba kontenery montują te same wolumeny.

## Zmienne środowiskowe

Każda zmienna aplikacji ma zakres: **działanie** (domyślnie), **budowanie** (argumenty `docker build` — Dockerfile musi mieć `ARG`)
albo **oba**. Zmienne można edytować jak formularz albo jako tekst `.env` (cudzysłowy, wartości wieloliniowe, komentarze).
**Ustawienia → Zmienne współdzielone** to nazwane, zaszyfrowane zestawy zmiennych dołączane do wielu aplikacji; własne zmienne
aplikacji wygrywają z zestawem, a zmiana zestawu wchodzi przy następnym wdrożeniu.

## Zadania cykliczne

Karta **Zadania** na stronie aplikacji: polecenie wykonywane w działającym kontenerze (`sh -c`) według harmonogramu cron
(`*/15 * * * *`, `@daily`…), z limitem czasu, historią ostatnich 50 uruchomień (kod wyjścia, czas, wynik) i przyciskiem
„Uruchom teraz”. Tworzenie i uruchamianie zadań wymaga tego samego uprawnienia co terminal kontenera.

## Kopie baz danych

**Ustawienia → Kopia zapasowa → Kopie baz danych**: harmonogram zrzutów kontenera bazy (`pg_dump`, `mysqldump`, `mongodump`)
do tego samego magazynu co kopia panelu (S3/R2/MinIO, SFTP, FTP, dysk), z liczbą trzymanych kopii. Przy każdym harmonogramie widać
ostatni wynik i listę plików do pobrania albo **przywrócenia** do kontenera; nieudany zrzut wysyła alert.

**Test kopii** wczytuje ostatni zrzut do tymczasowego kontenera z tego samego obrazu (bez sieci i bez wolumenów) i liczy tabele.
Prawdziwa baza nie jest ruszana. Test można włączyć na stałe przy harmonogramie, a nieudany wysyła alert.

Zrzuty, przywracanie i pobieranie plików idą strumieniem, więc duża baza nie zajmuje pamięci węzła ani panelu.

## Bank danych i przeglądarka baz

**Narzędzia → Bank danych** zbiera bazy MySQL/MariaDB, PostgreSQL i MongoDB w jednym miejscu.

- **Nowa baza jednym kliknięciem**: wybierasz węzeł i rodzaj, a Deployra stawia kontener, losuje login, hasło i nazwę bazy, a dane
  logowania zapisuje w banku. MongoDB wymaga procesora z AVX (na ARM: 8.2 lub nowszy); panel uprzedzi, gdy węzeł go nie ma.
- **Jedna baza dla kilku aplikacji**: przy połączeniu zaznaczasz dowolną liczbę aplikacji, a na stronie aplikacji wybierasz bazę
  z banku. Usunięcie aplikacji tylko ją odpina.
- **Podgląd**: lista baz i tabel (w MongoDB kolekcji), dane z sortowaniem, wyszukiwaniem i stronicowaniem, struktura i konsola
  (kilka instrukcji naraz, Ctrl+Enter). Konsola MongoDB przyjmuje polecenia jak w `mongosh`, ale nie wykonuje JavaScriptu.
- **Edycja** (MySQL/MariaDB i PostgreSQL): klik w wartość ją zmienia, a wiersze można dodawać i usuwać. Zmiana i usuwanie wymagają
  klucza głównego w tabeli. Widoki, bazy systemowe i dane binarne są tylko do odczytu.

Skąd biorą się bazy:

- **Lokalne**: działające kontenery baz na węzłach pojawiają się same; usługa bazy w stacku aplikacji (np. `db` w compose)
  jest wykrywana na stronie aplikacji. Węzeł łączy się z kontenerem po adresie w sieci Dockera (albo przez opublikowany port),
  login bierze ze zmiennych kontenera (`MYSQL_ROOT_PASSWORD`, `POSTGRES_USER`, `MONGO_INITDB_ROOT_USERNAME`…, także `*_FILE`).
- **Zdalne**: zewnętrzny serwer (rodzaj bazy, host, port, użytkownik, hasło, opcjonalnie SSL). Łączy się wybrany węzeł, zwykle ten,
  na którym działa aplikacja, więc serwer bazy musi wpuszczać jego IP. Gdy w zmiennych aplikacji jest połączenie (`DB_HOST`,
  `WORDPRESS_DB_*`, `DATABASE_URL`, `MONGODB_URI`…), formularz jest wypełniony, a hasło panel czyta ze zmiennych. Adresy
  `mongodb+srv://` nie są obsługiwane.

Hasła połączeń są zaszyfrowane kluczem panelu. Uprawnienia: **Przeglądanie baz danych** (podgląd) i **Zapytania SQL i połączenia
z bazami** (konsola, edycja danych, dodawanie i edycja połączeń). PostgreSQL, MongoDB i edycja danych wymagają węzła 5.2.0 lub
nowszego.

## Udostępnianie plików

**Narzędzia → Udostępnianie**: wybierasz plik i dostajesz link. Kto na niego wejdzie, ten od razu pobiera plik, bez konta w panelu.

- **Domena**: adres panelu, domena, która już jest w proxy (link ma wtedy postać `domena/_dl/…`, a strona działa dalej jak działała),
  albo nowa domena tylko na pliki. Nową Deployra sama ustawia na bramce i wystawia jej certyfikat.
- **Węzeł**: plik leży na serwerze, który wskażesz, i idzie przez bramkę, więc nie zajmuje portu węzła.
- **Czas i limit**: od godziny do 90 dni albo do ręcznego usunięcia, z dowolnym limitem pobrań. Podgląd linku w komunikatorze nie liczy
  się jako pobranie, a przerwane pobieranie można wznowić. Po końcu plik sam znika z węzła.
- **Hasło**: własne albo wylosowane.
- **Terminal**: `curl -fLOJ LINK` od razu zapisuje plik pod jego nazwą. Gotowa komenda jest przy każdym linku, także z miejscem na hasło.

Domeny z listą dostępu nie da się wybrać. Węzeł musi mieć wersję 5.2.3 lub nowszą, a Twoje konto uprawnienie do proxy.

## Panel na własnym MySQL

**Ustawienia → Baza panelu**: podajesz pustą bazę MySQL albo MariaDB, panel sprawdza połączenie, kopiuje wszystkie dane i dopiero wtedy
się przełącza. Gdy coś się nie uda, zostaje na SQLite. Tą samą stroną można wrócić. Adres i hasło leżą zaszyfrowane w `database.json`
w wolumenie panelu. Jeśli ta baza przepadnie i panel przez to nie wstaje, usuń `database.json` i uruchom go ponownie: wróci do pliku
SQLite z dnia przeniesienia. Ustawiona zmienna `DEPLOYRA_DB` ma pierwszeństwo i wyłącza tę stronę.

## Zapasowy węzeł

Włącza się go na stronie aplikacji. Kopia odświeża się po każdym wdrożeniu i co wybrany czas (domyślnie raz na dobę). Panel przełącza
domenę, gdy główny węzeł nie odpowiada przez ustawioną liczbę minut **i** bramka też go nie widzi, więc sama awaria łącza z panelem nic
nie zmieni. Gdy stary węzeł wróci, jego wersja jest zatrzymywana i odświeżana, a jego dotychczasowe pliki zostają obok jako `.bak-…`.

- Pliki zmienione od ostatniego odświeżenia nie trafią na zapasowy serwer, jeśli główny padnie nagle.
- Panel i bramka muszą działać. Jeśli stoją na serwerze, który padł, domeny nie ma kto przełączyć.
- Oba węzły muszą mieć wersję 5.1.0 lub nowszą.

## Zasoby i alerty

Panel co minutę zbiera CPU, RAM i dysk każdego węzła oraz CPU/RAM każdego kontenera aplikacji: 48 godzin co minutę,
30 dni jako średnie i maksima godzinowe. Wykresy są na stronie węzła (24 h / 7 dni / 30 dni) i aplikacji.

**Ustawienia → Alerty**:

- **kanały**: panel, webhook (JSON, opcjonalny podpis HMAC w `X-Deployra-Signature`), Discord, Slack, Telegram, ntfy, Gotify,
  Pushover, e-mail (SMTP); każdy kanał ma przycisk **Test**;
- **reguły**: CPU / RAM / dysk węzła ponad progiem przez N minut, węzeł nie odpowiada, RAM aplikacji blisko limitu, aplikacja zabita
  za brak pamięci (OOM), restarty w kółko, Docker nie odpowiada, kontener odcięty od sieci, klient VPN offline (dzwonek przy kliencie), monitor uptime padł, nieudane wdrożenie, przeniesiona aplikacja, nowa wersja — każda reguła
  ma własny próg, czas i kanały.

**Gdy padnie sam panel**: alerty wysyła panel, więc o swojej awarii sam nie powie. W tych samych ustawieniach włączysz pilnowanie przez
bramkę: gdy panel zamilknie na wybrany czas, bramka wyśle powiadomienie, a drugie, gdy wróci. Bramka dostaje do tego adresy i tokeny
wybranych kanałów, dlatego opcja jest domyślnie wyłączona. E-maila bramka nie wyśle. Jeśli bramka stoi na tym samym serwerze co panel,
podaj też adres zewnętrznego strażnika (np. healthchecks.io), który panel otwiera co minutę.

**Węzły → Koszty i transfer**: ile każdy serwer przesłał w bieżącym okresie, prognoza do jego końca, limit z alertem, termin i kwota
opłaty z przypomnieniem oraz przycisk „Opłacone”, który przesuwa termin. Licznik działa od chwili aktualizacji węzła do 5.2.0.

Ochrona przed przepełnieniem: pierwsze wdrożenie sprawdza, czy węzeł ma dość wolnego RAM-u (limit aplikacji albo 64 MB) i dysku,
i podpowiada węzeł z większym zapasem. Kreator pokazuje wolny RAM przy każdym węźle, a środowiska mają domyślny limit pamięci.

Kontener, który korzysta z sieci innego kontenera (np. torrent za VPN-em), traci ją, gdy tamten powstanie od nowa. Deployra to wykrywa
i po minucie sama podpina go z powrotem (najwyżej trzy razy na dobę; przełącznik jest w **Ustawienia → Alerty**). To samo na żądanie
robi przycisk **Napraw** na stronie węzła.

**Proxy → Nie działają** to lista stron, których cel nie odpowiada, pogrupowana według przyczyny („nas jest offline w VPN”).
Kilka naraz wyłączysz, zarchiwizujesz albo usuniesz.

## Minecraft

Sekcja **Minecraft** zarządza serwerami z pluginem **DeployraBridge** (Paper/Spigot/Purpur 1.8.8–1.21): konsola z makrami, gracze
(tryb gry, leczenie, OP, whitelist, kick, ban), **pluginy** (wyłączanie do restartu albo na stałe i włączanie), `server.properties`,
pliki i PlaceholderAPI.

- **Serwer na węźle**: Aplikacje → Nowa → **Minecraft (Paper)** (`itzg/minecraft-server`, port gry 25565). Plugin pobiera się z panelu
  i paruje sam.
- **Hosting zewnętrzny** (Craftserve, Pterodactyl…): Minecraft → Dodaj serwer zewnętrzny, wgraj plugin, w konsoli
  `deployra pair <adres-panelu> <kod>`. Opcjonalne FTP hostingu służy do plików, gdy serwer jest wyłączony.

Serwer nie otwiera żadnego portu: plugin sam łączy się z panelem (długie zapytanie po HTTPS), a żądania i odpowiedzi są podpisane
HMAC z ochroną przed powtórzeniem. Szczegóły: `minecraft-plugin/README.md`.

Pliki bez FTP i bez dodatkowego portu: od DeployraBridge 1.2 pliki ponad 8 MB i całe foldery idą przez plugin kawałkami po 4 MB,
w tle (postęp w zadaniu, na końcu sprawdzenie SHA-256 i podmiana pliku); pobieranie dużych plików działa tak samo. Starszy plugin
zaktualizujesz z panelu (**Pliki** albo **Ustawienia → Zaktualizuj plugin**): nowy jar trafia do `plugins/update/` i wczytuje się
przy restarcie serwera. Zmiana nazwy plików wymaga DeployraBridge 1.3 (przez FTP działa zawsze).

Menedżery plików (kontenery i Minecraft): pliki i całe foldery można upuścić na listę (drag & drop), a ikona przy pliku zmienia nazwę.

## Przenoszenie aplikacji między węzłami

**Aplikacja → Przenieś na inny serwer**: stary węzeł zatrzymuje aplikację i pakuje pliki, wolumeny Dockera, stack compose i konta SFTP,
panel przenosi paczkę na nowy węzeł, który ją rozpakowuje, a potem idzie zwykłe wdrożenie — host proxy dostaje nowy adres; domena,
DNS i certyfikat zostają. Gdy coś się nie uda przed przełączeniem, aplikacja wraca do pracy na starym węźle. Stara kopia zostaje,
chyba że zaznaczysz „usuń dane”. Katalogi hosta montowane w aplikacji (np. `/mnt/media`) nie są przenoszone — log je wypisuje.

Automatyczne przenosiny: włączasz je przy aplikacji (tylko bez wolumenów i bez compose) i w regule **Węzeł: RAM**. Gdy węzeł trzyma się
ponad progiem, największa taka aplikacja jedzie na węzeł z największym zapasem pamięci (najwyżej jedna na godzinę z danego węzła).

## Klonowanie aplikacji

Przycisk **Klonuj** na stronie aplikacji tworzy drugą, niezależną kopię: z tymi samymi ustawieniami, zmiennymi i sekretami, ale
z własną nazwą, portami, wolumenami i folderem danych. Dane można skopiować albo pominąć. Na czas pakowania oryginał może się
zatrzymać, żeby kopia była spójna, i zaraz potem rusza dalej. Gdy coś się nie uda, po klonie nic nie zostaje.

Klon nie dostaje domeny oryginału, webhooka, automatycznego wdrażania z Gita, zadań cyklicznych, kopii zapasowych ani wpisów w banku
danych. Jeśli aplikacja używa zapisywalnego folderu serwera albo stack compose ruszyłby dane oryginału, panel odmówi i powie dlaczego.
Kopiowanie danych wymaga węzła 5.2.0 lub nowszego.

## Stacki compose

**Węzeł → Stacki** to zwykłe projekty docker-compose, bez domeny (tę daje **Zamień na aplikację Deployry**). Strona stacka ma:

- **Git**: stack może pochodzić z repozytorium. Deployra pokazuje wszystkie znalezione w nim pliki compose, a Ty wybierasz właściwy. Nowe commity
  wdrażają się same (webhook albo sprawdzanie co 5 minut), a `.env` i dane zostają na węźle.
- **Kopie**: plik, zmienne, katalog stacka i wolumeny, z harmonogramem, testem i przywracaniem.
- **Aktualizacje**: strzałka przy nowszym obrazie, aktualizacja jednym kliknięciem albo automatyczna.
- **Profile** (`profiles:` w pliku): przełącznik przy każdym. Usługa z wyłączonego profilu nie startuje, a jej kontener znika. Możesz ją też
  uruchomić raz, bez włączania profilu. Wybór zapisuje się w `.env` jako `COMPOSE_PROFILES`.
- **Usługi**: aktualizacja, restart, zatrzymanie, logi i terminal dla każdej osobno. **Aktualizuj** pobiera obrazy i od razu podmienia kontenery.
- **Pilnowanie startu**: po wdrożeniu Deployra sprawdza, czy usługi nie padają, nie restartują się w kółko i czy healthcheck nie zgłasza błędu.
  Jeśli coś jest nie tak, w zadaniu widać ostatnie logi, a stack, który wcześniej działał, wraca do poprzedniego pliku, zmiennych i obrazów.
  Danych w wolumenach i wgranych plików to nie cofa.
- **Historia**: 20 ostatnich wersji pliku i zmiennych, z opisem zmiany, porównaniem i przywracaniem.
- **Podgląd na żywo** przy edycji: błąd z numerem linii, zmienne bez wartości (hasła można wylosować), baza otwarta na internet, usługi, które
  nie wstaną po restarcie serwera, oraz to, co się zmieni.
- **Logi** wszystkich usług razem, z filtrem i wyborem usług, a także kopia stacka i usuwanie razem z danymi.

Potrzebny jest węzeł w wersji 5.3.2 lub nowszej, a do stacków z Gita i ich kopii 6.0.0. Na starszym działają: edycja, restart, zatrzymanie i logi.

## Przejęcie kontenerów spoza Deployry

**Węzeł → Kontenery → Przejmij jako aplikację** (albo przycisk na stronie kontenera). Deployra czyta `docker inspect`: obraz, polecenie,
port, zmienne (bez domyślnych z obrazu), wolumeny i limity. Stary kontener staje i zostaje jako kopia `<nazwa>-pre-deployra`, a na jego
miejscu powstaje aplikacja z tym samym obrazem, danymi i portem hosta — od teraz z wdrożeniami, domeną, alertami i przenoszeniem.
Jeśli nowy kontener nie wstanie, stary wraca sam. Kontenery stacków compose przejmuje się jako stack (Węzeł → Stacki).

Aplikacja dopisana bez przejęcia (np. skryptem, z samym obrazem i portem), której kontenerem jest dokładnie jeden kontener spoza
Deployry, zostaje przejęta automatycznie przy pierwszym wdrożeniu (także **Napraw** i **Aktualizuj**) — z konfiguracją z tego kontenera.
Port przechodzi na nowy kontener, a stary jest usuwany, gdy nowy działa (i odpowiada przez HTTP, jeśli aplikacja ma domenę); inaczej stary wraca.

**Aktualizacja w miejscu**: przy **Napraw** i **Aktualizuj** taki kontener (a kontener ze stacka compose, np. z Portainera — zawsze) nie jest
przejmowany, tylko odtwarzany na nowym obrazie: ta sama nazwa, porty, sieci, wolumeny (także anonimowe) i etykiety stacka; zmienne,
polecenie i katalog roboczy ze starego obrazu nie przechodzą do nowego. Stary czeka jako `<nazwa>-pre-update` i wraca, jeśli nowy nie wstanie
(albo nie odpowiada). Obraz w pliku stacka zmień też w Portainerze — inaczej ponowne wdrożenie stacka przywróci stary.

**Aplikacje → Kontenery** pokazuje wszystkie kontenery ze wszystkich węzłów, które nie są aplikacjami (z przyciskiem **Przejmij**).

## Konta z przypisanymi serwerami (jak w Pterodactylu)

**Ustawienia → Użytkownicy → edycja → Dostęp: Tylko przypisane serwery.** Takie konto widzi w panelu tylko **Moje serwery** —
każdy inny adres jest zamknięty (nie tylko ukryty w menu). Przy użytkowniku (ikona serwerów) przypisujesz aplikacje albo kontenery
i dla każdego zaznaczasz uprawnienia: **zasilanie** (start / stop / restart / kill), **logi**, **konsola**, **pliki** (pełny menedżer plików —
przeglądanie, edycja, wgrywanie plików i folderów, pobieranie, zmiana nazw, usuwanie — tylko w kontenerze tej aplikacji; do tego
wgrywanie ZIP-a), **wdrażanie** i **zmienne** (edycja env aplikacji). Uprawnienia są osobne dla każdego przypisanego serwera — na
jednym mogą być pliki, na innym same logi. Użytkownik widzi zużycie RAM/CPU, status i adres swoich serwerów.

## Dwie bramki („widelec”)

Ruch publiczny może wchodzić inną maszyną niż hub WireGuard — np. Oracle (80/443) + mikr.us (WireGuard). Bramka brzegowa dołącza do
huba jak węzeł (**Tunel → Bramka brzegowa**), a panel przenosi na nią hosty proxy, certyfikaty, statystyki i bany. Instrukcja krok po
kroku: [docs/tutorial.pl.md](docs/tutorial.pl.md).

## Pluginy

**Ustawienia → Pluginy** pokazują listę pluginów, włączają je i wyłączają oraz instalują nowe z ZIP. Plugin to katalog z
`plugin.json` w `<DEPLOYRA_DATA>/plugins/` i może dodać:

- szablony aplikacji do kreatora — wbudowany *Katalog aplikacji* ma Uptime Kumę, Vaultwardena, Giteę, n8n, Grafanę, File Browser
  i WordPressa z MariaDB, a sekrety `${RANDOM}` losują się na miejscu;
- paczki językowe, także nowe języki;
- kod Pythona: strony z pozycją w menu, karty na pulpicie i stronie aplikacji, obsługę zdarzeń (wdrożenie, awaria, alert, kopia…),
  pracę co kilka minut, adresy dla innych programów, narzędzia dla AI i ustawienia z gotowym formularzem.

Wgrane pluginy startują wyłączone, a plugin z kodem może włączyć tylko ktoś z uprawnieniem do ryzykownych ustawień — kod pluginu
działa z uprawnieniami panelu. Nowa wersja pluginu działa od razu po wgraniu, bez restartu panelu.

Dokumentacja: [docs/plugins.pl.md](docs/plugins.pl.md). Przykłady: [notes](examples/plugins/notes) (notatki i przypomnienia, pokazuje
wszystkie możliwości; do pobrania też z panelu) i [events-log](examples/plugins/events-log) (dziennik zdarzeń z webhookiem).

## Przesiadka z Portainera i NPM

1. Postaw bramkę i węzeł (wyżej). Istniejące kontenery od razu widać w zakładce **Kontenery**.
2. **Import z NPM**: wgraj `database.sqlite` (`docker cp npm:/data/database.sqlite .`), wskaż, że stary adres (np. `10.8.0.2`
   z drugiego NPM-a) to teraz węzeł „dom”, i zaimportuj.
3. Przestaw DNS domen na IP bramki (albo zaznacz rekordy DNS / Cloudflare Tunnel). Certyfikaty wystawią się po imporcie.
4. Gdy wszystko działa — wyłącz NPM-y i Portainera. 🎉

## Logowanie i poczta

**Klucze dostępu (passkey)** dodajesz w **Moim koncie**. Zastępują hasło i kod. Działają tylko pod domeną panelu z HTTPS, na której je dodano.

**Google, GitHub, Discord, OpenID Connect**: w **Ustawienia → Logowanie** wpisujesz identyfikator i sekret własnej aplikacji OAuth2, a u dostawcy
adres powrotu, który pokazuje panel. Konto łączysz w **Moim koncie**. Przy liście dostępu możesz zaznaczyć, że tym samym kontem wchodzi się na
stronę za logowaniem Deployra.

**Poczta** (**Ustawienia → Poczta**) używa skrzynki, którą już masz; Deployra nie stawia serwera pocztowego. Po podłączeniu SMTP nowe konta
aktywuje się linkiem z wiadomości, działa reset hasła, 2FA kodem z e-maila i ostrzeżenia o zmianach na koncie. IMAP jest opcjonalny: panel sprawdza
nim, czy wiadomość nie wróciła jako niedostarczona.

## API

Token tworzysz w **Ustawienia → API**: zaznaczasz, co może, i wybierasz aplikacje albo projekt. W karcie **Dokumentacja API** jest
lista wszystkich adresów z polami, przykładami i adresem Twojego panelu. To samo jest w [docs/api.pl.md](docs/api.pl.md), a opis dla
programów (OpenAPI) pod `/api/v1/openapi.json`.

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" "https://panel.example.com/api/v1/apps/blog/deploy?wait=30"
```

Token nigdy nie może więcej niż jego właściciel. Token do wybranych aplikacji albo projektu nie widzi reszty.

## Metryki dla Prometheusa i Grafany

`GET /api/v1/metrics` podaje stan węzłów, aplikacji, monitorów, kopii i certyfikatów. Utwórz token z samą zgodą **metryki**
(**Ustawienia → API**), wklej go do konfiguracji Prometheusa z zakładki **Prometheus + Grafana** i zaimportuj gotowy pulpit.

## Bezpieczeństwo

- **Synchronizacja** (dawne „Diffie-Hellman”): X25519 + HKDF, wiadomości pieczętowane HMAC-iem z jednorazowego kodu / tokenu —
  nie da się podmienić kluczy bez kodu. Stare DH na liczbach pierwszych < 100 z XOR-em jest usunięte.
- Każde żądanie panel → bramka/węzeł jest podpisane HMAC-SHA256 (znacznik czasu ±60 s, nonce przeciw powtórkom); ruch idzie tunelem WG.
- API węzła i bramki słucha tylko na adresie w tunelu; pula portów aplikacji jest dostępna wyłącznie z `wg0` (reguła `DOCKER-USER`).
- Hasła: scrypt (N=2^15, r=8, p=3 — według OWASP równoważne N=2^17 przy ćwiartce pamięci; starsze hashe przeliczane przy logowaniu).
  Sesje: ciasteczko httponly + token CSRF, nowa sesja przy każdym logowaniu, lista aktywnych sesji z wylogowaniem w **Moim koncie**;
  karta otwarta przed ponownym zalogowaniem sama pobiera nowy token CSRF. Strony panelu idą z `Cache-Control: no-store, private`,
  więc żaden CDN ani proxy nie zapamięta cudzej strony. Formularze z cudzymi danymi logowania są ukryte przed menedżerami haseł,
  więc przeglądarka nie podstawi ich jako Twojego loginu do panelu. Sekrety zaszyfrowane AES-GCM w bazie.
- **2FA** (TOTP albo kod z e-maila, do tego 10 kodów zapasowych) i **klucze dostępu** w **Moim koncie**; administrator może wymagać 2FA od wszystkich (Ustawienia → Użytkownicy).
- Limity logowania trwałe w bazie: 10 błędów na 15 min z adresu, rosnące opóźnienie dla konta (bez blokady, którą mógłby wywołać obcy);
  prawdziwy adres klienta także za bramką brzegową (adresy tunelowe bramek są zaufanymi pośrednikami).
- **Pierwsza konfiguracja** (`/setup`) wymaga kodu z logów panelu — obcy nie założy administratora na świeżej instalacji ani po resecie.
- Nagłówki: `X-Frame-Options`, CSP `frame-ancestors`, `nosniff`, `Referrer-Policy`, HSTS przy HTTPS.
- **Dziennik zdarzeń** (Ustawienia → Dziennik): logowania (także nieudane), każda zmiana (metoda, ścieżka, status — bez treści
  formularzy), WebSSH, terminal, logowania list dostępu; filtry i eksport CSV; alerty o logowaniu z nowego adresu i serii nieudanych.
- Uprawnienia ryzykowne (nadaje tylko konto z „uprawnieniami ryzykownymi”): terminal, surowy nginx, tunel, usuwanie, edycja kont,
  przeglądarka baz, **dostęp do hosta z kontenerów** (ścieżki systemowe, `docker.sock`, sieć hosta, `privileged`, `cap_add` — też
  w compose) i **WebSSH**. Konta administratora nie zmieni nikt bez pełnego dostępu; zmiana własnego hasła wymaga obecnego.
- Tokeny API mają zakres, datę ważności i nie dają więcej niż konto; nowy token jest pokazywany raz.
- Ochrona przed SSRF: powiadomienia, monitory URL i zdalne bazy nie sięgną usług metadanych chmury (169.254.169.254 itd.).
- Bramka ufa `X-Forwarded-Proto` tylko od zaufanych pośredników; podpis węzła sprzed restartu (nieznane nonce) jest odrzucany;
  blokada parowania liczona per adres IP; token gita nie trafia na linię poleceń.

## Zużycie RAM

Wszystko na `python:3.13-alpine`, jeden worker uvicorn, ciężkie biblioteki ładowane leniwie (np. asyncssh dopiero przy pierwszym koncie SFTP).
Limity w plikach compose: panel 160 MB, backend 192 MB, Deployra-WG 128 MB, nginx 96 MB. Zmierzone (RSS) w środowisku
deweloperskim na Windowsie (CPython 3.14, z narzutem DLL): panel ~87 MB, backend ~70 MB (bez SFTP; najwięcej waży docker-py),
bramka ~72 MB. Bezczynny węzeł w 6.0.0 zużywa o ponad połowę mniej procesora niż w 5.3.2. Na Linuksie/musl wychodzi zwykle mniej — sprawdź `docker stats` u siebie. Aktualizator to `sleep` w pętli
(~1 MB + kilka MB narzutu Dockera na kontener).

## Rozwój

```bash
python -m venv .venv && .venv/Scripts/pip install -e shared fastapi uvicorn jinja2 python-multipart httpx cryptography docker psutil asyncssh pymysql loguru pyyaml websockets pytest
python scripts/dev_stack.py --reset --seed   # bramka + węzeł (atrapa Dockera) + panel na localhoście, z przykładowymi danymi
```

Panel: http://127.0.0.1:8080 (`admin@deployra.local` / `kosmos-demo`). Działa na Windowsie — bez WireGuarda, nginx i Dockera.

Testy: `pytest shared/tests`, `cd backend && pytest tests`, `cd gateway && pytest tests`, `cd frontend && pytest tests`,
`bash updater/tests/test_updater.sh` (aktualizator z atrapą Dockera i prawdziwym gitem).

Struktura: `shared/` (podpisy, parowanie, WireGuard, zadania, schematy, aktualizacje) · `backend/` (węzeł) · `gateway/` (Deployra-WG) ·
`frontend/` (panel) · `updater/` (sidecar aktualizacji) · `deploy/` (compose) · `docs/` ([dokumentacja](docs/README.pl.md), źródła decyzji w `docs/research/`).
Stary kod (NiceGUI) został w historii gita.

## Znane ograniczenia

- Hosty za proxy Cloudflare (pomarańczowa chmurka, nie tunel) liczą odwiedzających po adresach krawędzi Cloudflare.
- Stacki w CT na Proxmoxie: pliki compose leżą na hoście, więc montowania ścieżek względnych nie zadziałają — używaj wolumenów nazwanych.
- Wdrożenia bez przestojów, logowanie Deployra, HTTP/3 i przywracanie baz są pokryte testami z atrapą Dockera i nginx — przy
  pierwszym użyciu patrz w log wdrożenia i `nginx -t` na bramce.
