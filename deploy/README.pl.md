# deploy/ — który plik do czego

[English](README.md) · **Polski**

## Potrzebujesz jednego pliku na serwer

Nie uruchamiasz wszystkich naraz. Znajdź wiersz, który pasuje do serwera:

| Ten serwer ma być… | Wklejasz w Portainerze | Z repozytorium (`docker compose -f deploy/…`) |
|---|---|---|
| **bramką i panelem** (VPS z publicznym IP, najczęstszy wybór) | `stacks/vps.yml` | `vps.compose.yml` |
| samą bramką | `stacks/gateway.yml` | `gateway.compose.yml` |
| samą bramką, bez WireGuarda | `stacks/gateway-pure.yml` | `gateway-pure.compose.yml` |
| **węzłem**, na którym działają aplikacje | `stacks/node.yml` | `node.compose.yml` |
| panelem i węzłem naraz, np. w domu | `stacks/panel-node.yml` | `panel-node.compose.yml` |
| samym panelem | — | `panel.compose.yml` |
| hostem Proxmox VE | — | `proxmox.compose.yml`, a bez Dockera na hoście `install-native.sh` |

**Czym się różnią obie kolumny?** Uruchamiają to samo. Plik ze `stacks/` jest samodzielny: zmieniasz w nim linie oznaczone `←` i wklejasz.
Plik z repozytorium bierze ustawienia z `deploy/.env`, umie budować ze źródeł i stawia obok panelu i bramki aktualizator, więc
aktualizujesz je jednym kliknięciem w panelu także na maszynie bez węzła. Nie mieszaj obu na jednym serwerze.

Węzła zwykle nie uruchamiasz z pliku: panel daje gotowe polecenie w **Węzły → Dodaj węzeł**.

`docker-compose.yml` **Twoich aplikacji** nie ma z tym katalogiem nic wspólnego. Wklejasz go w panelu: **Aplikacje → Wklej polecenie docker**.

Dwie bramki („widelec”): ruch publiczny na jednym VPS-ie (np. Oracle), WireGuard na drugim (np. mikr.us). Bramka brzegowa to ten sam
`gateway.compose.yml` z `DEPLOYRA_HUB` i `DEPLOYRA_JOIN` (polecenie daje panel: **Tunel → Bramka brzegowa**):

```
 Oracle:   gateway.compose.yml + DEPLOYRA_HUB=srv12.mikr.us:20123 DEPLOYRA_JOIN=…   (80/443, certyfikaty, statystyki)
 mikr.us:  gateway.compose.yml + DEPLOYRA_WG_PORT / DEPLOYRA_BOOTSTRAP_PORT        (hub WireGuard)
 Dom:      panel-node.compose.yml  albo  node.compose.yml
```

Panel w domu obok aplikacji, bramka sama na VPS-ie:

```
 VPS:   gateway.compose.yml
 Dom:   panel-node.compose.yml  = panel.compose.yml + node.compose.yml (parowane automatycznie)
```

## Pliki ze `stacks/`

Nie mają kontenerów aktualizatora: węzeł aktualizuje się sam z panelu, a panel i bramkę podmienia węzeł z tej samej maszyny. Gdy go tam
nie ma, zostaje **Pull and redeploy** w Portainerze (albo `docker compose pull && docker compose up -d`).

## Aktualizator (usługi `*-updater`)

Panel pokazuje baner „Dostępna aktualizacja”. Po kliknięciu „Aktualizuj” prosi o nią po kolei węzły, bramkę i na końcu siebie.

- **Węzeł** nie potrzebuje aktualizatora: backend i tak ma `docker.sock`, więc uruchamia na chwilę swoją kopię
  (`deployra-backend-update`), która pobiera nowy obraz, podmienia kontener (te same zmienne, wolumeny, sieć i etykiety
  stacka), czeka, aż nowa wersja wstanie, a jeśli nie wstanie — przywraca starą. Potem kopia znika.
  Działa też dla stacków z Portainera. Wersja przypięta w `.env` (`DEPLOYRA_VERSION`) nie jest przestawiana — zmień ją ręcznie.
- **Panel i bramka** nie mają dostępu do Dockera, więc obok nich stoi mały kontener `deployra-*-updater`
  (w spoczynku ~1 MB RAM, bez sieci, tylko z `docker.sock`).

## Zewnętrzny WireGuard (wg-easy, router w domu)

Gdy maszyny domowe są już w sieci innego serwera WireGuard (np. `10.8.0.0/24` za wg-easy na osobnym VPS-ie), bramka może
dołączyć tam jak zwykły klient: **Sieć → Zewnętrzny WireGuard**, wklej plik `.conf` klienta (w wg-easy: nowy klient → pobierz).
Hosty proxy kierujesz wtedy prosto na adresy `10.8.0.x` — bez Deployry na tych maszynach.

- Przez tunel idą tylko podane podsieci (domyślnie ta z `Address`). `AllowedIPs = 0.0.0.0/0` z wg-easy jest pomijane —
  inaczej cały ruch bramki szedłby przez cudzy serwer. `DNS` i `PostUp/PostDown` z pliku też są pomijane.
- Konfiguracja leży w danych bramki, więc tunel wstaje sam po restarcie i po „Pull and redeploy”.
- Interfejs postawiony wcześniej ręcznie pod tą samą nazwą (np. `wg1`) bramka przejmuje.
- Podsieć nie może być jednocześnie przypisana do peera Deployry — usuń ją najpierw z peera (albo martwego peera w całości).

## Obrazy

Domyślnie gotowe obrazy z GHCR (`linux/amd64` i `linux/arm64`), więc nic nie trzeba budować:

```
ghcr.io/pans4ge/deployra-panel     ghcr.io/pans4ge/deployra-wg
ghcr.io/pans4ge/deployra-backend   ghcr.io/pans4ge/deployra-updater
```

Zmienne w `deploy/.env` (obok plików compose):

| Zmienna | Domyślnie | Po co |
|---|---|---|
| `DEPLOYRA_PUBLIC_HOST` | — (wymagana dla bramki) | publiczny adres/IP VPS |
| `DEPLOYRA_IMAGES` | `ghcr.io/pans4ge/deployra` | prefiks obrazów; `deployra` = budowanie z repo (`up -d --build`, aktualizacja przez git) |
| `DEPLOYRA_VERSION` | `latest` | przypięcie wersji, np. `1.0.0` (aktualizator panelu i bramki przestawi pin sam) |
| `DEPLOYRA_NAME`, `DEPLOYRA_GATEWAY`, `DEPLOYRA_JOIN` | — | dołączanie węzła; gotowe wartości daje panel (Węzły → Dodaj węzeł) |
| `DEPLOYRA_UPDATE_REPO` | `PanS4ge/deployra` | skąd panel sprawdza wydania |
| `DEPLOYRA_LANG` | `pl` (panel: z przeglądarki) | język logów, stron dla odwiedzających i domyślny język panelu (`pl` / `en`) |
| `DEPLOYRA_HUB`, `DEPLOYRA_JOIN` | — | bramka brzegowa: adres huba WireGuard i token z panelu (Tunel → Bramka brzegowa) |
| `DEPLOYRA_WG_PORT`, `DEPLOYRA_BOOTSTRAP_PORT` | `51820`, `51821` | porty bramki (np. przydzielone przez mikr.us) |
| `DEPLOYRA_MAX_TRANSFER_MB` | `51200` | węzeł: największa paczka przyjmowana przy przenoszeniu aplikacji |
| `DEPLOYRA_PLUGINS_DIR` | `<DEPLOYRA_DATA>/plugins` | panel: katalog pluginów ([docs/plugins.pl.md](../docs/plugins.pl.md)) |
| `DEPLOYRA_GEOIP` | `on` | kraj i ISP adresów IP (bazy DB-IP Lite pobierane przez bramkę) |
| `DEPLOYRA_IP_RETENTION_DAYS` | `7` | ile dni bramka trzyma surowe adresy IP |
| `DEPLOYRA_BAN_FIREWALL` | `on` | bany także w ipset/iptables, nie tylko w nginx |
