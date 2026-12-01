# Research: Dlaczego certyfikat utworzony przez Deployrę powoduje ostrzeżenie „Twoje połączenie z tą witryną nie jest bezpieczne”

> Badanie oparte na źródłach pierwotnych: kodzie źródłowym Deployry (`gateway/`, `frontend/`, `shared/`, `deploy/`), specyfikacji Let's Encrypt Staging Environment, dokumentacji `go-acme/lego`, zachowaniu `nginx` (`ssl_reject_handshake`) oraz bezpośrednim teście połączenia TLS/HTTP z domeną `kupony.chlebek.site`.

---

## 1. Obserwacja wyjściowa i stan faktyczny (`kupony.chlebek.site`)

Na zrzucie ekranu z przeglądarki Chrome dla `kupony.chlebek.site` widać okno:
- **„Twoje połączenie z tą witryną nie jest bezpieczne”**
- **„Ostrzeżenia dotyczące zabezpieczeń tej strony zostały wyłączone. Włącz ostrzeżenia”**

Bezpośrednia weryfikacja sieciowa domeny `kupony.chlebek.site` (rekord A `138.2.182.146`, czyli bramka Deployra-WG) oraz inspekcja stanu panelu wykazały:
1. `GET http://kupony.chlebek.site` (port `80`) odpowiada kodem `200 OK` (`Server: nginx`, treść aplikacji `QUORBET — Portal Kuponów Fortu`).
2. Połączenie TLS na `kupony.chlebek.site:443` z SNI `kupony.chlebek.site` zostaje natychmiast odrzucone błędem `[SSL: TLSV1_UNRECOGNIZED_NAME] tlsv1 unrecognized name`.
3. W panelu Deployra host proxy `#61` (`kupony.chlebek.site`) ma `ssl_forced: false`, mimo że zadanie wystawienia certyfikatu (`af064f6600c74d9d`, `Certyfikat kupony.chlebek.site`) zakończyło się statusem `ok` (po wcześniejszej nieudanej próbie `63f8eddf1a304b5a`).

Ten sam komunikat w Chrome pojawia się w dwóch sytuacjach:
- Gdy witryna nie ma skonfigurowanego bloku HTTPS w `nginx` (`ssl_reject_handshake on;` na porcie `443`) i użytkownik po nieudanej próbie HTTPS przejdzie do nieszyfrowanego `http://` (Chrome w trybie *HTTPS-First* po kliknięciu „Kontynuuj mimo to” wyłącza ostrzeżenia dla witryny i pokazuje dokładnie ten dialog).
- Gdy certyfikat serwowany na porcie `443` jest niezaufany (np. **Let's Encrypt Staging**), nie obejmuje domeny w SAN, nie ma pełnego łańcucha CA lub jest samopodpisany — i użytkownik kliknął „Przejdź do witryny (niebezpieczne)”.

---

## 2. Analiza kodu źródłowego — wszystkie przyczyny źródłowe

### Przyczyna 1: Certyfikat wystawiony w `/certs` nie podpina się do istniejącego hosta i nie wymusza synchronizacji stanu proxy
- **Źródło:** `frontend/deployra_panel/routes/certs.py:41-54` (`create_cert`), `frontend/deployra_panel/services/certs.py:56-81` (`issue`), `frontend/deployra_panel/routes/proxy.py:415-439` (`save_site`).
- **Mechanizm błędu:**
  1. Formularz `POST /certs` (`routes/certs.py:41-54`) tworzy rekord w `certificates` i uruchamia `certs_svc.issue()`, ale **nie przypisuje `cert_id`** do żadnego istniejącego hosta w tabeli `sites`, który pasuje do domeny i ma `cert_id = NULL` lub wskazuje na wcześniejszy uszkodzony certyfikat.
  2. Jeśli użytkownik najpierw zapisał host w `/proxy/hosts/save` z opcją `Nowy certyfikat` (`cert="new"`), a wystawienie nie powiodło się, w `sites.cert_id` zostaje ID nieudanego certyfikatu (`status="error"`). Gdy następnie wystawi certyfikat na stronie **Certyfikaty** (`/certs`), nowy certyfikat dostaje nowe ID i status `valid`, ale host w `sites` nadal nie wskazuje na działający certyfikat.
  3. Funkcja `certs_svc.issue()` (`services/certs.py:56-81`) po udanym wystawieniu zapisuje w panelu `status="valid"`, ale **nie wywołuje `proxy_state.push(panel)`** — polega wyłącznie na tym, że bramka w `_cert_job()` (`gateway/deployra_gateway/app.py:147`) przeładowuje *swój dotychczasowy* zapisany `proxy_state`. Jeśli `site.cert_id` nie było ustawione w stanie na bramce (lub w konfiguracji wielobramkowej certyfikat ma trafić na bramkę docelową), `nginx_driver.render_site()` (`gateway/deployra_gateway/nginx_driver.py:353`) pomija cały blok `server { listen 443 ssl; }`.
  4. W efekcie na porcie `443` ruch wpada w `00-default.conf` (`nginx_driver.py:410-413`), gdzie `ssl_reject_handshake on;` zwraca `TLSV1_UNRECOGNIZED_NAME`, a strona działa wyłącznie po nieszyfrowanym `http://` (port `80`).
  5. Dodatkowo `frontend/deployra_panel/templates/proxy/sites.html:32` renderuje link `https://...` dla każdego hosta z niepustym `s.cert_id`, nawet jeśli certyfikat ma status `new`, `error` lub `missing`.

### Przyczyna 2: Tryb Let's Encrypt Staging jest ukryty w UI certyfikatów i „przykleja się” na stałe
- **Źródło:**
  - `gateway/deployra_gateway/certs.py:19, 45, 81-82, 143-145`
  - `gateway/deployra_gateway/app.py:523-542` (`renew_due`)
  - `frontend/deployra_panel/services/certs.py:23-37, 50-53, 84-103`
  - `frontend/deployra_panel/migrations.py:45-48`
  - `frontend/deployra_panel/templates/proxy/site_form.html:186-204`
- **Mechanizm błędu:**
  1. Gdy w ustawieniach ogólnych włączone jest `acme_staging` (`routes/settings.py:51`), `request_for()` (`services/certs.py:52`) wysyła `staging=True`, a `lego` uruchamia się z flagą `--server https://acme-staging-v02.api.letsencrypt.org/directory` (`gateway/deployra_gateway/certs.py:19, 81-82`).
  2. Certyfikaty ze środowiska Let's Encrypt Staging mają wystawcę zawierającego `(STAGING)` (np. `(STAGING) Artificial Apricot R3`), którego **nie ma w magazynach zaufania przeglądarek** — Chrome wyświetla natychmiast `NET::ERR_CERT_AUTHORITY_INVALID` („Twoje połączenie z tą witryną nie jest bezpieczne”).
  3. Bramka poprawnie odczytuje wystawcę w `read_info()` (`gateway/deployra_gateway/certs.py:45`), ale panel w `sync_from_gateway()` (`services/certs.py:84-103`) **całkowicie ignoruje `info["issuer"]`**, nie zapisuje go w bazie (`migrations.py:45-48`) i oznacza certyfikat stagingowy zielonym statusem `valid` (`Ważny`).
  4. `find_covering()` (`services/certs.py:23-37`) przy wdrażaniu aplikacji automatycznie wybiera pierwszy certyfikat ze statusem `valid` lub `expiring` — więc **ponownie używa niezaufanego certyfikatu stagingowego** nawet po wyłączeniu trybu staging w ustawieniach.
  5. Pętla automatycznego odnawiania na bramce (`renew_due` w `gateway/deployra_gateway/app.py:528`) odczytuje `CertRequest` z `ctx.state["certs"]` zapisanego w chwili wystawienia, więc zachowuje `staging=True` przy każdym kolejnym odnowieniu.
  6. Formularz hosta proxy (`templates/proxy/site_form.html:186-204`) nie ostrzega o włączonym `acme_staging` i pozwala wybrać dowolny certyfikat (w tym stagingowy, błędny lub wygasły).

### Przyczyna 3: Brak walidacji pokrycia domen (SAN) i stanu certyfikatu w formularzu hosta proxy
- **Źródło:** `frontend/deployra_panel/routes/proxy.py:415-424`, `frontend/deployra_panel/templates/proxy/site_form.html:190-194`, `gateway/deployra_gateway/nginx_driver.py:353-365`.
- **Mechanizm błędu:**
  1. Przy wyborze istniejącego certyfikatu w `POST /proxy/hosts/save` (`elif cert_choice.isdigit(): values["cert_id"] = int(cert_choice)`) panel nie sprawdza, czy certyfikat obejmuje wszystkie domeny hosta (z uwzględnieniem wildcarda `*.example.com` dokładnie jednego poziomu poddomeny) ani czy nie jest w stanie błędu/stagingu.
  2. Przy dopisywaniu nowej subdomeny do istniejącego hosta z przypisanym `cert_id`, `nginx` zaczyna serwować stary certyfikat dla nowej domeny, co w Chrome wywołuje `NET::ERR_CERT_COMMON_NAME_INVALID`.

### Przyczyna 4: Wgrywanie niepełnego łańcucha lub certyfikatu samopodpisanego (`PEM upload`)
- **Źródło:** `gateway/deployra_gateway/certs.py:61-76` (`install_upload`), `gateway/deployra_gateway/certs.py:32-48` (`read_info`).
- **Mechanizm błędu:**
  1. `install_upload()` weryfikuje wyłącznie zgodność klucza publicznego pierwszego certyfikatu (`chain[0]`) z kluczem prywatnym, nie raportując ani liczby certyfikatów w łańcuchu (`len(chain)`), ani tego, czy certyfikat jest samopodpisany (`issuer == subject`).
  2. Dla certyfikatów wystawianych przez `lego`, plik `<domain>.crt` zawiera domyślnie certyfikat końcowy oraz certyfikat pośredni (fullchain), natomiast wgrany ręcznie plik bez pośrednika powoduje błąd weryfikacji ścieżki certyfikacji w przeglądarkach.

### Przyczyna 5: Brak automatycznego wymuszenia HTTPS i niekompletny fallback po nieudanym wystawieniu
- **Źródło:** `frontend/deployra_panel/routes/proxy.py:151-153, 417-439`, `gateway/deployra_gateway/nginx_driver.py:334-352`.
- **Mechanizm błędu:**
  - Nowy lub edytowany host bez zaznaczonego `Wymuś HTTPS` (`ssl_forced=0`) pozostawia otwarty ruch na porcie `80` bez przekierowania `301 -> https://`. Przy nowoczesnych przeglądarkach z włączonym trybem *HTTPS-First* wejście bez jawnego `https://` lub po odrzuceniu handshake'u na `443` prowadzi wprost do komunikatu „Twoje połączenie z tą witryną nie jest bezpieczne”.

---

## 3. Plan naprawy (v2.2.1)

1. **Bramka (`gateway/deployra_gateway/certs.py`):**
   - Rozszerzyć `read_info()` o pola `staging` (`"(STAGING)" in issuer`), `self_signed` (`issuer == subject`) oraz `chain_length` (`len(chain)`).
   - W `run_lego()`: jeśli `not req.staging`, a poprzedni plik `.crt` na dysku był podpisany przez staging CA, upewnić się, że nie jest błędnie traktowany jako gotowy certyfikat produkcyjny bez ponownego wystawienia (`action = "run"`).
2. **Baza i synchronizacja w panelu (`frontend/deployra_panel/migrations.py`, `services/certs.py`):**
   - Migracja `v36`: dodać kolumnę `staging` (INT, domyślnie `0`) oraz `issuer` (TEXT) do tabeli `certificates`.
   - W `sync_from_gateway()` i `issue()` zapisywać `staging` i `issuer`.
   - W `find_covering()`: pomijać certyfikaty `staging = 1`, gdy `acme_staging` jest wyłączone (oraz nigdy nie zwracać `staging=1` jako produkcyjnego certyfikatu dla aplikacji bez trybu staging).
3. **Automatyczne podpinanie i synchronizacja z proxy (`routes/certs.py`, `services/certs.py`, `routes/proxy.py`):**
   - Wydzielić wspólną funkcję pomocniczą `covers_domains(cert_domains, domains)` w `services/certs.py`.
   - Po udanym wystawieniu certyfikatu w `certs_svc.issue()`:
     - Jeśli istnieją hosty (`sites`) z `ingress != 'cloudflare'` nieposiadające działającego certyfikatu (`cert_id IS NULL` lub powiązane z certyfikatem w stanie `error`/`missing`), których wszystkie domeny są objęte nowym certyfikatem, automatycznie przypisać im `cert_id` (oraz gdy `app_id` też nie ma certyfikatu — zaktualizować `apps.cert_id`).
     - Wywołać `await proxy_state.push(panel)`, żeby każda bramka otrzymała aktualny stan i przeładowała `nginx` blokiem `443 ssl`.
   - Jeśli `certs_svc.issue()` zakończy się błędem, nie zostawiać w `sites.html` linku `https://` dla hostów z niedziałającym certyfikatem (renderować `https://` tylko gdy certyfikat ma status `valid` lub `expiring`).
4. **Walidacja i ostrzeżenia w UI (`routes/proxy.py`, `templates/certs.html`, `templates/proxy/site_form.html`, `locales/`):**
   - W `certs.html`: wyraźna plakietka `Staging (niezaufany)` dla certyfikatów wystawionych przez CA stagingowe (oraz dla `self_signed` / niepełnego łańcucha).
   - W `site_form.html`: baner ostrzegawczy, gdy `acme_staging` jest włączone, oraz wyraźne oznaczenie statusu certyfikatów na liście rozwijanej (np. `[Staging]`, `[Błąd]`).
   - W `POST /proxy/hosts/save`: walidacja, czy ręcznie wybrany certyfikat obejmuje wszystkie wpisane domeny (jeśli wybrano istniejące ID certyfikatu, a ten nie pokrywa domen — czytelny błąd `400` zamiast cichego `ERR_CERT_COMMON_NAME_INVALID`).
5. **Poprawka kodowania tłumaczeń (`locales/pl.json`, `locales/en.json`):**
   - Usunąć UTF-8 BOM dodany w poprzednim wydaniu (który powodował `JSONDecodeError` przy starcie panelu).
