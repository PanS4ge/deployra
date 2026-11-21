# Research: Automatyzacja i ułatwienie połączeń proxy domena-kontener w Deployra

> Badanie oparte na źródłach pierwotnych: Docker Engine API specyfikacji v1.45+, dokumentacji Traefik Proxy (Docker Provider), Coolify v4 (Proxy & Application FQDN routing), Cosmos Server (Cosmo Reverse Proxy Container integration) oraz architekturze Deployry (WireGuard mesh + Nginx Gateway + Deployra Panel).

---

## 1. Wstęp i stan obecny w Deployra

W Deployra ruch z zewnątrz trafia na bramkę brzegową/hub (`deployra_gateway`, Nginx + lego SSL), która jest połączona z węzłami roboczymi (`nodes`) szyfrowanym tunelem WireGuard (podsieć `10.66.0.0/24`).

### Dotychczasowy proces podłączania domeny do kontenera:
1. Użytkownik uruchamia kontener na węźle (lub tworzy aplikację).
2. Sprawdza na liście kontenerów lub w szczegółach kontenera, na jakim porcie zewnętrznym (`HostPort`) usługa nasłuchuje.
3. Przechodzi do menu **Proxy → Nowy host**.
4. Ręcznie wpisuje domenę.
5. Ręcznie wybiera węzeł z listy.
6. Ręcznie przepisuje port kontenera z pamięci.
7. Zapisuje konfigurację.

**Problemy obecnego podejścia:**
- **Wysoki próg wejścia i podatność na błędy:** Pomyłka w numerze portu skutkuje błędem 502 Bad Gateway w Nginx.
- **Brak powiązania zwrotnego (dwukierunkowości):** W widoku kontenera użytkownik nie widzi, jakie domeny są do niego podpięte.
- **Zbędny kontekstowy przeskok:** Zamiast kliknąć „Podłącz domenę” bezpośrednio przy kontenerze, użytkownik musi przeklikiwać się przez formularze.

---

## 2. Analiza rozwiązań konkurencyjnych (Primary Sources)

### A. Traefik Proxy (Docker Provider)
- **Źródło:** [Traefik Official Docs: Docker Provider](https://doc.traefik.io/traefik/providers/docker/)
- **Mechanizm:** Traefik nasłuchuje zdarzeń Docker daemona przez socket `/var/run/docker.sock`. Konfiguracja routingu odbywa się za pomocą etykiet (*Docker Labels*):
  - `traefik.enable=true`
  - `traefik.http.routers.<name>.rule=Host(\`app.example.com\`)`
  - `traefik.http.services.<name>.loadbalancer.server.port=8080`
- **Wnioski dla Deployry:** Etykiety kontenera (`Labels`) są świetnym nośnikiem metadanych, ale w architekturze wielowęzłowej Deployry (wielu nodów połączonych przez WireGuard z centralną bramką Nginx) scentralizowany panel kontrolny jest idealnym miejscem do zarządzania tabelą `sites` z możliwością automatycznego odczytu etykiet i portów kontenerów.

### B. Coolify (v4)
- **Źródło:** [Coolify Docs: Applications & Domains](https://docs.coolify.io/knowledge-base/applications/)
- **Mechanizm:** W Coolify każde wdrożenie kontenera posiada pole **Domains (FQDN)** bezpośrednio w widoku aplikacji/kontenera (np. `https://api.myproject.com`). Panel automatycznie:
  - Generuje konfigurację Traefik/Caddy.
  - Wykrywa port wystawiony w Dockerfile (`EXPOSE`) lub zmienną `PORT`.
  - W przypadku portów mapowanych automatycznie generuje proxy pass do adresu IP kontenera w sieci Docker.
- **Wnioski dla Deployry:** Użytkownik powinien mieć możliwość zdefiniowania domeny lub kliknięcia „Wystaw domenę” bezpośrednio z widoku kontenera, bez konieczności opuszczania kontekstu tego kontenera.

### C. Cosmos Server (Cosmo Cloud)
- **Źródło:** [Cosmos Cloud Documentation: Reverse Proxy & Container Linking](https://cosmos-cloud.io/doc/reverse-proxy/)
- **Mechanizm:** Cosmos posiada widok kontenerów z przyciskiem **URL / Expose**. Po kliknięciu Cosmos automatycznie pobiera listę otwartych portów z Docker API (`InspectContainerResponse.NetworkSettings.Ports`), proponuje pierwszy port webowy (np. 80, 8080, 3000) i jednym kliknięciem tworzy regułę Reverse Proxy.

---

## 3. Rekomendowana architektura usprawnień w Deployra

Na podstawie analizy wzorców rynkowych wyznaczono 4 kluczowe usprawnienia:

### 1. Prefill parametrów w `/proxy/hosts/new`
Obsługa parametrów GET:
- `node_id`: ID węzła, na którym działa kontener.
- `port`: Port kontenera (HostPort lub PrivatePort).
- `domain`: Sugerowana nazwa domeny.
- `hint`: Nazwa kontenera (służąca do podpowiedzi domeny i szablonu).
- `scheme`: `http` lub `https`.

### 2. Akcja 1-klik w widoku kontenera (`nodes/container.html`)
- W nagłówku akcji kontenera: przycisk **„Podłącz domenę” / „Wystaw domenę”** kierujący do `/proxy/hosts/new` z uzupełnionymi parametrami kontenera.
- W sekcji portów (`Ports`): przycisk / link przy każdym wystawionym porcie.
- W szczegółach kontenera: sekcja **„Podłączone domeny (Proxy)”** listująca domeny już przekierowane na dany węzeł i port.

### 3. Dynamiczny wybór kontenera w formularzu Proxy (`site_form.html`)
- Nowy endpoint panelu: `GET /proxy/api/node-containers?node_id=<id>` zwracający aktywne kontenery na danym węźle wraz z ich portami.
- W sekcji „Cel (Target)” pod wyborem węzła: możliwość rozwinięcia listy kontenerów na tym węźle i kliknięcia w kontener, co automatycznie uzupełnia port i proponuje optymalny szablon konfiguracji.

### 4. Spójność z istniejącym systemem szablonów (Presets)
Jeśli obraz kontenera to np. `nextcloud`, `vaultwarden`, `portainer`, `jellyfin` lub `homeassistant`, system automatycznie aktywuje odpowiedni szablon Nginx (WebSockets, body size, HSTS itp.).
