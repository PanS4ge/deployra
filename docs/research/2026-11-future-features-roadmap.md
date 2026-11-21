# Research & Roadmap: Co można dodać do Deployra — Analiza trendów DevOps, wzorców konkurencji i innowacji

> Stan na listopad 2026. Badanie oparte na źródłach pierwotnych: oficjalnej dokumentacji upstream, kodzie źródłowym i architekturze platform:
> - **Dokploy** (Open-source Next.js PaaS, Docker Swarm / Compose, S3 Backups) [dokploy.com](https://dokploy.com)
> - **Coolify v4** (PHP/Laravel PaaS, Nixpacks, One-Click Templates, S3 Logical DB Dumps) [docs.coolify.io](https://docs.coolify.io)
> - **Kamal 2** (37signals, zero-overhead deployment CLI, `kamal-proxy` zero-downtime buffer) [kamal-deploy.org](https://kamal-deploy.org)
> - **Cosmos Server / Cosmo Cloud** (SmartShield WAF, container reverse proxy, App Store, OIDC SSO) [cosmos-cloud.io](https://cosmos-cloud.io)
> - **Dozzle** (Real-time container log viewer, multi-container tailing, JSON pretty-print) [dozzle.dev](https://dozzle.dev)
> - **Beszel** (Ultra-lightweight agent-hub metrics, per-container Docker stats, alert thresholds) [beszel.dev](https://beszel.dev)
> - Oraz kodzie źródłowym Deployra (`c:\Users\patry\Desktop\deployra`).

---

## 1. Wstęp: Gdzie Deployra jest liderem, a gdzie są szanse rozwoju

### W czym Deployra już wygrywa z konkurencją:
1. **Bezpieczeństwo sieciowe:** Architektura WireGuard mesh (`10.66.0.0/24`) łącząca centralny panel, bramkę Nginx i węzły. Węzły robocze nie muszą mieć ani jednego otwartego portu publicznego w internecie (w przeciwieństwie do Coolify czy Dokploy, które wymagają otwartego portu SSH 22 lub portów aplikacji na każdym serwerze).
2. **Zaawansowana bramka brzegowa:** Własny moduł bramki z Nginx + lego, automatyczną analizą logów przez syslog UDP, auto-banem IP, geoblokadą GeoIP i obsługą Cloudflare Tunnels w jednym miejscu.
3. **Wbudowany SFTP i edytor:** Serwer SFTP z chrootem per aplikacja (`asyncssh`) oraz wbudowany wizualny edytor stron WWW.
4. **Wsparcie dla niszowych platform:** Wbudowane wsparcie dla serwerów Minecraft (DeployraBridge) oraz skaner podatności pakietów OSV.dev.

---

## 2. Zestawienie 9 kluczowych pomysłów na rozwój Deployra

Poniżej znajduje się szczegółowa analiza 9 obszarów technologicznych, które mogą wynieść Deployrę do poziomu najbardziej kompletnego narzędzia PaaS / Self-hosted na rynku.

---

### Pomysł 1: Katalog aplikacji 1-klik (App Store / Marketplace)
- **Problem:** Aby uruchomić popularną aplikację (Nextcloud, Vaultwarden, n8n, Ghost, Plausible, Uptime Kuma, Supabase, Meilisearch), użytkownik musi ręcznie szukać obrazu Docker, konfigurować wolumeny, zmienne środowiskowe, bazy danych i porty.
- **Wzorce rynkowe:**
  - *Cosmos Server:* Repo `cosmos-servapps-official` z plikami `cosmos-compose.json` i `description.json`. Użytkownik klika „Install”, wybiera domenę, a system sam tworzy kontenery, wolumeny i zabezpieczone reverse proxy.
  - *Coolify:* Ponad 280 gotowych szablonów społecznościowych (Community Templates) w formacie Docker Compose ze zdefiniowanymi zmiennymi (`${SERVICE_PASSWORD_64}`, `${APP_KEY}`).
- **Architektura dla Deployra:**
  - Dodanie zakładki **Szablony (App Store)** w menu głównym.
  - Katalog szablonów przechowywany jako lokalne pliki JSON/YAML (np. `shared/deployra_common/templates/apps/`) lub pobierany dynamicznie z oficjalnego repozytorium GitHub Deployry.
  - Szablon definiuje: nazwę, ikonę, kategorię, zalecane zasoby RAM/CPU, formularz zmiennych (np. hasło bazy, klucz szyfrowania), `ContainerSpec` / Compose oraz domyślny preset Nginx (np. WebSockets, upload size).
  - Wdrożenie 1-kliknięciem: utworzenie aplikacji + automatyczne wystawienie domeny proxy z certyfikatem SSL.

---

### Pomysł 2: Automatyczne logiczne kopie zapasowe baz danych do S3/R2 (Database Backups Engine)
- **Problem:** Deployra posiada automatyczną kopię bazy panelu oraz ręczny zrzut bazy w kontenerze (`dump_sql`). Brakuje jednak zautomatyzowanego, cyklicznego wykonywania logicznych zrzutów baz danych aplikacji (Postgres, MySQL, MariaDB, Mongo) ze zdefiniowaną retencją i wysyłką do S3/Cloudflare R2.
- **Wzorce rynkowe:**
  - *Dokploy:* Wbudowana funkcja harmonogramu kopii zapasowych baz (`cron`). Dokploy wykonuje `docker exec` zrzutu (np. `pg_dump -Fc` lub `mysqldump`), kompresuje strumień gzipem i przesyła go wieloczęściowo (multipart) do S3, utrzymując np. 7 kopii dziennych i 4 tygodniowe.
  - *Dokku:* Wtyczki `dokku-postgres:backup-schedule` integrujące się z S3.
- **Architektura dla Deployra:**
  - Rozszerzenie istniejącego `deployra_panel.services.backup_storage` (który obsługuje już S3/R2 przez SigV4 bez ciężkiego boto3).
  - Tabela `db_backup_schedules`: `(app_id, container_id, engine, cron_expr, retention_days, storage_id)`.
  - Węzeł wykonuje zrzut z poziomu `docker_svc` (`pg_dump` / `mariadb-dump` w kontenerze) i strumieniuje zaszyfrowany plik `.sql.gz` bezpośrednio do skonfigurowanego magazynu S3.

---

### Pomysł 3: Zaawansowane logi i Live Multi-Container Stream (Dozzle Pattern)
- **Problem:** Obecnie logi kontenera są podglądane pojedynczo w zakładce kontenera. Przy aplikacjach wielokontenerowych (np. Docker Compose: `web` + `worker` + `db`) diagnozowanie problemów wymaga otwierania 3 różnych kart.
- **Wzorce rynkowe:**
  - *Dozzle:* Lekka aplikacja w Go streamingująca logi przez Docker socket. Oferuje:
    - **Multi-container streaming:** Łączenie logów z wybranych kontenerów w jeden wspólny strumień z kolorowymi prefiksami usług.
    - **JSON Pretty-Printing:** Automatyczne formatowanie logów JSON (często emitowanych przez aplikacje Node.js/Go/Python).
    - **Filtry Regex i poziomy logów:** Błyskawiczne filtrowanie w przeglądarce (`level=error`).
- **Architektura dla Deployra:**
  - Rozszerzenie endpointu SSE w panelu o parametr `containers=cid1,cid2,cid3`.
  - Widok wspólnego okna konsoli w zakładce Aplikacji/Stacka z możliwością zaznaczania checkboxów, z których kontenerów chcemy widzieć logi.
  - Przełącznik formatowania JSON i filtr poziomu logów (`ERR`, `WARN`, `INFO`).

---

### Pomysł 4: Zero-Downtime Deployments (Blue-Green / Kamal-proxy Pattern)
- **Problem:** Podczas aktualizacji kontenera lub wdrożenia nowej wersji z Gita, stary kontener jest zatrzymywany, po czym uruchamiany jest nowy. Powoduje to kilkusekundowy (lub dłuższy przy wolnym starcie) przestój aplikacji dla użytkowników końcowych.
- **Wzorce rynkowe:**
  - *Kamal 2:* Wprowadził `kamal-proxy`. Podczas deployu:
    1. Uruchamia nowy kontener obok starego na losowym wolnym porcie.
    2. Odpytuje healthcheck (np. `GET /up` lub `GET /health`) co 1 sekundę.
    3. Gdy nowy kontener odpowie kodem 200, proxy natychmiast buforuje ruch i przełącza routing na nowy port.
    4. Daje staremu kontenerowi czas na dokończenie trwających połączeń (`drain timeout`), po czym go usuwa.
  - *Dokku:* Start nowego kontenera obok, zmiana upstreama w Nginx, 60s retire starych procesów.
- **Architektura dla Deployra:**
  - Ponieważ Deployra zarządza Nginxem na bramce, mechanizm jest wyjątkowo prosty w implementacji:
    1. Nowy kontener wstaje na tymczasowym porcie (np. `HostPort: 20050`).
    2. Węzeł sprawdza HTTP status kontenera.
    3. Panel aktualizuje wpis `site.target.port` na bramce i przeładowuje Nginx (`nginx -s reload` — przeładowanie w Nginx jest w 100% bezstratne dla aktywnych połączeń!).
    4. Węzeł zatrzymuje stary kontener dopiero po pomyślnym przełączeniu Nginxa.

---

### Pomysł 5: GitOps, Webhooki CI/CD i Auto-Update obrazów
- **Problem:** Wdrożenie nowej wersji wymaga zalogowania się do panelu i kliknięcia „Aktualizuj” lub „Wdróż”.
- **Wzorce rynkowe:**
  - *Dokploy / Coolify:* Dedykowany unikalny webhook per aplikacja (`https://panel.../api/deploy-webhook/{token}`). Push do gałęzi `main` w GitHub/GitLab wyzwala wdrożenie.
  - *Watchtower / Portainer:* Cykliczne sprawdzanie rejestru Docker (Docker Hub, GHCR) – jeśli ukazał się nowy digest obrazu z tym samym tagiem (np. `:latest`), aplikacja jest automatycznie aktualizowana.
- **Architektura dla Deployra:**
  - Deployra posiada już endpointy webhooków HMAC dla aplikacji, ale warto dodać:
    - Opcję **Auto-Deploy on Git Push** z filtrowaniem gałęzi i tagów.
    - Opcję **Watchtower / Image Poll** — zadanie w tle co N godzin sprawdzające, czy SHA manifestu obrazu w rejestrze się zmienił (z powiadomieniem lub auto-aktualizacją).

---

### Pomysł 6: Zewnętrzne kanały powiadomień (Discord, Telegram, Slack, Ntfy, Webhook)
- **Problem:** Alerty w panelu pojawiają się w tabeli `alerts` i w dzwonku powiadomień. Jeśli administrator nie jest zalogowany w panelu, dowie się o awarii dopiero po wejściu na stronę.
- **Wzorce rynkowe:**
  - *Uptime Kuma / Beszel:* Zintegrowane powiadomienia przez Telegram Bot API (prosty token bota i Chat ID), Discord Webhook (URL webhooka) oraz Ntfy (darmowe powiadomienia push na telefon).
- **Architektura dla Deployra:**
  - Dodanie w `deployra_panel/services/notify.py` uniwersalnych eksporterów wiadomości:
    - Telegram: `POST https://api.telegram.org/bot<token>/sendMessage`
    - Discord: `POST <webhook_url>` z ładnym formatowaniem embed (kolory czerwony dla błędu, zielony dla naprawienia).
    - Ntfy / Gotify: proste zapytanie HTTP POST.
  - Użytkownik w **Ustawienia → Powiadomienia** wkleja webhook Discorda lub token Telegrama i wybiera, jakie alerty chce otrzymywać (np. tylko krytyczne: awaria węzła, atak DDoS/bany, błąd odnowienia SSL, wyczerpanie dysku/RAM).

---

### Pomysł 7: Lekki monitoring zasobów w czasie (Wzorowany na Beszel)
- **Problem:** Panel pokazuje bieżące zużycie CPU/RAM/Dysku węzła i kontenera na żywo, ale nie pozwala zobaczyć, co działo się np. w nocy (brak historii metryk).
- **Wzorce rynkowe:**
  - *Beszel:* Nie wymaga ciężkiego Prometheusa (który potrafi zużyć 500 MB – 1 GB RAM-u). Agent w Go/Python co 60 sekund zbiera próbki metryk i zapisuje je w kompaktowej bazie time-series (lub SQLite) z automatycznym zagęszczaniem (1 min próbki przez 24h, 1h średnie przez 30 dni).
- **Architektura dla Deployra:**
  - Backend na węźle co minutę dopisuje punkt pomiarowy do lokalnej bazy (lub wysyła paczkę do panelu): CPU %, RAM MB, Net TX/RX, Disk IO.
  - W panelu: estetyczne, responsywne wykresy SVG (lub Chart.js / uPlot) pokazujące zużycie zasobów w widoku 24h / 7d / 30d.

---

### Pomysł 8: Healthchecki, Restart-loop Protection i Auto-healing
- **Problem:** Jeśli kontener wejdzie w pętlę awarii (crash-loop, ciągłe restarty co 2 sekundy), Docker bez końca go restartuje, zapychając procesor i logi.
- **Wzorce rynkowe:**
  - *Cosmos Server / Kubernetes:* Detekcja pętli restartów. Jeśli kontener zrestartuje się więcej niż np. 5 razy w ciągu 2 minut:
    1. Kontener zostaje wstrzymany.
    2. Panel generuje alert o pętli awarii z wyciągiem ostatnich 20 linii logu.
    3. Administrator otrzymuje powiadomienie z gotową przyczyną (np. błędna zmienna środowiskowa, brak połączenia z bazą).
- **Architektura dla Deployra:**
  - Wzbogacenie usługi `watch.py` o monitorowanie `c.RestartCount` i flagi `st.Restarting`.
  - Możliwość zdefiniowania własnego testu HTTP Healthcheck w formularzu aplikacji (np. oczekiwany kod 200 pod `/healthz`).

---

### Pomysł 9: SmartShield WAF & Ochrona aplikacji per-domena (Cosmos Pattern)
- **Problem:** Bramka Deployra posiada globalny auto-ban na podstawie liczby błędów 404 i prób sondowania z syslogu, ale brakuje reguł per-domena.
- **Wzorce rynkowe:**
  - *Cosmos SmartShield:* Zabezpiecza aplikacje przed skanowaniem endpointów administracyjnych, automatycznymi botami scrapującymi i atakami słownikowymi.
- **Architektura dla Deployra:**
  - Dodanie w ustawieniach hosta proxy:
    - Opcji **Wymuś Cloudflare Turnstile / Bot Check** przed wrażliwymi aplikacjami.
    - Opcji **Geoblokada per domena** (np. panel i phpMyAdmin dostępne tylko z Polski/UE, a publiczny blog dostępny dla całego świata).
    - Opcji **Rate Limit per ścieżka** (np. limit 5 zapytań/min na `/wp-login.php` lub `/api/login`).

---

## 3. Podsumowanie i priorytetyzacja (Macierz Wpływ / Złożoność)

| Funkcja | Wpływ na użytkownika | Złożoność wdrożenia | Status / Rekomendacja |
|---|---|---|---|
| **1. 1-Click App Store (Marketplace)** | 🔥 Bardzo wysoki | Średnia | **Najwyższy priorytet** — drastycznie ułatwia adopcję platformy przez nowych użytkowników |
| **2. Zewnętrzne powiadomienia (Telegram / Discord / Ntfy)** | 🔥 Bardzo wysoki | Niska | **Szybka wygrana (Quick Win)** — kluczowe dla bezpieczeństwa w produkcji |
| **3. Automatyczne backupy baz do S3/R2** | 🔥 Bardzo wysoki | Średnia | **Wysoki priorytet** — moduł S3 już istnieje w Deployra, wystarczy harmonogram i dumper |
| **4. Multi-container Live Log Viewer (Dozzle)** | Średni | Niska / Średnia | Bardzo poprawia komfort diagnozowania aplikacji |
| **5. Zero-Downtime Deployments (Blue-Green)** | Wysoki | Średnia | Istotne dla aplikacji produkcyjnych wymagających 99.99% uptime |
| **6. Historia wykresów zasobów 24h/7d (Beszel)** | Średni | Średnia | Estetyczny i użyteczny dodatek do dashboardu |
| **7. Auto-Deploy z Gita / Rejestru (Watchtower)** | Wysoki | Niska | Dopełnienie workflow CI/CD |
| **8. Geoblokada i rate-limit per domena (WAF)** | Średni | Niska | Rozszerzenie istniejących możliwości bramki Nginx |
| **9. Auto-healing i detekcja Crash-loop** | Średni | Niska | Zabezpieczenie stabilności serwerów |
