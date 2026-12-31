# Konfiguracja

*[English version](config.md)*

Prawie wszystko ustawia się w panelu. Zmienne środowiskowe są dla rzeczy, które muszą być znane przed startem: adresów, portów i katalogów.
Wpisujesz je w `environment` pliku compose albo w `deploy/.env`. Który plik wybrać, mówi [deploy/README.pl.md](../deploy/README.pl.md).

Przełączniki przyjmują `1`, `true`, `yes`, `on` albo `tak`. Każda inna wartość znaczy „nie”.

## Panel

| Zmienna | Domyślnie | Co robi |
|---|---|---|
| `DEPLOYRA_BIND` | `127.0.0.1` | adres, na którym słucha panel. `0.0.0.0` wystawia go w sieci |
| `DEPLOYRA_PORT` | `8080` | port panelu |
| `DEPLOYRA_DATA` | `./data`, w obrazie `/var/lib/deployra-panel` | katalog danych |
| `DEPLOYRA_DB` | SQLite w katalogu danych | adres bazy MySQL albo MariaDB. Wyłącza zmianę bazy w panelu |
| `DEPLOYRA_LANG` | z przeglądarki | domyślny język: `pl` albo `en` |
| `DEPLOYRA_SESSION_HOURS` | `24` | po ilu godzinach wygasa logowanie |
| `DEPLOYRA_SECURE_COOKIES` | nie | włącz, gdy panel jest dostępny tylko przez HTTPS |
| `DEPLOYRA_TRUSTED_PROXIES` | `127.0.0.1,10.66.0.1` | adresy proxy, którym panel wierzy w sprawie IP odwiedzającego |
| `DEPLOYRA_SFTP_PORT` | `2022` | port wspólnego SFTP za bramką |
| `DEPLOYRA_PLUGINS_DIR` | `plugins` w katalogu danych | katalog pluginów |
| `DEPLOYRA_UPDATE_REPO` | `PanS4ge/deployra` | skąd panel bierze informacje o wydaniach |
| `DEPLOYRA_UPDATE_CHECKS` | tak | sprawdzanie nowych wersji Deployry |
| `DEPLOYRA_IMAGE_CHECKS` | tak | sprawdzanie nowych obrazów aplikacji |
| `DEPLOYRA_VULN_CHECKS` | tak | skanowanie podatności |
| `DEPLOYRA_LOCAL_NODE` | brak | adres węzła na tej samej maszynie, który panel sparuje sam |
| `DEPLOYRA_LOCAL_NODE_NAME` | `dom` | nazwa tego węzła |

## Węzeł

| Zmienna | Domyślnie | Co robi |
|---|---|---|
| `DEPLOYRA_NAME` | nazwa komputera | nazwa węzła w panelu |
| `DEPLOYRA_GATEWAY`, `DEPLOYRA_JOIN` | brak | adres bramki i jednorazowy token. Gotowe wartości daje panel |
| `DEPLOYRA_API_BIND` | adres w tunelu, bez tunelu `0.0.0.0` | adres, na którym słucha węzeł |
| `DEPLOYRA_API_PORT` | `2750` | port węzła dla panelu |
| `DEPLOYRA_PORT_POOL` | `20000-29999` | z jakich portów Deployra wybiera wolne dla aplikacji |
| `DEPLOYRA_RESTRICT_POOL` | tak | pula portów jest dostępna tylko przez tunel, a nie z internetu |
| `DEPLOYRA_WG_IFACE` | `wg0` | nazwa interfejsu tunelu. Zmień, gdy na tej maszynie jest już bramka |
| `DEPLOYRA_SFTP` | tak | serwer SFTP dla plików aplikacji |
| `DEPLOYRA_SFTP_PORT`, `DEPLOYRA_SFTP_BIND` | `2222`, jak API | port i adres SFTP |
| `DEPLOYRA_DATA` | `/var/lib/deployra` | klucze i stan węzła |
| `DEPLOYRA_SRV` | `/srv/deployra` | pliki stron, stacków i budowania |
| `DEPLOYRA_MAX_UPLOAD_MB` | `512` | największy wgrywany plik |
| `DEPLOYRA_MAX_TRANSFER_MB` | `51200` | największa paczka przy przenoszeniu aplikacji na ten węzeł |
| `DEPLOYRA_LITE` | tak, gdy serwer ma mniej niż 512 MB RAM | prostsze pomiary, bez wykresu każdego rdzenia procesora |
| `DEPLOYRA_PROXMOX` | wykrywane | szukanie kontenerów LXC na hoście Proxmox |
| `DEPLOYRA_LANG` | `pl` | język logów kontenera |

## Bramka

| Zmienna | Domyślnie | Co robi |
|---|---|---|
| `DEPLOYRA_PUBLIC_HOST` | brak, wymagana | publiczny adres albo domena serwera |
| `DEPLOYRA_WG_PORT` | `51820` | port WireGuarda (UDP) |
| `DEPLOYRA_BOOTSTRAP_PORT` | `51821` | port dołączania węzłów (TCP) |
| `DEPLOYRA_WG_SUBNET` | `10.66.0.0/24` | adresy w tunelu. Zmień przed dodaniem pierwszego węzła |
| `DEPLOYRA_ROLE` | brak | `proxy` to bramka bez WireGuarda |
| `DEPLOYRA_HUB`, `DEPLOYRA_JOIN` | brak | bramka brzegowa: adres huba i token z panelu |
| `DEPLOYRA_ANALYTICS` | tak | liczenie odwiedzin z logów nginx |
| `DEPLOYRA_GEOIP` | tak | kraj i operator adresów IP |
| `DEPLOYRA_IP_RETENTION_DAYS` | `7` | ile dni trzymać pełne adresy IP |
| `DEPLOYRA_BAN_FIREWALL` | tak | bany także w firewallu, nie tylko w nginx |
| `DEPLOYRA_IPV6` | wykrywane | nasłuch na IPv6 |
| `DEPLOYRA_LANG` | `pl` | język logów i stron dla odwiedzających |

## Compose i aktualizator

| Zmienna | Domyślnie | Co robi |
|---|---|---|
| `DEPLOYRA_VERSION` | `latest` | przypięcie wersji obrazów |
| `DEPLOYRA_IMAGES` | `ghcr.io/pans4ge/deployra` | początek nazwy obrazów. `deployra` znaczy budowanie z repozytorium |

## Porty

| Port | Gdzie | Kto ma się łączyć |
|---|---|---|
| `80/tcp`, `443/tcp`, `443/udp` | bramka | wszyscy. UDP jest dla HTTP/3 |
| `51820/udp` | bramka | węzły i klienci WireGuard |
| `51821/tcp` | bramka | węzły przy dołączaniu, potem można zamknąć |
| `8080/tcp` | panel | bramka albo sieć lokalna, nie internet |
| `2750/tcp` | węzeł | tylko panel |
| `2222/tcp` | węzeł | osoby z kontem SFTP |

## Gdzie leżą dane

| Ścieżka | Co tam jest |
|---|---|
| `/var/lib/deployra-panel` | baza panelu, `secret.key`, pluginy i lokalne kopie |
| `/var/lib/deployra` | klucze i stan węzła |
| `/srv/deployra/sites/<nazwa>` | pliki aplikacji „z plików” i stron statycznych |
| `/srv/deployra/stacks/<nazwa>` | pliki stacków |
| `/var/lib/deployra-wg` | klucze i stan bramki |
| `/etc/deployra/certs` | certyfikaty |

`secret.key` odszyfrowuje hasła i tokeny z bazy panelu oraz kopie aplikacji. Bez niego nie da się ich odczytać. Jest w pełnej kopii panelu.

## Polecenia ratunkowe

Kod do pierwszej konfiguracji panelu:

```bash
docker logs deployra-panel 2>&1 | grep -E "Kod konfiguracji|setup code"
```

Kod do połączenia panelu z bramką:

```bash
docker logs deployra-wg 2>&1 | grep -E "Kod synchronizacji|Sync code"
```

Nowy kod parowania węzła, gdy panel stracił z nim połączenie po przeniesieniu albo resecie. Wpisz go potem w ustawieniach węzła,
w karcie **Ponowne parowanie**:

```bash
docker exec deployra-backend python -m deployra_backend reset-pairing
```

To samo dla bramki. Kod wpisz w **Sieć → Połącz z bramką**:

```bash
docker exec deployra-wg python -m deployra_gateway reset-pairing
```
