# Research: Co mają inne projekty (Coolify, Dokku, CapRover, Kamal 2, Portainer, Cosmos), a czego brakuje w Deployra

> Stan na 2026-10-18. Badanie oparte wyłącznie na źródłach pierwotnych: oficjalnej dokumentacji upstream,
> publicznych repozytoriach GitHub (kod źródłowy, commity, specyfikacje) oraz kodzie źródłowym Deployry (`c:\Users\patry\Desktop\deployra`).
> Każde twierdzenie podparte bezpośrednim odnośnikiem do źródła pierwotnego.

---

## 1. Skrótowa macierz porównawcza (7 platform × 12 obszarów)

| Obszar | **Deployra** | **Coolify (v4)** | **Dokku** | **CapRover** | **Kamal 2** | **Portainer (CE/BE)** | **Cosmos Server (Cosmo)** |
|---|---|---|---|---|---|---|---|
| **1. Bazy danych & auto-backup** | Kontenery/Compose; brak natywnego silnika zrzutów DB aplikacji do S3 (tylko backup stanu panelu) | Wbudowane bazy (PG, MySQL, MariaDB, Mongo, ClickHouse); auto-dump do S3/R2; UI importu/restore | Oficjalne wtyczki datastore (`dokku-postgres` itp.); `backup-auth`, auto-upload S3, harmonogram w cron | One-Click Apps; brak silnika backupu baz/S3 w rdzeniu (delegowane do wtyczek/kontenerów) | Kontenery jako `accessories`; brak wbudowanego systemu zrzutów/S3 (narzędzia zewnętrzne) | Kontenery/stacki; brak wbudowanego mechanizmu zrzutów baz danych aplikacji | Restic + Rclone; snapshoty wolumenów kontenerów do chmury; brak zrzutów logicznych per silnik |
| **2. Zero-downtime deployments** | Zatrzymanie starego kontenera przed startem nowego (krótki downtime); rollback przy awarii | Traefik / Caddy; start nowego kontenera obok starego, przełączenie po Docker Healthcheck | Start nowego kontenera obok, test `healthchecks` z `app.json`, przełączenie w Nginx, 60s retire | Docker Swarm rolling updates (`start-first`); **brak ZD dla aplikacji z wolumenami (stop-first)** | Dedykowany **`kamal-proxy`**; buforowanie ruchu w locie, test `/up` co 1s, bezstratne przełączenie | Standalone: brak (stop/start); Swarm/K8s: natywne rolling update orkiestratora | Własny proxy w Go; restart kontenera (brak równoległego buforowania blue-green) |
| **3. Buildpacki & autodetekcja** | Autorski lekki system Runtime (Python, Node, PHP, Go, Rust itp.) bez ciężkich paczek; Dockerfile | **Nixpacks** (główny silnik), **Railpack (Beta)**, Dockerfile, Compose, Static | **Herokuish** (Heroku buildpacks v2a), **Pack CLI** (Cloud Native Buildpacks), Dockerfile | Szablony `captain-definition` (`templateId`), Dockerfile; brak Nixpacks/CNB | Brak; wyłącznie **Dockerfile** i `docker buildx` | Brak; prebuilt obrazy, Dockerfile w Git lub Compose | Brak; prebuilt obrazy i Compose z App Store |
| **4. Git & Preview Environments** | Klonowanie repo, Dockerfile build, webhooki GitHub/Gitea (HMAC-SHA256); brak PR Previews | **GitHub App**, automatyczne PR Previews, komentarze na PR, izolowane env, auto-destroy | `git push dokku`; review apps budowane skryptami CI (`apps:clone`); brak GitHub App w rdzeniu | Webhooki per aplikacja; brak natywnych środowisk podglądowych PR | Narzędzie CLI; podglądy przez `destinations` w CI/CD; brak wbudowanego bota PR | Webhooki do stacków Git; brak PR previews i integracji z GitHub App | Brak wsparcia dla workflow developerskich Git/PR |
| **5. Skalowanie & Multi-node** | **WireGuard Hub-and-Spoke** (overlay 10.66.0.0/24); Proxmox LXC; migracja 1-klik; brak replik pojedynczej aplikacji | Centralny panel zarządza wieloma nodami po SSH; **brak wbudowanego LB między nodami** (wymaga zewnętrznego LB); Swarm wycofywany (deprecated) | Tradycyjnie 1 host (`dokku scale web=N`); eksperymentalne planisty `scheduler-k3s` / `nomad` | **Docker Swarm w rdzeniu**; skalowanie replik w UI; routing mesh i load balancing Nginx | Wiele nodów w `hosts:`; równoległy deploy SSH; brak klastra — wymaga zewnętrznego LB | Zarządzanie klastrami Docker Swarm i Kubernetes; agent Edge; brak LB dla węzłów standalone | Pojedynczy host (zarządzanie lokalnym daemonem Docker) |
| **6. Rejestry kontenerów** | Własna tabela `registries`, szyfrowanie haseł AES/Fernet, normalizacja domen, auto-auth | Obsługa Docker Hub, GHCR, AWS ECR (auto-token), prywatne registry | Wtyczka `dokku registry:login` (globalnie lub per app) | Zarządzanie rejestrami w UI; możliwość wdrożenia prywatnego registry 1-klikiem | Wymóg bazowy w `deploy.yml` (`registry:`); obsługa ECR, GHCR, Docker Hub | Pełna integracja + **Registry Browser** (przeglądanie tagów, manifestów w Portainer BE) | Konfiguracja poświadczeń przy pullu; brak zaawansowanego menedżera rejestrów |
| **7. Auth / Forward Auth / SSO** | Hasła bcrypt; Nginx Access Lists (Basic Auth htpasswd + IP allow/deny); brak SSO/OIDC | Panel: OAuth/OIDC (GitHub, Google, Authentik). Aplikacje: Basic Auth; Forward Auth via Traefik | Panel brak (SSH); aplikacje: wtyczka `http-auth` (Basic Auth); brak wbudowanego OIDC | Panel: hasło + 2FA TOTP; aplikacje: ręczny Nginx Basic Auth; brak Forward Auth | Brak panelu; brak Forward Auth w `kamal-proxy` | Panel: RBAC, 2FA, OAuth/OIDC (BE), LDAP (CE); brak ochrony aplikacji | **Lider: wbudowany OIDC Provider, Passkeys (WebAuthn), 2FA oraz natywny Forward Auth proxy** |
| **8. Zadania cykliczne (Cron)** | Wewnętrzne zadania systemowe (odświeżanie statystyk, certyfikatów); brak UI dla crona aplikacji | **Scheduled Tasks** w UI; cron wewnątrz kontenera (`docker exec`) lub na hoście; historia logów | **Deklaratywny cron w `app.json`**; komendy `dokku cron:*`; integracja z crontabem hosta | Brak w UI; wymaga kontenera pobocznego (np. Ofelia) lub crona wewnątrz obrazu | Wsparcie dla dedykowanych kontenerów workerów (`cmd: bin/jobs`); brak crona w web-kontenerze | Host Jobs (w Portainer Business); brak zarządzania cronem wewnątrz kontenerów | Globalne harmonogramy backupów; brak interfejsu crona dla pojedynczych kontenerów |
| **9. Zmienne środowiskowe & Sekrety** | Szyfrowane w bazie panelu; env w ContainerSpec i Compose; brak podziału build/runtime | Rozdzielenie **Build-time** vs **Runtime**; widok .env; zmienne współdzielone (Team/Shared) | `config:set`; separacja build-time vs runtime (w Dockerfile tylko runtime); zmienne `--global` | Konfiguracja env w UI (bulk/pary klucz-wartość); brak zmiennych współdzielonych | Podział na `env.clear` i `env.secret` (pobieranie z 1Password, Bitwarden, AWS Secrets) | Stacks `.env`; grupy współdzielonych zmiennych środowiskowych w Portainer BE | Konfiguracja env w edytorze kontenera/Compose; brak centralnego magazynu sekretów |
| **10. Przeglądanie wolumenów / Web UI** | **Wbudowany serwer SFTP (asyncssh) z chrootem per aplikacja**; upload ZIP; brak eksploratora w przeglądarce | Edycja pojedynczych File Mounts w UI; brak eksploratora drzewa wolumenów (zalecany Filebrowser) | Brak interfejsu graficznego (tylko CLI i mapowanie ścieżek hosta) | Mapowanie ścieżek hosta; brak wbudowanego menedżera plików w UI | Brak (narzędzie CLI) | **Wbudowany Volume Browser** (upload, download, rename, delete bezpośrednio w UI) | Storage Manager (dyski i punkty montowania); brak edytora plików wewnątrz wolumenów |
| **11. Disaster Recovery platformy** | Auto-backup bazy panelu (JSON) do **S3/R2 (SigV4 bez boto3)**, SFTP, FTP, dysk lokalny | **Instance Backup** bazy i konfiguracji Coolify do S3; wymóg zachowania pliku `APP_KEY` | Archiwizacja katalogów systemowych (`/var/lib/dokku`); skrypty eksportu do tarballa | Backup konfiguracji do pliku `.tar` z UI; brak automatycznego eksportu na S3 w UI | **Architektura bezstanowa** – brak bazy danych; odtworzenie bezpośrednio z `deploy.yml` w Git | Backup konfiguracji do zaszyfrowanego `.tar.gz`; harmonogram backupu do S3 w Portainer BE | Kopia konfiguracji i wolumenów przez Restic/Rclone do chmury (S3, B2 itp.) |
| **12. Nowoczesne protokoły & Bezpieczeństwo** | **Brak otwartych portów (WireGuard/Cloudflare Tunnel)**; real-time badanie logów, GeoIP, auto-ban (ipset/Nginx 444) | HTTP/3 QUIC (w Caddy lub Traefik); brak wbudowanego WAF/GeoIP (możliwy CrowdSec plugin) | Standardowy Nginx (HTTP/2); HTTP/3 wymaga własnej kompilacji; wtyczka fail2ban | Nginx (HTTP/2); certbot Let's Encrypt; podstawowy rate-limit; brak zintegrowanego WAF/GeoIP | `kamal-proxy` (HTTP/1.1 i HTTP/2, Let's Encrypt TLS); brak HTTP/3, WAF czy GeoIP | Zabezpieczenie panelu (TLS, IP allowlist); brak warstwy proxy dla ruchu aplikacyjnego | **SmartShield**: wbudowany WAF, ochrona anty-DDoS, ochrona przed botami, blokowanie GeoIP |

---

## 2. Szczegółowa analiza 12 obszarów technicznych

### Obszar 1: Zarządzanie bazami danych i automatyczne kopie zapasowe

#### Coolify (v4)
* **Mechanizm:** Coolify oferuje dedykowane zasoby bazy danych jako niezależne byty (*Standalone Databases*): PostgreSQL, MySQL, MariaDB, MongoDB, ClickHouse oraz SQLite.
* **Kopie zapasowe i S3:** Każda baza posiada wbudowany harmonogram backupów konfigurowany wyrażeniem cron. Coolify uruchamia natywne narzędzia silnika (`pg_dump`, `mariadb-dump`, `mongodump`) wewnątrz kontenera bazy danych, po czym opcjonalnie wysyła skompresowany plik do zdefiniowanego w panelu magazynu S3 (*S3 Storage*: AWS S3, Cloudflare R2, MinIO, Wasabi).
* **Przywracanie (Restore):** W zakładce *Import Backup* dostępny jest pełny interfejs przywracania danych ze wskazanego pliku lokalnego, z dysku serwera lub bezpośrednio z bucketa S3. Silniki in-memory (Redis, Dragonfly, KeyDB) nie posiadają logicznego dumpera w UI – polegają na trwałości wolumenów (pliki `.rdb` / `.aof`).
* **Źródła:**
  * Dokumentacja baz danych i kopii zapasowych: [docs.coolify.io/knowledge-base/database-backups](https://docs.coolify.io/knowledge-base/database-backups)
  * Integracja z S3 Storage: [docs.coolify.io/knowledge-base/s3/introduction](https://docs.coolify.io/knowledge-base/s3/introduction)

#### Dokku
* **Mechanizm:** Realizowany przez oficjalne wtyczki datastore (`dokku-postgres`, `dokku-mysql`, `dokku-redis`, `dokku-mariadb`, `dokku-mongo`).
* **Kopie zapasowe i S3:** Dokku posiada zintegrowany interfejs eksportu i importu:
  * Eksport lokalny: `dokku postgres:export <db-name> > dump.sql`
  * Konfiguracja poświadczeń AWS/S3: `dokku postgres:backup-auth <db-name> <key-id> <secret-key> <region> <signature-version> <endpoint-url>`
  * Zrzut do S3: `dokku postgres:backup <db-name> <bucket-name>`
  * Automatyczny harmonogram: `dokku postgres:backup-schedule <db-name> "0 3 * * *" <bucket-name>` (wpis generowany w systemowym crontabie).
* **Przywracanie:** `dokku postgres:import <db-name> < dump.sql`.
* **Źródła:**
  * Dokumentacja kopii zapasowych Dokku: [dokku.com/docs/advanced-usage/backups](https://dokku.com/docs/advanced-usage/backups/)
  * Repozytorium oficjalnej wtyczki: [github.com/dokku/dokku-postgres](https://github.com/dokku/dokku-postgres)

#### CapRover
* **Mechanizm:** Bazy danych instalowane są jako *One-Click Apps* (PostgreSQL, MySQL, Redis, MongoDB) lub za pośrednictwem szablonów Docker Compose.
* **Kopie zapasowe i S3:** CapRover **nie posiada wbudowanego silnika automatycznych zrzutów baz danych do S3**. Oficjalna dokumentacja podkreśla, że funkcja panelu *Backup & Recovery* zabezpiecza jedynie metadane i konfigurację panelu, pomijając dane wolumenów i baz. Użytkownik musi samodzielnie zainstalować kontenery pomocnicze (np. dedykowany kontener cron z `pg_dump` lub aplikację Duplicati).
* **Źródła:**
  * Dokumentacja kopii zapasowych: [caprover.com/docs/backup-and-recovery.html](https://caprover.com/docs/backup-and-recovery.html)
  * Katalog aplikacji One-Click: [caprover.com/docs/one-click-apps.html](https://caprover.com/docs/one-click-apps.html)

#### Kamal 2
* **Mechanizm:** Bazy danych definiowane są jako akcesoria (*accessories*) w pliku `config/deploy.yml` (np. sekcja `accessories: db:`).
* **Kopie zapasowe:** Kamal nie zarządza cyklem życia kopii zapasowych ani eksportem do S3. Stan bazy utrwalany jest w wolumenie wskazanym na hoście docelowym. Wszelkie kopie zapasowe wymagają zewnętrznych skryptów na hoście lub w CI.
* **Źródła:**
  * Konfiguracja akcesoriów: [kamal-deploy.org/docs/configuration/accessories/](https://kamal-deploy.org/docs/configuration/accessories/)

#### Portainer
* **Mechanizm:** Brak koncepcji bazy danych jako zarządzanego obiektu. Bazy uruchamiane są jako zwykłe kontenery lub stacki Compose.
* **Kopie zapasowe:** Brak automatycznych zrzutów logicznych baz danych czy ich eksportu do S3 w UI.
* **Źródła:**
  * Dokumentacja Portainer: [docs.portainer.io/user/docker/stacks/add](https://docs.portainer.io/user/docker/stacks/add)

#### Cosmos Server
* **Mechanizm:** Wykorzystuje silnik kopii zapasowych oparty na **Restic oraz Rclone**. Pozwala na snapshotowanie wolumenów kontenerów oraz katalogów konfiguracyjnych do magazynów chmurowych (S3, B2, Google Drive). Nie wykonuje jednak natywnych, spójnych transakcyjnie zrzutów logicznych per silnik (np. `pg_dump`).
* **Źródła:**
  * Repozytorium: [github.com/azukaar/Cosmos-Server#backup](https://github.com/azukaar/Cosmos-Server#backup)

#### Implementacja w Deployra
* **Stan obecny:** W Deployra wdrożono zaawansowany wielocelowy sterownik kopii zapasowych (`frontend/deployra_panel/services/backup_storage.py`), obsługujący S3/R2 (własna implementacja SigV4 na `httpx` bez ciężkiego SDK `boto3`), SFTP, FTP oraz dysk lokalny.
* **Luka:** Zabezpiecza on wyłącznie konfigurację i tabele panelu (`settings`, `sites`, `apps`, `certificates` itp.). Zrzuty baz danych aplikacji (Postgres, MariaDB z szablonów pluginów) nie są jeszcze automatycznie kolejkowane do S3 – dane spoczywają w wolumenach Docker na węzłach.

---

### Obszar 2: Zero-downtime deployments i warstwa Proxy

#### Coolify (v4)
* **Architektura Proxy:** Domyślnie **Traefik v2/v3** lub opcjonalnie **Caddy** (`lucaslorentz/caddy-docker-proxy`). Konfiguracja generowana jest dynamicznie na podstawie etykiet Docker i plików w `/data/coolify/proxy/dynamic/`.
* **Mechanizm Zero-Downtime:** Coolify tworzy nowy kontener obok działającego. Warunkiem włączenia ruchu na nową instancję jest pozytywny wynik Docker Healthcheck (`HEALTHCHECK` w Dockerfile lub zdefiniowany w UI endpoint HTTP). Traefik automatycznie wykrywa gotowość nowego kontenera i zaczyna kierować do niego ruch, po czym stara instancja jest wygaszana.
* **Źródła:**
  * Zarządzanie proxy: [docs.coolify.io/knowledge-base/traefik/](https://docs.coolify.io/knowledge-base/traefik/)
  * Konfiguracja Caddy: [docs.coolify.io/knowledge-base/proxy/caddy](https://docs.coolify.io/knowledge-base/proxy/caddy)

#### Dokku
* **Architektura Proxy:** Domyślnie Nginx (z wtyczkami dla Caddy lub Traefik).
* **Mechanizm Zero-Downtime:** 
  1. Uruchamia nowy kontener na losowym wolnym porcie obok istniejącej instancji.
  2. Uruchamia sprawdzanie stanu zdrowia zdefiniowane w `app.json` (klucz `healthchecks`) za pomocą zapytań `curl` lub odczekuje `DOKKU_DEFAULT_CHECKS_WAIT` (domyślnie 10 sekund).
  3. Po przejściu testów atomowo aktualizuje konfigurację upstream w Nginx i wykonuje `nginx -s reload`.
  4. Odczekuje okres karencji `DOKKU_WAIT_TO_RETIRE` (domyślnie 60 sekund), umożliwiając dokończenie trwających połączeń w starym kontenerze przed jego zniszczeniem.
* **Źródła:**
  * Wdrożenia Zero-Downtime: [dokku.com/docs/deployment/zero-downtime-deploys/](https://dokku.com/docs/deployment/zero-downtime-deploys/)
  * Sprawdzanie stanu (Healthchecks): [dokku.com/docs/deployment/healthchecks/](https://dokku.com/docs/deployment/healthchecks/)

#### CapRover
* **Architektura Proxy:** Nginx uruchomiony jako usługa Docker Swarm (`captain-nginx`).
* **Mechanizm Zero-Downtime:** Polega bezpośrednio na mechanizmie aktualizacji kroczących Docker Swarm (`update_config: order: start-first`).
* **Kluczowe ograniczenie:** Zero-downtime działa **wyłącznie dla aplikacji bezstanowych**. Jeżeli aplikacja ma oznaczony atrybut "Persistent Data", Docker Swarm nie może uruchomić równolegle dwóch instancji montujących ten sam lokalny katalog hosta. Wówczas CapRover wymusza tryb `order: stop-first`, co powoduje zauważalny przestój.
* **Źródła:**
  * Zero Downtime w CapRover: [caprover.com/docs/zero-downtime-deployment.html](https://caprover.com/docs/zero-downtime-deployment.html)

#### Kamal 2
* **Architektura Proxy:** Autorski, wyspecjalizowany proxy **`kamal-proxy`** napisany w Go (zastąpił Traefika z wersji Kamal 1).
* **Mechanizm Zero-Downtime:** 
  * Rezygnacja z Traefika wynikała z opóźnień pollingu etykiet i trudności w bezbłędnym drenowaniu połączeń.
  * `kamal-proxy` wprowadza imperatywne przełączanie: po uruchomieniu nowego kontenera proxy odpytuje endpoint `/up` co 1 sekundę. W momencie potwierdzenia sprawności ruch zostaje natychmiast przekierowany na nowy kontener.
  * Proxy posiada zdolność buforowania nadchodzących zapytań HTTP w pamięci podczas ułamka sekundy potrzebnego na przełączenie upstreamu, eliminując błędy 502 Bad Gateway.
* **Źródła:**
  * Dokumentacja kamal-proxy: [kamal-deploy.org/docs/configuration/proxy/](https://kamal-deploy.org/docs/configuration/proxy/)
  * Analiza przejścia z Traefik na kamal-proxy: [kamal-deploy.org/docs/upgrading/kamal-2-upgrade/](https://kamal-deploy.org/docs/upgrading/kamal-2-upgrade/)

#### Implementacja w Deployra
* **Stan obecny:** Ruch kierowany jest centralnie: `Nginx na bramce VPS -> tunel WireGuard (wg0) -> węzeł -> kontener aplikacji`.
* **Mechanizm przełączania (`backend/deployra_backend/services/apps.py:replace_container`):**
  1. Pobiera identyfikator istniejącego kontenera i zatrzymuje go/usuwa (`client.api.remove_container(force=True)`).
  2. Uruchamia nowy kontener z nowym obrazem (`docker_svc.run_container`).
  3. Czeka przez `ctx.wait_seconds` (ok. 6s) sprawdzając czy kontener nie uległ awarii.
  4. W przypadku błędu przywraca stary obraz (`previous_image`).
* **Wniosek:** Deployra posiada automatyczny rollback, ale **nie oferuje jeszcze zero-downtime deployment** – podczas wymiany kontenera występuje kilkusekundowe okno niedostępności aplikacji (zwracany kod 502 Bad Gateway na bramce Nginx).

---

### Obszar 3: Buildpacki i autodetekcja technologii

#### Coolify (v4)
* **Silniki budowania:** 
  * **Nixpacks** (domyślny i zalecany): automatycznie bada repozytorium, wykrywa język (Node, Python, Go, Rust, PHP, Java, Ruby itp.), konfiguruje pakiety systemowe z repozytoriów Nix i generuje zoptymalizowany obraz Docker. Konfiguracja przez `nixpacks.toml`.
  * **Railpack (Beta):** nowoczesny silnik budowania z projektu Railway.
  * **Dockerfile & Docker Compose:** manualna kontrola.
  * **Static:** wdrażanie aplikacji statycznych serwowanych przez wbudowany Nginx.
* **Źródła:**
  * Build Packs w Coolify: [docs.coolify.io/applications/build-packs/introduction](https://docs.coolify.io/applications/build-packs/introduction)

#### Dokku
* **Silniki budowania:**
  * **Herokuish (`builder-herokuish`):** tradycyjna implementacja specyfikacji buildpacków Heroku v2a (`gliderlabs/herokuish`). Automatycznie wykrywa obecność `package.json`, `requirements.txt`, `Gemfile` itp.
  * **Cloud Native Buildpacks (`builder-pack`):** nowoczesny standard CNCF oparty na narzędziu `pack-cli` i pliku `project.toml` (wykorzystuje m.in. buildpacki Paketo i Heroku CNB).
  * **Dockerfile (`builder-dockerfile`):** budowanie klasyczne.
  * *Hierarchia:* Dokku domyślnie preferuje buildpacki przed plikiem `Dockerfile`, chyba że wprost wymuszono wybór komendą `dokku builder:set <app> selected dockerfile`.
* **Źródła:**
  * Zarządzanie builderami: [dokku.com/docs/deployment/builders/builder-management/](https://dokku.com/docs/deployment/builders/builder-management/)
  * Herokuish: [dokku.com/docs/deployment/builders/herokuish/](https://dokku.com/docs/deployment/builders/herokuish/)

#### CapRover
* **Mechanizm:** Opiera się na pliku konfiguracyjnym `captain-definition` (`schemaVersion: 2`):
  * Wykorzystuje wbudowane szablony Dockerfile (`templateId: "node/24"`, `python-django`, `php` itp.).
  * Brak silnika Nixpacks czy Cloud Native Buildpacks wewnątrz panelu.
* **Źródła:**
  * Specyfikacja captain-definition: [caprover.com/docs/captain-definition-file.html](https://caprover.com/docs/captain-definition-file.html)

#### Kamal 2
* **Mechanizm:** Całkowity brak buildpacków. Kamal wymaga przygotowanego pliku `Dockerfile` w repozytorium i buduje obrazy za pomocą `docker buildx` na maszynie dewelopera lub dedykowanym builderze.
* **Źródła:**
  * Konfiguracja buildera: [kamal-deploy.org/docs/configuration/builder/](https://kamal-deploy.org/docs/configuration/builder/)

#### Implementacja w Deployra ("Coolify for LowEnd boxes")
* **Architektura:** Świadomie **zrezygnowano z Nixpacks i Cloud Native Buildpacks**. Silniki te wymagają setek megabajtów (lub gigabajtów) pamięci RAM na pamięć podręczną i kompilację, co uniemożliwiłoby stabilną pracę na maszynach 512 MB RAM.
* **Własny system `Apps from files` (`deployra_common/runtimes.py`):**
  * Użytkownik wgrywa ZIP lub wysyła pliki przez SFTP.
  * Deployra uruchamia jednorazowy, lekki kontener instalatora zależności (`pip install`, `npm install && npm run build`, `go build`, `cargo build`).
  * Aplikacja uruchamia się z oficjalnego, odchudzonego obrazu bazowego z zamontowanymi plikami aplikacji (`/srv/deployra/sites/<slug>`).

---

### Obszar 4: Integracja z Git i środowiska podglądowe (PR / Preview Deployments)

#### Coolify (v4)
* **Integracja:** Pierwszorzędne wsparcie dla **GitHub App**, GitLab oraz Bitbucket.
* **Preview Deployments:** 
  * W pełni zautomatyzowane środowiska podglądowe dla Pull Requestów / Merge Requestów.
  * Dynamiczne domeny na podstawie szablonu wildcard (np. `https://{{pr_id}}.preview.example.com`).
  * Automatyczne dodawanie komentarzy i status checks na GitHubie z bezpośrednim linkiem do wdrożonego podglądu.
  * Automatyczne niszczenie kontenerów, wolumenów i tras proxy po scaleniu (merge) lub zamknięciu PR.
  * Odrębne zmienne środowiskowe (*Preview Deployment Environment Variables*) zapobiegające wyciekowi sekretów produkcyjnych.
* **Źródła:**
  * Dokumentacja PR Previews: [docs.coolify.io/knowledge-base/git/pull-request-preview-deployments](https://docs.coolify.io/knowledge-base/git/pull-request-preview-deployments)

#### Dokku
* **Integracja:** Model push (`git push dokku <branch>:main`).
* **Preview Deployments:** Brak wbudowanej aplikacji GitHub App w rdzeniu, ale Dokku udostępnia atomowe komendy CLI (`dokku apps:clone`, `dokku apps:exists`, `dokku apps:destroy`), które powszechnie wykorzystuje się w potokach GitLab CI / GitHub Actions do tworzenia Review Apps.
* **Źródła:**
  * CI/CD i Review Apps: [dokku.com/docs/deployment/continuous-integration/gitlab-ci/](https://dokku.com/docs/deployment/continuous-integration/gitlab-ci/)

#### CapRover & Kamal 2 & Portainer
* Żadne z tych narzędzi nie posiada wbudowanego mechanizmu GitHub App ani automatycznych podglądów PR z komentarzami. Środowiska stagingowe/przeglądowe realizowane są manualnie lub poprzez zewnętrzne potoki GitHub Actions.

#### Implementacja w Deployra
* Deployra posiada wdrożoną obsługę repozytoriów Git z automatycznym klonowaniem i budowaniem Dockerfile oraz weryfikację webhooków GitHub/Gitea po sygnaturze HMAC-SHA256 (`X-Hub-Signature-256`, `X-Gitea-Signature`).
* **Luka:** Brak automatycznych środowisk Preview per Pull Request oraz integracji z GitHub App.

---

### Obszar 5: Skalowanie horyzontalne i orkiestracja multi-node

#### CapRover
* **Architektura:** W pełni oparta na **Docker Swarm**.
* **Skalowanie:** Użytkownik w interfejsie graficznym definiuje liczbę instancji (np. `instances: 4`). Docker Swarm Routing Mesh automatycznie balansuje ruch pomiędzy węzłami klastra (węzły Worker dołączane przez SSH lub `docker swarm join`).
* **Źródła:**
  * Klastrowanie Swarm: [caprover.com/docs/clustering.html](https://caprover.com/docs/clustering.html)

#### Coolify (v4)
* **Architektura:** Węzły dołączane przez SSH.
* **Multi-server w v4:** Pozwala wdrożyć tę samą aplikację na wielu serwerach (obraz jest budowany raz, pushowany do registry, po czym uruchamiany na wskazanych nodach).
* **Brak Load Balancera:** Coolify **nie zarządza ruchem między nodami**. Wymaga od użytkownika skonfigurowania zewnętrznego Load Balancera (AWS ALB, Hetzner LB, Cloudflare Load Balancing).
* **Status Docker Swarm:** Wsparcie dla Docker Swarm było eksperymentalne w v4 i zostało **oficjalnie oznaczone jako wycofywane (deprecated) – zostanie usunięte w Coolify v5**.
* **Źródła:**
  * Multi-server: [docs.coolify.io/knowledge-base/server/multiple-servers](https://docs.coolify.io/knowledge-base/server/multiple-servers)
  * Deprecjacja Swarm: [docs.coolify.io/knowledge-base/docker/swarm](https://docs.coolify.io/knowledge-base/docker/swarm)

#### Kamal 2
* **Architektura:** Deklaratywna orkiestracja wielu niezależnych maszyn (`hosts: [web1, web2, web3]`). Brak warstwy orkiestratora typu Swarm czy K8s – Kamal zarządza procesami bezpośrednio przez Docker Engine i SSH.
* **Ruch:** Każdy serwer posiada własną instancję `kamal-proxy`. Do podziału ruchu wymagany jest zewnętrzny rekord DNS round-robin lub Cloud Load Balancer.
* **Źródła:**
  * Konfiguracja serwerów: [kamal-deploy.org/docs/configuration/servers/](https://kamal-deploy.org/docs/configuration/servers/)

#### Portainer
* Natywne zarządzanie klastrami Docker Swarm i Kubernetes (repliki, serwisy, overlay networks). W przypadku nodów Standalone zarządza nimi poprzez agenta (port 9001), lecz nie zapewnia między nimi load balancera.
* **Źródła:**
  * Zarządzanie klastrami: [docs.portainer.io/admin/environments/add](https://docs.portainer.io/admin/environments/add)

#### Implementacja w Deployra
* **Unikalna architektura sieciowa:** Deployra rozwiązuje problem rozproszonych serwerów domowych i VPS-ów za pomocą **wbudowanego huba WireGuard (`Deployra-WG`)**.
* Nody mogą znajdować się za podwójnym NAT-em (domowe laby, serwery Proxmox, VPS). Komunikacja odbywa się przez szyfrowany tunel w prywatnej podsieci `10.66.0.0/24`.
* **Przenoszenie aplikacji:** Wdrożono funkcję migracji aplikacji 1-kliknięciem między węzłami (przeniesienie plików, wolumenów i kont SFTP ze zmianą routingu na bramce Nginx).
* **Luka:** Deployra nie oferuje wieloinstancyjnego skalowania horyzontalnego (replik) tej samej aplikacji z load balancingiem wewnątrz klastra.

---

### Obszar 6: Zarządzanie rejestrami kontenerów

* **Coolify:** Posiada dedykowany moduł *Sources > Docker Registries*. Umożliwia rejestrację poświadczeń do Docker Hub, GHCR, GitLab Registry oraz AWS ECR (z automatycznym odświeżaniem tokenów AWS IAM). Niezbędny przy wdrożeniach multi-server.
  * Źródło: [docs.coolify.io/knowledge-base/docker/registries](https://docs.coolify.io/knowledge-base/docker/registries)
* **Dokku:** Moduł `dokku registry`: logowanie globalne lub per-aplikacja (`dokku registry:login`). Umożliwia pobieranie prywatnych obrazów (`dokku git:from-image`).
  * Źródło: [dokku.com/docs/deployment/registry-management/](https://dokku.com/docs/deployment/registry-management/)
* **Portainer:** Najbardziej rozbudowane środowisko. Portainer Business Edition zawiera **Registry Browser** – interaktywny interfejs do przeglądania repozytoriów, inspekcji warstw i usuwania nieużywanych tagów w rejestrach zgodnych z Docker Registry API v2.
  * Źródło: [docs.portainer.io/admin/registries/browse](https://docs.portainer.io/admin/registries/browse)
* **Deployra:** Zaimplementowano w `frontend/deployra_panel/services/registries.py`. Hasła są szyfrowane symetrycznie kluczem instalacji (`panel.sealer`), adresy rejestrów podlegają normalizacji, a funkcja `auth_for_image` automatycznie dopasowuje poświadczenia podczas wdrażania obrazów z GHCR, Docker Hub czy prywatnych instancji Harbor.

---

### Obszar 7: Uwierzytelnianie, Forward Auth i SSO

#### Cosmos Server (Lider w tej dziedzinie)
* **Mechanizm:** Cosmos został zaprojektowany z naciskiem na bezpieczeństwo tożsamości. Posiada wbudowany **serwer tożsamości OpenID Connect (OIDC)** oraz natywny **Forward Auth proxy**.
* **Możliwości:** Wspiera **Passkeys (WebAuthn / klucze FIDO2)** oraz 2FA (TOTP). Każdy wystawiony kontener można jednym kliknięciem objąć ochroną tożsamości – użytkownik próbujący wejść na aplikację jest przechwytywany przez interfejs logowania Cosmos i przepuszczany dopiero po pomyślnej autoryzacji.
* **Źródła:**
  * Cosmos Server Reverse Proxy & Auth: [github.com/azukaar/Cosmos-Server#reverse-proxy](https://github.com/azukaar/Cosmos-Server#reverse-proxy)

#### Coolify (v4)
* **Logowanie do panelu:** Wspiera OAuth2 / OIDC dla zespołów (GitHub, Google, Authentik, Zitadel).
* **Ochrona aplikacji:** W interfejsie dostępny jest automatyczny HTTP Basic Auth. Wdrożenie ochrony SSO (np. Authentik) przed dowolną aplikacją wymaga skonfigurowania pliku dynamicznego Traefika z regułą `forwardAuth` (`http://authentik-server:9000/outpost.goauthentik.io/auth/traefik`) i ręcznego dopięcia etykiety middleware do aplikacji.
* **Źródła:**
  * Authentik Forward Auth: [docs.coolify.io/knowledge-base/traefik/authentik-forward-auth](https://docs.coolify.io/knowledge-base/traefik/authentik-forward-auth)

#### Deployra
* Posiada listy dostępu (*Access Lists*) wzorowane na Nginx Proxy Managerze: HTTP Basic Auth (hasła w formatach htpasswd apr1/bcrypt) oraz reguły `allow`/`deny` IP.
* **Luka:** Brak wbudowanego modułu Forward Auth / SSO (OAuth2/OIDC/Passkeys) do ochrony aplikacji użytkownika bez własnej autoryzacji.

---

### Obszar 8: Zadania cykliczne (Cron wewnątrz kontenerów)

#### Coolify (v4)
* Posiada wbudowany interfejs **Scheduled Tasks** per aplikacja.
* Pozwala zdefiniować polecenie, czas timeoutu (od 60s do 36000s) oraz harmonogram cron.
* Coolify wykonuje polecenie wewnątrz działającego kontenera (`docker exec`) lub na hoście, gromadząc pełną historię wywołań i logów oraz udostępniając przycisk "Execute Now".
* Źródło: [docs.coolify.io/knowledge-base/scheduled-tasks](https://docs.coolify.io/knowledge-base/scheduled-tasks)

#### Dokku
* W pełni deklaratywna obsługa przez sekcję `cron` w pliku `app.json` w repozytorium:
  ```json
  {
    "cron": [{ "command": "python manage.py cleanup", "schedule": "0 2 * * *" }]
  }
  ```
* Dokku generuje odpowiednie wpisy systemowe uruchamiające polecenia w jednorazowych kontenerach aplikacji (`dokku run`). Komendy zarządzające: `dokku cron:list`, `dokku cron:run <app> <id>`.
* Źródło: [dokku.com/docs/deployment/process-management/cron/](https://dokku.com/docs/deployment/process-management/cron/)

#### CapRover & Kamal 2 & Deployra
* Brak dedykowanego interfejsu graficznego do planowania zadań cron w kontenerach aplikacji. Użytkownik musi uruchamiać demona cron wewnątrz obrazu kontenera lub uruchamiać osobny serwis typu worker.

---

### Obszar 9: Zmienne środowiskowe i sekrety

* **Coolify:** Zapewnia rygorystyczny podział na zmienne **Build-time** (przekazywane jako argumenty kompilacji Nixpacks/Dockerfile) oraz **Runtime** (wstrzykiwane przy starcie kontenera). Udostępnia widok formularza oraz edytor surowego formatu `.env`, zmienne wieloliniowe (np. klucze prywatne) oraz **Team / Shared Variables** – zestawy zmiennych współdzielone między wieloma projektami.
  * Źródło: [docs.coolify.io/knowledge-base/environment-variables](https://docs.coolify.io/knowledge-base/environment-variables)
* **Dokku:** Moduł `dokku config`. Zmienne deklarowane w Dockerfile są dostępne **wyłącznie w runtime** ze względów bezpieczeństwa (w buildpackach w obu etapach). Dokku obsługuje zmienne globalne (`dokku config:set --global`) oraz flagę `--no-restart` zapobiegającą niepotrzebnym restartom przy sekwencyjnym ustawianiu kluczy.
  * Źródło: [dokku.com/docs/configuration/environment-variables/](https://dokku.com/docs/configuration/environment-variables/)
* **Kamal 2:** Podział w `deploy.yml` na `env.clear` (jawne) oraz `env.secret`. Kamal potrafi pobierać sekrety dynamicznie w czasie wdrożenia z menedżerów haseł (1Password CLI, Bitwarden, AWS Secrets Manager) poprzez ewaluację szablonów ERB.
  * Źródło: [kamal-deploy.org/docs/configuration/env/](https://kamal-deploy.org/docs/configuration/env/)
* **Deployra:** Sekrety aplikacji są szyfrowane w bazie danych panelu za pomocą symetrycznego klucza instalacji (`panel.sealer`). Brak jednak rozróżnienia na etapy build/runtime w UI oraz brakuje grup zmiennych współdzielonych.

---

### Obszar 10: Przeglądanie wolumenów i Web File Manager

* **Portainer (Lider w UI):** Portainer (przy połączeniu przez Agent lub Swarm) posiada wbudowany **Volume Browser**. Pozwala przeglądać strukturę katalogów w wolumenach Docker, pobierać pliki na dysk lokalny, przesyłać nowe pliki bezpośrednio przez przeglądarkę, zmieniać nazwy i usuwać pliki bez logowania do konsoli serwera.
  * Źródło: [docs.portainer.io/user/docker/volumes/browse](https://docs.portainer.io/user/docker/volumes/browse)
* **Coolify:** Posiada interfejs Persistent Storage umożliwiający edycję pojedynczych plików podmontowanych jako *File Mount*, ale nie oferuje menedżera całych wolumenów (zaleca instalację zewnętrznych narzędzi, np. SFTPGo lub Filebrowser).
* **Deployra (Unikalne podejście inżynieryjne):** 
  * Deployra uruchamia **wbudowany w proces węzła serwer SFTP (`asyncssh`)**.
  * Każda strona/aplikacja posiada dedykowane konto SFTP z automatycznym chrootem do katalogu `/srv/deployra/sites/<slug>`.
  * Użytkownik może edytować pliki za pomocą dowolnego klienta SFTP (FileZilla, WinSCP, VS Code Remote).
  * Panel obsługuje także wgrywanie całych archiwów ZIP z atomową podmianą plików i zachowaniem katalogów trwałych (`data/`, `.deployra/`). Brak jedynie wizualnego eksploratora plików w przeglądarce.

---

### Obszar 11: Disaster Recovery i kopie zapasowe platformy

* **Deployra (Wyjątkowo dopracowana na tle konkurencji):**
  * Plik `frontend/deployra_panel/services/backup_storage.py` implementuje pełny eksport stanu panelu do formatu JSON.
  * Posiada wbudowaną obsługę 4 sterowników: **S3/MinIO/Cloudflare R2** (autorska implementacja SigV4 bez boto3), **SFTP**, **FTP** oraz **dysk lokalny**.
  * Automatycznie realizuje politykę retencji (usuwanie starych kopii powyżej zadanego limitu).
* **Coolify:** Moduł *Instance Backup* wykonuje zrzut wewnętrznej bazy danych PostgreSQL panelu na lokalny dysk lub do S3. Wymaga bezwzględnego zachowania pliku `APP_KEY` z `/data/coolify/source/.env`, bez którego deszyfracja bazy na nowej instancji jest niemożliwa.
  * Źródło: [docs.coolify.io/knowledge-base/instance/backup](https://docs.coolify.io/knowledge-base/instance/backup)
* **Kamal 2:** Pełna bezstanowość. Kamal nie posiada bazy danych panelu ani agentów działających w tle. Cały stan infrastruktury zapisany jest w pliku `deploy.yml` w repozytorium Git, co czyni disaster recovery natychmiastowym.
* **Portainer:** Tworzy archiwum `.tar.gz` chronione hasłem; w wersji Business posiada wbudowany harmonogram wysyłki kopii do AWS S3.

---

### Obszar 12: Nowoczesne protokoły i bezpieczeństwo sieciowe (HTTP/3, WAF, CrowdSec)

#### Cosmos Server
* Posiada autorski silnik **SmartShield**: wbudowany Web Application Firewall, zaawansowane reguły rate-limitingu, blokady ataków słownikowych, weryfikację botów oraz geolokalizacyjne blokowanie całych krajów (Geo-IP).

#### Deployra
* **Architektura odcinająca ekspozycję:** Nody z aplikacjami nie posiadają otwartych portów publicznych – ruch przechodzi wyłącznie przez tunel WireGuard lub opcjonalny Cloudflare Tunnel (`cloudflared`).
* **Aktywne bezpieczeństwo na bramce (`gateway/deployra_gateway/bans.py`):**
  * Wbudowana baza GeoIP (DB-IP Lite) identyfikująca kraj i dostawcę ISP dla każdego adresu IP.
  * Wykrywanie skanerów podatności w czasie rzeczywistym (próby odpytywania `/.env`, `/wp-login.php`, `/.git`).
  * Blokowanie na poziomie Nginx (`return 444` – natychmiastowe zerwanie połączenia bez wysyłania nagłówków) z pełną obsługą adresacji Cloudflare Real-IP.
  * Blokowanie na poziomie jądra Linuksa za pomocą **`ipset`** (zestawy `deployra-ban` i `deployra-ban6` z regułą `DROP` w łańcuchu `INPUT` iptables/ip6tables), co odcina ataki wolumetryczne przed obciążeniem Nginxa.
* **HTTP/3 QUIC:** W Deployra używany jest Nginx mainline, lecz HTTP/3 nie jest domyślnie skompilowany/włączony.
* **Coolify:** W przypadku użycia Caddy HTTP/3 działa od ręki; w Traefik wymaga modyfikacji konfiguracji statycznej. WAF i CrowdSec możliwe są do wdrożenia za pomocą wtyczek Traefika (np. CrowdSec Bouncer Middleware).

---

## 3. Podsumowanie i strategiczne wnioski dla Deployra

Deployra posiada znakomitą, unikalną pozycję rynkową jako **"Coolify for LowEnd boxes"**:
1. **Zwycięża w środowiskach o niskich zasobach (512 MB – 1 GB RAM):** Dokku i Coolify stają się ociężałe przy budowaniu obrazów przez Nixpacks/BuildKit i orkiestrowaniu kontenerów panelu bazodanowego. Deployra (FastAPI + Jinja2/htmx + SQLite) zużywa ułamek tych zasobów.
2. **Bezkonkurencyjne podejście do sieci domowej/hybrydowej:** Żadne inne narzędzie (Coolify, Dokku, Portainer, Kamal) nie ma wbudowanego huba WireGuard pozwalającego na bezproblemowe łączenie węzłów za NAT-em z publiczną bramką VPS w jednym kroku.
3. **Wbudowany SFTP i integracja z Proxmox VE:** Natywna obsługa kontenerów LXC na Proxmoxie bez instalacji agentów w każdym CT oraz wbudowany serwer SFTP w procesie to potężne wyróżniki.

### Główne luki funkcjonalne do nadrobienia (Roadmap):
1. **Wdrożenie Zero-Downtime Deployments:** Zmiana procedury w `services/apps.py` – uruchomienie nowego kontenera na porcie dynamicznym, weryfikacja HTTP healthchecku, przełączenie upstreamu w Nginx i dopiero wtedy usunięcie starego kontenera (wzorując się na mechanizmie Dokku i `kamal-proxy`).
2. **Kopie zapasowe baz danych aplikacji:** Rozszerzenie `backup_storage.py` (posiadającego już gotowy driver S3 SigV4) o zadania okresowego zrzutu baz (`pg_dump` / `mariadb-dump`) dla kontenerów bazodanowych uruchamianych z szablonów Deployry.
3. **Scheduled Tasks (Cron w UI):** Dodanie interfejsu do definiowania zadań cyklicznych wykonywanych wewnątrz kontenerów (`docker exec`) na wzór Coolify i Dokku.
4. **Forward Auth / SSO:** Wykorzystanie modułu Nginx `auth_request` do stworzenia prostej bramki tożsamości chroniącej aplikacje użytkownika.

---

## 4. Bibliografia i źródła pierwotne

* **Deployra:**
  * Repozytorium: [github.com/PanS4ge/deployra](https://github.com/PanS4ge/deployra)
  * Kod lokalny: `c:\Users\patry\Desktop\deployra\backend\deployra_backend\services\apps.py` (procedura deploy/rollback)
  * Kod lokalny: `c:\Users\patry\Desktop\deployra\frontend\deployra_panel\services\backup_storage.py` (sterowniki S3, SFTP, FTP)
  * Kod lokalny: `c:\Users\patry\Desktop\deployra\gateway\deployra_gateway\bans.py` (Nginx 444, ipset drop)
* **Coolify:**
  * Oficjalna dokumentacja: [docs.coolify.io](https://docs.coolify.io)
  * Bazy danych i kopie zapasowe: [docs.coolify.io/knowledge-base/database-backups](https://docs.coolify.io/knowledge-base/database-backups)
  * Konfiguracja Traefik i Caddy: [docs.coolify.io/knowledge-base/traefik/](https://docs.coolify.io/knowledge-base/traefik/)
  * Buildpacki (Nixpacks & Railpack): [docs.coolify.io/applications/build-packs/introduction](https://docs.coolify.io/applications/build-packs/introduction)
  * PR Previews: [docs.coolify.io/knowledge-base/git/pull-request-preview-deployments](https://docs.coolify.io/knowledge-base/git/pull-request-preview-deployments)
  * Multi-server i status Swarm: [docs.coolify.io/knowledge-base/server/multiple-servers](https://docs.coolify.io/knowledge-base/server/multiple-servers)
  * Scheduled Tasks: [docs.coolify.io/knowledge-base/scheduled-tasks](https://docs.coolify.io/knowledge-base/scheduled-tasks)
  * Instance Backup: [docs.coolify.io/knowledge-base/instance/backup](https://docs.coolify.io/knowledge-base/instance/backup)
  * Repozytorium: [github.com/coollabsio/coolify](https://github.com/coollabsio/coolify)
* **Dokku:**
  * Oficjalna dokumentacja: [dokku.com/docs/](https://dokku.com/docs/)
  * Zero-downtime & Healthchecks: [dokku.com/docs/deployment/zero-downtime-deploys/](https://dokku.com/docs/deployment/zero-downtime-deploys/)
  * Zarządzanie builderami: [dokku.com/docs/deployment/builders/builder-management/](https://dokku.com/docs/deployment/builders/builder-management/)
  * Wtyczka bazodanowa dokku-postgres: [github.com/dokku/dokku-postgres](https://github.com/dokku/dokku-postgres)
  * Zarządzanie zmiennymi i sekretami: [dokku.com/docs/configuration/environment-variables/](https://dokku.com/docs/configuration/environment-variables/)
  * Harmonogramy cron: [dokku.com/docs/deployment/process-management/cron/](https://dokku.com/docs/deployment/process-management/cron/)
  * Repozytorium: [github.com/dokku/dokku](https://github.com/dokku/dokku)
* **CapRover:**
  * Oficjalna dokumentacja: [caprover.com/docs/](https://caprover.com/docs/)
  * Zero-downtime i ograniczenia wolumenów: [caprover.com/docs/zero-downtime-deployment.html](https://caprover.com/docs/zero-downtime-deployment.html)
  * Klastrowanie i Docker Swarm: [caprover.com/docs/clustering.html](https://caprover.com/docs/clustering.html)
  * Specyfikacja captain-definition: [caprover.com/docs/captain-definition-file.html](https://caprover.com/docs/captain-definition-file.html)
  * Repozytorium: [github.com/caprover/caprover](https://github.com/caprover/caprover)
* **Kamal 2:**
  * Oficjalna dokumentacja: [kamal-deploy.org/docs/](https://kamal-deploy.org/docs/)
  * kamal-proxy: [kamal-deploy.org/docs/configuration/proxy/](https://kamal-deploy.org/docs/configuration/proxy/)
  * Architektura migracji Kamal 2: [kamal-deploy.org/docs/upgrading/kamal-2-upgrade/](https://kamal-deploy.org/docs/upgrading/kamal-2-upgrade/)
  * Konfiguracja akcesoriów (baz): [kamal-deploy.org/docs/configuration/accessories/](https://kamal-deploy.org/docs/configuration/accessories/)
  * Repozytoria: [github.com/basecamp/kamal](https://github.com/basecamp/kamal) oraz [github.com/basecamp/kamal-proxy](https://github.com/basecamp/kamal-proxy)
* **Portainer:**
  * Oficjalna dokumentacja: [docs.portainer.io](https://docs.portainer.io)
  * Przeglądarka wolumenów: [docs.portainer.io/user/docker/volumes/browse](https://docs.portainer.io/user/docker/volumes/browse)
  * Przeglądarka rejestrów: [docs.portainer.io/admin/registries/browse](https://docs.portainer.io/admin/registries/browse)
  * Kopie zapasowe konfiguracji do S3: [docs.portainer.io/admin/settings/backup](https://docs.portainer.io/admin/settings/backup)
  * Repozytorium: [github.com/portainer/portainer](https://github.com/portainer/portainer)
* **Cosmos Server (Cosmo Cloud):**
  * Oficjalny portal: [cosmos-cloud.io](https://cosmos-cloud.io)
  * Repozytorium GitHub: [github.com/azukaar/Cosmos-Server](https://github.com/azukaar/Cosmos-Server)
  * Moduł SmartShield i Reverse Proxy: [github.com/azukaar/Cosmos-Server#smartshield](https://github.com/azukaar/Cosmos-Server#smartshield)
  * Moduł kopii zapasowych Restic/Rclone: [github.com/azukaar/Cosmos-Server#backup](https://github.com/azukaar/Cosmos-Server#backup)
