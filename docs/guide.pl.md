# Przewodnik po Deployrze

*[English version](guide.md)*

Ten przewodnik mówi, co jest czym i jak robić codzienne rzeczy. Instalację opisuje [samouczek](tutorial.pl.md), a zmienne i pliki
[konfiguracja](config.pl.md).

- [Co jest czym](#co-jest-czym)
- [Chcę… czyli gdzie to jest](#chcę-czyli-gdzie-to-jest)
- [Aplikacje](#aplikacje)
- [Stacki compose](#stacki-compose)
- [Projekty](#projekty)
- [Domeny i HTTPS](#domeny-i-https)
- [Kto może wejść na stronę](#kto-może-wejść-na-stronę)
- [Bazy danych](#bazy-danych)
- [Kopie zapasowe](#kopie-zapasowe)
- [Węzły](#węzły)
- [Użytkownicy](#użytkownicy)
- [Alerty, uptime i logi](#alerty-uptime-i-logi)
- [API, agenci AI i pluginy](#api-agenci-ai-i-pluginy)
- [Aktualizacje](#aktualizacje)
- [Gdy coś nie działa](#gdy-coś-nie-działa)

## Co jest czym

| Nazwa | Co to jest |
|---|---|
| **Panel** | strona, na której wszystko klikasz. Trzyma ustawienia, ale sam nie uruchamia aplikacji |
| **Węzeł** | serwer z Dockerem, na którym działają aplikacje. Może ich być wiele, także w domu za routerem |
| **Bramka** | serwer z publicznym adresem. Przyjmuje ruch z internetu, dba o HTTPS i podaje go do węzłów |
| **Aplikacja** | jedna działająca rzecz: strona, bot, API, gra. Ma swoją domenę, wersje, logi, kopie i alerty |
| **Stack** | zwykły plik `docker-compose` uruchomiony na węźle, bez domeny z Deployry |
| **Projekt** | folder na aplikacje, stacki i bazy, które należą do siebie |
| **Kontener** | to, co naprawdę działa w Dockerze. Aplikacja ma zwykle jeden, a stack kilka |
| **Host proxy** | reguła na bramce: ta domena prowadzi do tego celu. Aplikacja z domeną dostaje go sama |
| **Zadanie** | dłuższa praca w tle, np. wdrożenie albo kopia. Log na żywo jest w **Zadaniach** |

### Aplikacja, stack czy projekt?

| | Aplikacja | Stack | Projekt |
|---|---|---|---|
| Uruchamia coś? | tak | tak | nie, tylko grupuje |
| Domena i HTTPS | same się ustawiają | nie, najpierw zamień go na aplikację | nie dotyczy |
| Ile kontenerów | zwykle jeden, z compose kilka | ile jest w pliku | nie dotyczy |
| Węzeł | jeden | jeden | rzeczy mogą być na różnych węzłach |
| Po usunięciu | aplikacja znika, dane tylko jeśli to zaznaczysz | stack znika | wszystko, co było w środku, działa dalej |

Przykład: sklep internetowy to strona, baza danych i Redis. Strona jest **aplikacją**, bo potrzebuje domeny. Bazę zakładasz w **Banku
danych**. Całość wkładasz do **projektu** „Sklep”, żeby jednym przyciskiem ją zatrzymać i dać koledze dostęp do wszystkich aplikacji naraz.

Projekty nie są obowiązkowe. Przy kilku aplikacjach możesz ich w ogóle nie używać.

### Jak idzie ruch

```
odwiedzający ──► bramka (domena, HTTPS) ──► węzeł ──► kontener aplikacji
```

Strony wchodzą domeną przez bramkę, więc nie zajmują otwartych portów węzła. Otwarty port potrzebny jest tylko rzeczom, których nie
da się podać przez proxy, np. serwerom gier.

**Port w kontenerze** i **port publiczny** to dwie różne rzeczy:

- **port, na którym słucha aplikacja**, to port *w środku* kontenera: 80 dla nginx i Apache, 3000 dla wielu programów w Node.js;
- **port publiczny na serwerze** to port węzła. Zostaw go pustego, a Deployra wybierze wolny. Wpisz go sam tylko wtedy, gdy dostawca
  przekierowuje wybrane porty.

## Chcę… czyli gdzie to jest

| Chcę… | Gdzie |
|---|---|
| postawić aplikację | **Aplikacje → Nowa aplikacja** |
| zainstalować gotowy program albo serwer gry | **Hangar** |
| wkleić `docker run` z poradnika | **Nowa aplikacja → Wklej polecenie docker** |
| zmienić zmienne, port, limit albo domenę | aplikacja → **Ustawienia** |
| wrócić do wersji, która działała | aplikacja → karta **Wersje** |
| włączać aplikację tylko o wybranych porach | aplikacja → karta **Godziny pracy** |
| przenieść aplikację na inny serwer | aplikacja → **Przenieś na inny serwer** |
| wejść do środka kontenera | aplikacja → **Terminal** |
| wystawić usługę, która nie jest aplikacją (np. NAS) | **Proxy → Hosty proxy → Dodaj** |
| zamknąć stronę hasłem | **Proxy → Listy dostępu** |
| założyć bazę danych | **Bank danych** |
| ustawić, dokąd idą kopie | **Ustawienia → Kopia zapasowa** |
| dać komuś dostęp | **Ustawienia → Użytkownicy** |
| wysłać komuś duży plik | **Udostępnianie** |
| znaleźć cokolwiek | Ctrl+K |

## Aplikacje

### Skąd wziąć aplikację

| Źródło | Kiedy | Czego potrzebujesz |
|---|---|---|
| **Obraz Dockera** | program ma gotowy obraz | nazwy obrazu i portu, na którym słucha |
| **Z plików** | masz kod w PHP, Pythonie, Node.js, Go, Javie… | ZIP-a z kodem. Bez niego dostaniesz działający przykład |
| **Repozytorium Git** | kod jest na GitHubie, GitLabie, Gitei albo Forgejo | adresu repozytorium. Dockerfile nie jest wymagany |
| **docker-compose** | program składa się z kilku usług | pliku compose. Wskazujesz, która usługa ma dostać domenę |
| **Strona statyczna** | sam HTML, CSS i JS | ZIP-a albo wgrania plików przez SFTP |

Kreator pyta kolejno o źródło, nazwę i węzeł, szczegóły i domenę. Po kliknięciu **Wdróż** widzisz log na żywo. Gdy podasz domenę, Deployra
sama ustawi bramkę i certyfikat, a z podłączonym Cloudflare także rekord DNS.

Bot albo skrypt bez strony WWW nie potrzebuje portu ani domeny: zostaw port pusty albo zaznacz, że działa w tle.

Prywatne repozytoria podłącza się w **Ustawienia → Konta Git**, a prywatne obrazy w **Ustawienia → Rejestry Docker**.

### Zmiana ustawień

Zmienne, obraz, port, wolumeny i limity zmieniasz w **Ustawieniach** aplikacji. Jeśli zmiana dotyczy kontenera, panel zapyta, czy wdrożyć ją
od razu, czy tylko zapisać. Zapisana czeka na następne wdrożenie. Sama zmiana domeny nie restartuje aplikacji.

### Dane, które mają zostać

Kontener jest przy każdym wdrożeniu tworzony od nowa. Zostaje tylko to, co leży w wolumenie albo w katalogu danych:

| Rodzaj | Gdzie trzymać dane |
|---|---|
| obraz, Git z Dockerfile | w wolumenie, np. `dane-bloga:/var/lib/ghost/content` |
| z plików, Git bez Dockerfile | w folderze `data/` obok kodu |
| compose | w wolumenach zapisanych w pliku |

Zapis wolumenu to `nazwa:/ścieżka/w/kontenerze`. Z `/` na początku (`/mnt/zdjecia:/photos`) montujesz folder z dysku węzła. Końcówka `:ro`
daje kontenerowi tylko odczyt.

### Zmienne środowiskowe

Edytujesz je jak formularz albo jak plik `.env`. Domyślnie zmienna działa w uruchomionej aplikacji. Można ją też podać do budowania obrazu.
Te same wartości w wielu aplikacjach trzymaj w **Ustawienia → Zmienne współdzielone**.

### Wersje i powrót

Deployra pamięta 15 ostatnich wdrożonych wersji. **Wróć do tej** wdraża wybraną i przypina ją: nowe commity i obrazy nie nadpiszą jej, dopóki
nie klikniesz **Wróć do najnowszej**. Możesz też przywrócić ustawienia i zmienne z tamtej chwili. Dane w wolumenach się nie cofają, od
tego są kopie zapasowe.

### Kiedy aplikacja ma działać

| Funkcja | Do czego |
|---|---|
| **Godziny pracy** | aplikacja włącza się i wyłącza o ustalonych porach, np. serwer gry od 14:00 do 23:00 |
| **Usypianie** | strona zatrzymuje się, gdy nikt jej nie odwiedza, a pierwsze wejście ją budzi |
| **Przerwa techniczna** | aplikacja działa, ale odwiedzający widzą „zaraz wracamy”. Włączasz ją w hoście proxy |
| **Zadania** | polecenie wykonywane w kontenerze według harmonogramu cron, np. `@daily` |
| **Bez przestojów** | nowa wersja startuje obok starej i dopiero gdy działa, przejmuje ruch |

### Przenoszenie, klon i zapas

| Funkcja | Co robi |
|---|---|
| **Przenieś na inny serwer** | ta sama aplikacja, z danymi i domeną, działa dalej na innym węźle |
| **Klonuj** | powstaje druga, niezależna aplikacja z własnymi danymi. Przydaje się do testów |
| **Zapasowy węzeł** | zatrzymana kopia czeka na drugim serwerze i przejmuje domenę, gdy pierwszy padnie. Tylko dla aplikacji bez wolumenów i compose |

### Mały serwer

Budowanie z Dockerfile potrafi zająć cały mały serwer. W ustawieniach węzła, w karcie **Budowanie obrazów**, wskaż mocniejszy węzeł. On zbuduje
obraz, a mały dostanie gotowy. Oba muszą mieć ten sam rodzaj procesora (amd64 albo arm64).

Ustaw też limit RAM aplikacjom, które potrafią rosnąć. Bez limitu jedna aplikacja może zabrać pamięć wszystkim.

## Stacki compose

Stack to plik `docker-compose` uruchomiony na węźle: **Węzły → węzeł → Stacki → Nowy stack**. Wklejasz plik albo wskazujesz repozytorium Git.
Gdy w repozytorium jest kilka plików compose, wybierasz właściwy z listy.

Na stronie stacka włączasz profile, restartujesz pojedyncze usługi, oglądasz wspólne logi, wracasz do jednej z 20 ostatnich wersji pliku
i ustawiasz kopie oraz aktualizacje obrazów. Jeśli po zmianie usługi nie wstaną, wraca poprzednia wersja.

**Kiedy aplikacja, a kiedy stack?** Jeśli coś ma mieć domenę, dodaj to jako aplikację typu docker-compose. Rzeczy bez strony WWW, np. zestaw do
monitoringu w sieci domowej, wygodniej trzymać jako stack. Istniejący stack zmienisz w aplikację przyciskiem **Zamień na aplikację Deployry**,
bez ruszania wolumenów.

## Projekty

1. **Projekty → Nowy projekt**: nazwa i kolor.
2. **Dodaj**: zaznacz aplikacje, stacki i bazy. Jedna rzecz może być tylko w jednym projekcie.
3. **Kto ma dostęp**: wybierz konto i zaznacz, co może robić.

Co to daje:

- **Uruchom, Zrestartuj i Zatrzymaj wszystko** działa na aplikacje i stacki projektu, nawet z różnych węzłów;
- osoba z dostępem widzi wszystkie aplikacje projektu, także dodane później. Stacki i bazy widzi tylko administracja;
- token API można ograniczyć do jednego projektu.

Aplikację dodasz do projektu także w jej ustawieniach albo od razu w kreatorze.

## Domeny i HTTPS

Domena działa, gdy jej rekord DNS prowadzi do bramki. Są trzy sposoby:

- **Cloudflare**: wpisz token w **Ustawienia → DNS i Cloudflare**, a rekordy dodadzą się same;
- **rekord `*`**: jeden rekord `*.example.com` na adres bramki i każda nowa nazwa od razu działa;
- **ręcznie**: dodajesz rekord `A` dla każdej domeny.

**Domena bazowa aplikacji** (**Ustawienia → Ogólne**) sprawia, że nowe aplikacje same dostają adres `nazwa.example.com`. Certyfikaty wystawia
Let's Encrypt i odnawiają się same.

Nie masz publicznego adresu ani otwartych portów? Użyj **Cloudflare Tunnel** w **Ustawienia → DNS i Cloudflare**, a potem wybierz go w hoście
proxy.

Zakładki w **Proxy**:

| Zakładka | Do czego |
|---|---|
| **Hosty proxy** | domena prowadzi do aplikacji, portu na węźle albo adresu w sieci lokalnej |
| **Nie działają** | strony, których cel nie odpowiada, razem z przyczyną |
| **Przekierowania** | jedna domena przenosi na drugą |
| **Hosty 404** | domeny, które mają pokazywać tylko błąd 404 |
| **Streamy** | przekazywanie portu TCP albo UDP dla rzeczy, które nie są stroną |
| **Listy dostępu** | logowanie i reguły IP |

W hoście proxy ustawisz też kraje, z których wolno wchodzić, limit zapytań z jednego adresu i największy rozmiar wgrywanego pliku.
Gdy strona nie działa, zacznij od **Diagnostyki** w tym samym miejscu. Sprawdza po kolei DNS, certyfikat i drogę do aplikacji.

## Kto może wejść na stronę

Lista dostępu to zamek przed stroną. Tworzysz ją w **Proxy → Listy dostępu** i wybierasz w hoście proxy. Jedna lista może pilnować wielu stron.

| Sposób | Dla kogo |
|---|---|
| **Logowanie Deployra** | zalecane: własna strona logowania, 2FA, limity prób |
| **Wspólne hasło** | jedno hasło dla wszystkich, bez zakładania kont |
| **Zewnętrzne konta** | wejście kontem Google, GitHub, Discord albo własnym serwerem OpenID Connect |
| **Okienko przeglądarki** | dla programów, które znają tylko Basic Auth |
| **Reguły IP** | wejście tylko z wybranych adresów |

**Część strony bez logowania.** Wpisz adresy w polu **Adresy bez zabezpieczeń**, po jednym w linii:

```
/public/link
/film/*
/api/*/podglad
/**/*.css
```

`*` zastępuje jeden człon adresu, na końcu wszystko, co dalej, a `**` przechodzi też przez ukośniki.

**Program zamiast człowieka.** Utwórz **stały klucz** i wyślij go w nagłówku `X-Deployra-Key` albo dopisz do linku jako `?dpl_key=…`.
Klucz w linku zobaczy każdy, kto zobaczy link, więc ogranicz go wtedy do wybranych adresów.

## Bazy danych

**Bank danych** zbiera bazy z aplikacji, z hostingu i założone w panelu. **Nowa baza** stawia MySQL, MariaDB, PostgreSQL albo MongoDB na wybranym
węźle i losuje hasło. Od razu możesz włączyć codzienną kopię.

Baza jest domyślnie niewidoczna z internetu. Aplikacja na tym samym węźle łączy się z nią adresem, który pokazuje panel. Opcja dostępu spoza węzła
zajmuje jeden jego port, więc włączaj ją tylko, gdy naprawdę jej potrzebujesz.

W przeglądarce bazy oglądasz tabele, zmieniasz pojedyncze wartości i uruchamiasz zapytania.

## Kopie zapasowe

Najpierw ustaw magazyn w **Ustawienia → Kopia zapasowa**: S3, R2, MinIO, SFTP, FTP albo dysk. Najlepiej na innym serwerze niż ten, który
kopiujesz.

| Co kopiować | Gdzie to włączyć | Co zawiera |
|---|---|---|
| panel | **Ustawienia → Kopia zapasowa** | konta, aplikacje, domeny, ustawienia. Z hasłem jest pełna i zaszyfrowana |
| pliki aplikacji | aplikacja → **Kopie danych** | wolumeny i pliki |
| stack | stack → **Kopie** | plik compose, zmienne, katalog i wolumeny |
| baza danych | **Ustawienia → Kopia zapasowa → Kopie baz danych** | zrzut SQL albo MongoDB |

Trzy rzeczy, o których łatwo zapomnieć:

- **Pełna kopia panelu z hasłem jest najważniejsza.** Kopie aplikacji są zaszyfrowane kluczem panelu, więc bez niej ich nie odczytasz.
- **Hasło tej kopii trzymaj poza serwerem.** Nikt nie otworzy pliku bez niego.
- **Włącz cotygodniowe sprawdzanie kopii.** Deployra próbuje ją wtedy odtworzyć obok i daje znać, gdy się nie uda.

**Odtworzenie po awarii:** postaw nowy panel, na pierwszym ekranie wybierz **Mam pełną kopię panelu** i wgraj plik. Potem przywróć dane aplikacji
z ich kart.

## Węzły

**Węzły → Dodaj węzeł** daje jedno polecenie do wklejenia na serwerze. Najpierw wybierasz rodzaj serwera:

| Wybór | Kiedy |
|---|---|
| **Zwykły serwer, VPS albo komputer w domu** | najprostszy sposób: tunel do bramki, bez otwierania portów, działa za routerem |
| **Serwer z publicznym adresem IP** | panel łączy się wprost, wystarczą dwa otwarte porty |
| **Serwer bez internetu albo bez publicznego IP** | łączy się przez serwer WireGuard bramki i może dostać przez nią internet |

**Dostawca daje tylko kilka portów (np. mikr.us)?** W ustawieniach węzła włącz **Wejście węzła (jeden port)** i wpisz jeden z nich. Wszystkie strony
z tego serwera przejdą przez ten jeden port, a reszta zostanie np. na gry.

Na stronie węzła są kontenery, stacki, obrazy, wolumeny, sieci i **Porty**, czyli lista tego, co jest zajęte i przez co. Kontenery postawione poza
Deployrą też tam widać, a przycisk **Zamień na aplikację Deployry** robi z takiego kontenera aplikację bez utraty danych.

Stare obrazy i pamięć budowania węzeł sprząta sam raz na dobę. Wolumenów nie rusza.

## Użytkownicy

Konta zakładasz w **Ustawienia → Użytkownicy**. Pole **Dostęp** ma trzy możliwości:

| Dostęp | Dla kogo |
|---|---|
| **Cały panel** | administracja. Zaznaczasz uprawnienia, a te oznaczone jako ryzykowne dawaj tylko zaufanym osobom |
| **Tylko przypisane serwery** | ktoś ma obsługiwać wybrane aplikacje: włączać, czytać logi, zmieniać pliki. Widzi tylko **Moje serwery** |
| **Sam stawia swoje aplikacje na wybranych węzłach** | kolega, któremu dajesz miejsce na serwerze. Ustalasz liczbę aplikacji, RAM, CPU, dysk i domeny |

Konta kolegów nie dostaną się do hosta, a ich aplikacje widzą tylko siebie nawzajem.

W **Moim koncie** każdy włącza 2FA, dodaje klucz dostępu (passkey), łączy konto Google, GitHub lub Discord i sprawdza swoje aktywne sesje.
Nie pamiętasz hasła? Po podłączeniu poczty działa link na stronie logowania, a bez niej nowe hasło ustawi inny administrator.

## Alerty, uptime i logi

**Ustawienia → Alerty**: dodaj kanał (Discord, Telegram, ntfy, Slack, e-mail…), kliknij **Test**, a potem wybierz kanały przy regułach.
Na początek włącz te: węzeł nie odpowiada, dysk węzła, nieudane wdrożenie, nieudane kopie i wygasający certyfikat.

- **Uptime**: każda aplikacja dostaje monitor sama. Możesz dodać dowolny adres URL i zrobić publiczną stronę statusu.
- **Logi** przeszukują wszystkie węzły naraz, np. `app:blog level:error timeout`.
- **Podatności** pokazują znane dziury w obrazach i bibliotekach. **Napraw** wdraża aplikację z poprawionym obrazem.
- **Ruch i bezpieczeństwo** pokazuje podejrzane adresy i pozwala je zablokować.
- **Dziennik zdarzeń** mówi, kto i kiedy coś zmienił.

Powiadomienia na telefon włączysz w **Moim koncie**. Panel musi mieć domenę z HTTPS.

## API, agenci AI i pluginy

**API** jest dla skryptów i GitHub Actions. Token tworzysz w **Ustawienia → API**. Zaznacz tylko to, co potrzebne, i ogranicz go do wybranych aplikacji
albo projektu.

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" "https://panel.example.com/api/v1/apps/blog/deploy?wait=30"
```

Wszystkie adresy są w panelu (**Ustawienia → API → Dokumentacja API**) i w pliku [api.pl.md](api.pl.md).

**Serwer MCP** (**Ustawienia → Serwer MCP**) pozwala programom takim jak Claude albo Cursor obsługiwać Deployrę. Tokeny MCP są osobne od tokenów
API. Agent może tyle, ile konto, które utworzyło token, więc załóż mu osobne konto z mniejszymi uprawnieniami. Gotową konfigurację pokazuje panel.

**Asystent AI** to czat w rogu panelu. Pojawia się, gdy wpiszesz własny klucz w **Ustawienia → Asystent AI**.

**Pluginy** dodają szablony, strony, karty i języki. Jak napisać własny, mówi [plugins.pl.md](plugins.pl.md).

## Aktualizacje

**Deployra**: gdy jest nowa wersja, panel pokazuje baner. **Aktualizuj** podmienia węzły, bramkę i na końcu panel. Jeśli robisz to ręcznie, najpierw
zaktualizuj panel, a potem węzły. Przed większą aktualizacją pobierz pełną kopię panelu.

**Aplikacje**: strzałka na ikonie oznacza nowszy obraz. W **Ustawienia → Aktualizacje aplikacji** wybierasz, czy Deployra ma tylko pokazywać strzałkę,
czy aktualizować sama. Każda aplikacja może mieć własne ustawienie. Dla baz danych lepiej zostawić samą strzałkę.

## Gdy coś nie działa

Zacznij od logu: **Zadania** pokazują, na czym stanęło wdrożenie, a **Logi** aplikacji mówią, co napisał program.

| Objaw | Co sprawdzić |
|---|---|
| Wdrożenie się udało, ale strona daje 502 | czy **port, na którym słucha aplikacja**, jest dobry i czy program słucha na `0.0.0.0`, a nie tylko na `127.0.0.1` |
| Domena w ogóle nie odpowiada | **Diagnostyka** w hoście proxy. Zwykle brakuje rekordu DNS albo port 80 lub 443 jest zamknięty |
| Nie ma certyfikatu | czy DNS prowadzi do bramki i czy port 80 jest otwarty |
| Aplikacja restartuje się w kółko | log aplikacji. Częsty powód to brak zmiennej albo za mały limit RAM |
| Po wdrożeniu zniknęły dane | dane były w kontenerze, a nie w wolumenie. Zobacz [Dane, które mają zostać](#dane-które-mają-zostać) |
| Nowy commit się nie wdraża | czy włączone jest automatyczne wdrażanie i czy aplikacja nie jest przypięta do starszej wersji |
| Aplikacja sama się wyłącza | czy nie ma ustawionych godzin pracy albo usypiania |
| Port jest zajęty | **Węzły → węzeł → Porty** pokażą, przez co. Najprościej zostawić port publiczny pusty |
| Węzeł nie odpowiada | czy serwer działa, a na nim `docker logs deployra-backend` |
| Funkcja prosi o nowszy węzeł | **Ustawienia → Aktualizacje Deployry** |

Każdy błąd kończy się linią z kodem, np. `⌁ DPL-PORT`. Znaczenie kodów jest w [errors.md](errors.md). Zgłaszając problem, wklej tę linię i kilka
linii nad nią.
