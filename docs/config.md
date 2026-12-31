# Configuration

*[Wersja polska](config.pl.md)*

You set almost everything in the panel. Environment variables are for things that must be known before the start: addresses, ports and folders. Put them
in `environment` of the compose file or in `deploy/.env`. [deploy/README.md](../deploy/README.md) tells you which file to choose.

Switches accept `1`, `true`, `yes`, `on` or `tak`. Any other value means “no”.

## Panel

| Variable | Default | What it does |
|---|---|---|
| `DEPLOYRA_BIND` | `127.0.0.1` | the address the panel listens on. `0.0.0.0` opens it to the network |
| `DEPLOYRA_PORT` | `8080` | the panel port |
| `DEPLOYRA_DATA` | `./data`, in the image `/var/lib/deployra-panel` | the data folder |
| `DEPLOYRA_DB` | SQLite in the data folder | the address of a MySQL or MariaDB database. Turns off changing the database in the panel |
| `DEPLOYRA_LANG` | from the browser | the default language: `pl` or `en` |
| `DEPLOYRA_SESSION_HOURS` | `24` | hours after which a sign-in expires |
| `DEPLOYRA_SECURE_COOKIES` | no | turn on when the panel is available only over HTTPS |
| `DEPLOYRA_TRUSTED_PROXIES` | `127.0.0.1,10.66.0.1` | proxies the panel trusts about a visitor's IP |
| `DEPLOYRA_SFTP_PORT` | `2022` | the port of the shared SFTP behind the gateway |
| `DEPLOYRA_PLUGINS_DIR` | `plugins` in the data folder | the plugin folder |
| `DEPLOYRA_UPDATE_REPO` | `PanS4ge/deployra` | where the panel learns about releases |
| `DEPLOYRA_UPDATE_CHECKS` | yes | checking for new Deployra versions |
| `DEPLOYRA_IMAGE_CHECKS` | yes | checking for new app images |
| `DEPLOYRA_VULN_CHECKS` | yes | vulnerability scans |
| `DEPLOYRA_LOCAL_NODE` | none | the address of a node on the same machine that the panel pairs by itself |
| `DEPLOYRA_LOCAL_NODE_NAME` | `dom` | the name of that node |

## Node

| Variable | Default | What it does |
|---|---|---|
| `DEPLOYRA_NAME` | the computer's name | the node's name in the panel |
| `DEPLOYRA_GATEWAY`, `DEPLOYRA_JOIN` | none | the gateway address and a one-time token. The panel gives you both |
| `DEPLOYRA_API_BIND` | the tunnel address, without a tunnel `0.0.0.0` | the address the node listens on |
| `DEPLOYRA_API_PORT` | `2750` | the node's port for the panel |
| `DEPLOYRA_PORT_POOL` | `20000-29999` | the ports Deployra picks free ones from for apps |
| `DEPLOYRA_RESTRICT_POOL` | yes | the port pool is reachable only through the tunnel, not from the internet |
| `DEPLOYRA_WG_IFACE` | `wg0` | the tunnel interface name. Change it when a gateway already runs on this machine |
| `DEPLOYRA_SFTP` | yes | the SFTP server for app files |
| `DEPLOYRA_SFTP_PORT`, `DEPLOYRA_SFTP_BIND` | `2222`, same as the API | the SFTP port and address |
| `DEPLOYRA_DATA` | `/var/lib/deployra` | the node's keys and state |
| `DEPLOYRA_SRV` | `/srv/deployra` | files of sites, stacks and builds |
| `DEPLOYRA_MAX_UPLOAD_MB` | `512` | the largest uploaded file |
| `DEPLOYRA_MAX_TRANSFER_MB` | `51200` | the largest bundle when an app moves to this node |
| `DEPLOYRA_LITE` | yes when the server has less than 512 MB of RAM | simpler measurements, without a chart of every CPU core |
| `DEPLOYRA_PROXMOX` | detected | looking for LXC containers on a Proxmox host |
| `DEPLOYRA_LANG` | `pl` | the language of the container's logs |

## Gateway

| Variable | Default | What it does |
|---|---|---|
| `DEPLOYRA_PUBLIC_HOST` | none, required | the server's public address or domain |
| `DEPLOYRA_WG_PORT` | `51820` | the WireGuard port (UDP) |
| `DEPLOYRA_BOOTSTRAP_PORT` | `51821` | the port for joining nodes (TCP) |
| `DEPLOYRA_WG_SUBNET` | `10.66.0.0/24` | addresses in the tunnel. Change it before you add the first node |
| `DEPLOYRA_ROLE` | none | `proxy` is a gateway without WireGuard |
| `DEPLOYRA_HUB`, `DEPLOYRA_JOIN` | none | edge gateway: the hub address and the token from the panel |
| `DEPLOYRA_ANALYTICS` | yes | counting visits from nginx logs |
| `DEPLOYRA_GEOIP` | yes | country and provider of IP addresses |
| `DEPLOYRA_IP_RETENTION_DAYS` | `7` | how many days to keep full IP addresses |
| `DEPLOYRA_BAN_FIREWALL` | yes | bans also in the firewall, not only in nginx |
| `DEPLOYRA_IPV6` | detected | listening on IPv6 |
| `DEPLOYRA_LANG` | `pl` | the language of logs and visitor pages |

## Compose and the updater

| Variable | Default | What it does |
|---|---|---|
| `DEPLOYRA_VERSION` | `latest` | pins the image version |
| `DEPLOYRA_IMAGES` | `ghcr.io/pans4ge/deployra` | the beginning of the image names. `deployra` means building from the repository |

## Ports

| Port | Where | Who connects |
|---|---|---|
| `80/tcp`, `443/tcp`, `443/udp` | gateway | everyone. UDP is for HTTP/3 |
| `51820/udp` | gateway | nodes and WireGuard clients |
| `51821/tcp` | gateway | nodes while joining, you can close it later |
| `8080/tcp` | panel | the gateway or a local network, not the internet |
| `2750/tcp` | node | only the panel |
| `2222/tcp` | node | people with an SFTP account |

## Where data lives

| Path | What is there |
|---|---|
| `/var/lib/deployra-panel` | the panel database, `secret.key`, plugins and local backups |
| `/var/lib/deployra` | the node's keys and state |
| `/srv/deployra/sites/<name>` | files of “from files” apps and static sites |
| `/srv/deployra/stacks/<name>` | stack files |
| `/var/lib/deployra-wg` | the gateway's keys and state |
| `/etc/deployra/certs` | certificates |

`secret.key` decrypts passwords and tokens in the panel database as well as app backups. They cannot be read without it. It is included in a full panel
backup.

## Rescue commands

The code for the first panel setup:

```bash
docker logs deployra-panel 2>&1 | grep -E "setup code|Kod konfiguracji"
```

The code for connecting the panel to the gateway:

```bash
docker logs deployra-wg 2>&1 | grep -E "Sync code|Kod synchronizacji"
```

A new pairing code for a node, when the panel lost the connection after a move or a reset. Then enter it in the node settings, under **Pair again**:

```bash
docker exec deployra-backend python -m deployra_backend reset-pairing
```

The same for the gateway. Enter the code in **Network → Connect to the gateway**:

```bash
docker exec deployra-wg python -m deployra_gateway reset-pairing
```
