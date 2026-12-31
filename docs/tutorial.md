# How to set up Deployra, step by step

*[Wersja polska](tutorial.pl.md)*

At the end you will have a gateway and a panel on a VPS, (optionally) a home server connected through a tunnel, your first app on your own domain with
HTTPS, and alerts on Discord or Telegram.

```
 Internet ──► VPS: Deployra-WG (nginx, certificates, WireGuard) + panel
                    │ WireGuard tunnel
                    ▼
              Home / second VPS: node (Docker with your apps)
```

## 0. What you need

- **A VPS with a public IP**: Linux (Debian/Ubuntu), from 512 MB of RAM (1 GB is more comfortable), Docker with the compose plugin.
- **A domain**, e.g. `example.com`. DNS in Cloudflare is the most convenient (Deployra adds the records itself), but any DNS works.
- (optional) **a server at home** or a second VPS with Docker, where the apps can run. Apps can also run on the VPS itself (step 6b).

## 1. DNS

At your registrar or in Cloudflare add `A` records with the VPS address:

| Name | Value | What for |
|---|---|---|
| `deploy.example.com` | VPS IP | the panel |
| `*.example.com` (optional) | VPS IP | every new app gets `name.example.com` right away |

Without the `*` record you add each app domain separately, or Deployra does it if you enter a Cloudflare token in step 5.
In Cloudflare leave the records **without the orange cloud** (DNS only) until the certificates are issued.

## 2. Docker and the firewall on the VPS

```bash
curl -fsSL https://get.docker.com | sh
```

Open the ports (an example for `ufw`):

```bash
ufw allow 22/tcp && ufw allow 80/tcp && ufw allow 443/tcp && ufw allow 443/udp && ufw allow 51820/udp && ufw allow 51821/tcp && ufw enable
```

`51820/udp` is WireGuard and `51821/tcp` is for joining nodes (you can close it once all of them have joined).
With some providers (Oracle, Hetzner Cloud, AWS) you also have to open the same ports in the provider's panel.

## 3. The gateway and the panel on the VPS

```bash
git clone https://github.com/PanS4ge/deployra.git && cd deployra
```

**Option A: ready images from GHCR** (recommended, nothing to build):

```bash
DEPLOYRA_PUBLIC_HOST=vps.example.com docker compose -f deploy/vps.compose.yml up -d
```

**Option B: building from the repository** (the newest code from `main`, the build takes a few minutes):

```bash
printf 'DEPLOYRA_PUBLIC_HOST=vps.example.com\nDEPLOYRA_IMAGES=deployra\n' > deploy/.env
docker compose -f deploy/vps.compose.yml up -d --build
```

Replace `vps.example.com` with the public address or IP of the VPS. Container logs are in Polish by default. Add `DEPLOYRA_LANG=en` to `deploy/.env`
to get them in English. Check that everything is up and get the gateway's sync code:

```bash
docker ps --format '{{.Names}}\t{{.Status}}'
docker logs deployra-wg 2>&1 | grep -E "Sync code|Kod synchronizacji"
```

## 4. The first sign-in

The panel listens only on `127.0.0.1:8080`, so at first go in through an SSH tunnel. On **your own computer**:

```bash
ssh -L 8080:127.0.0.1:8080 root@vps.example.com
```

Open <http://localhost:8080>. The setup wizard first asks for the **setup code** from the panel's logs
(`docker logs deployra-panel 2>&1 | grep -E "setup code|Kod konfiguracji"`), then for the administrator account (the e-mail and password you will sign in
with), the base domain for apps (`example.com`) and the panel domain (`deploy.example.com`).

Then **Network → Connect to the gateway**:

- address: `127.0.0.1:51821`,
- code: the one from `docker logs deployra-wg`,
- tick **“The panel runs on the same server as the gateway”**.

## 5. The panel on your own domain with HTTPS

1. **Settings → General**: the e-mail for Let's Encrypt.
2. (optional) **Settings → DNS & Cloudflare**: a Cloudflare API token with the *Zone → DNS → Edit* permission. From now on Deployra adds records for new
   domains itself.
3. **Proxy → Proxy hosts → Add**: domain `deploy.example.com`, target `127.0.0.1`, port `8080`, turn on HTTPS and forced HTTPS.

The panel is now at `https://deploy.example.com` and you no longer need the SSH tunnel.

## 6. A server for apps

### 6a. A home server or a second VPS (through the tunnel)

1. Install Docker on the server (`curl -fsSL https://get.docker.com | sh`).
2. In the panel: **Nodes → Add node → A regular server, VPS or home computer**. The panel shows a ready command with `DEPLOYRA_GATEWAY` and a one-time
   token `DEPLOYRA_JOIN`, for example:

   ```bash
   DEPLOYRA_GATEWAY=vps.example.com:51821 DEPLOYRA_JOIN=dplr1.… docker compose -f deploy/node.compose.yml up -d
   ```

   (the file `deploy/node.compose.yml` alone is enough, you can download it from the panel).
3. After a dozen seconds or so the node shows up in the panel as **paired**. A home server needs neither a public IP nor open ports.

Proxmox: use `deploy/proxmox.compose.yml` instead of `node.compose.yml` (or `sudo bash deploy/install-native.sh` when the host has no Docker).

### 6b. Apps on the VPS itself

On the VPS (in the `deployra` folder):

```bash
DEPLOYRA_NAME=vps DEPLOYRA_API_BIND=127.0.0.1 docker compose -f deploy/node.compose.yml up -d
docker logs deployra-backend 2>&1 | grep -E "Pairing code|Kod parowania"
```

In the panel: **Nodes → Add node → I already have a pairing code**: address `http://127.0.0.1:2750`, the code from the logs, address for the proxy
`127.0.0.1`.

## Variant: the panel and apps at home, only the gateway on the VPS

Instead of steps 3–6 you can put just the gateway on the VPS, and the panel with a node on one machine at home.
The VPS then needs only about 250 MB of RAM, and the panel, the apps and their data stay with you.

1. **VPS**: Docker, the firewall and the repository as in steps 2–3, and then:

   ```bash
   docker compose -f deploy/gateway.compose.yml up -d --build
   ```
   ```bash
   docker logs deployra-wg 2>&1 | grep -E "Sync code|Kod synchronizacji"
   ```

2. **Home server**: Docker and the repository (with `DEPLOYRA_IMAGES=deployra` in `deploy/.env`), then:

   ```bash
   DEPLOYRA_NAME=home docker compose -f deploy/panel-node.compose.yml up -d --build
   ```

3. Open `http://<home-server-address>:8080`, enter the setup code (`docker logs deployra-panel 2>&1 | grep -E "setup code|Kod konfiguracji"`), create the
   administrator account, and in **Network → Connect to the gateway** enter `vps.example.com:51821` and the code from step 1 (without ticking “the same
   server”). The node shows up in **Nodes** by itself, because the panel pairs it automatically.
4. The panel on a domain: **Proxy → Proxy hosts → Add** `deploy.example.com` → that node, port `8080`, HTTPS.

Traffic from the internet goes: domain → gateway on the VPS → WireGuard tunnel → apps at home. The home server needs neither a public IP nor open ports.
App ports are reachable only through the tunnel (and from the machine itself), and SFTP (`2222`) from the local network.

## Variant: two gateways, public traffic on one VPS and WireGuard on another

For example **Oracle** has public 80/443 and apps in the cloud, and **mikr.us** keeps the WireGuard that your home joins.
Traffic goes: internet → edge gateway (Oracle) → tunnel through the hub (mikr.us) → home. It is one network hop through the hub, without a second nginx
on the way, and the certificates, bans and statistics are on Oracle.

```
 Internet ─► Oracle: edge gateway ═════╗
                                       ║ WireGuard
             mikr.us: hub ◄════════════╝══════► home: node (or panel + node)
```

1. **mikr.us, the hub.** Check your assigned ports in the mikr.us panel (e.g. `20123` and `20124`) and use them instead of 51820/51821:

   ```bash
   printf 'DEPLOYRA_PUBLIC_HOST=srv12.mikr.us\nDEPLOYRA_WG_PORT=20124\nDEPLOYRA_BOOTSTRAP_PORT=20123\nDEPLOYRA_IMAGES=deployra\n' > deploy/.env
   ```
   ```bash
   docker compose -f deploy/gateway.compose.yml up -d --build
   ```

2. **The panel** (at home from `panel-node.compose.yml` or anywhere else): **Network → Connect to the gateway**: `srv12.mikr.us:20123` + the code from
   `docker logs deployra-wg` on mikr.us.
3. **Oracle, the edge gateway.** In the panel: **Network → Edge gateway** → enter the public address of Oracle → **Add**. The panel shows a command with
   `DEPLOYRA_HUB` and a one-time token `DEPLOYRA_JOIN`. Run it on Oracle in the repository folder (with `DEPLOYRA_IMAGES=deployra` in `deploy/.env` add
   `--build`). On Oracle open `80/tcp`, `443/tcp` and `443/udp` (HTTP/3). WireGuard UDP is not needed, because Oracle is the one connecting to mikr.us.
4. After a minute refresh the **Network** page: the panel pairs with the edge gateway itself and moves the proxy hosts and certificates to it, and the hub
   gets an empty state. Point your DNS records at **Oracle** (with a Cloudflare token the panel does it itself).

Apps in the cloud on Oracle: set up a node there through the tunnel (**Nodes → Add node → A regular server**, the command from the panel with
`DEPLOYRA_WG_IFACE=wg1` added, because the gateway uses `wg0`), or connect existing services with a proxy host to **Any address** `127.0.0.1:port`.
Once the edge gateway is on, proxy hosts with the address `127.0.0.1` point at the Oracle machine, not at the hub.

## 7. Your first app

**Apps → New app**:

1. **Source**, ready tiles:
   - *From files*: PHP + Apache, Python (script / Flask / FastAPI / Django), Node.js (script / Express / Next, Nuxt, Astro), Bun, Deno, Go, Rust, Ruby,
     Java (.jar), .NET, shell;
   - *From a template*: Uptime Kuma, Vaultwarden, Gitea, n8n, Grafana, File Browser, WordPress;
   - or a Docker image, docker-compose, a static site, a Git repository.
2. **Where**: the name and the node (free RAM is shown next to each node).
3. **Details**: with “From files” upload a ZIP with the code (without one you get a working example), check the port and the RAM limit.
4. **Domain**: e.g. `shop.example.com`, HTTPS, a record in Cloudflare.

**Deploy**: the live log shows the image download, dependency installation, the container start, the proxy host, the certificate and an HTTP test.
You can change the files later: a new ZIP on the app page (it deploys itself) or over SFTP (accounts in **Nodes → node → SFTP**).
Keep lasting data in the `data/` folder, which survives uploading a new version.

## 8. Alerts

**Settings → Alerts**:

1. Add a channel: Discord (the channel's webhook URL), Telegram (a bot token from @BotFather + chat ID), ntfy, Gotify, Pushover, e-mail (SMTP) or your own
   webhook. Click **Test**.
2. In **Rules** set the thresholds (e.g. node RAM 90% for 5 minutes, disk 90%) and tick the channels each rule should go to.
3. Do you want apps to leave an overloaded server by themselves? Turn on moving in the **Node: RAM** rule and “Move automatically” on the app page (only
   apps without volumes). You can move any app by hand: **App → Move to another server**.

## 9. Updates

When a new version is out, the panel shows a banner. **Update** replaces the nodes, the gateway and the panel, one after another.
With option B (building from the repository) the updater moves the repository to the new tag and builds the images itself.

## When something does not work

| Symptom | What to check |
|---|---|
| The panel does not respond | `docker logs deployra-panel` · whether the SSH tunnel works (`ssh -L 8080:127.0.0.1:8080 …`) |
| The gateway has no sync code | `docker logs deployra-wg` · whether you set `DEPLOYRA_PUBLIC_HOST` |
| A node does not join | ports `51821/tcp` and `51820/udp` open on the VPS (also in the provider's panel) · `docker logs deployra-backend` |
| The certificate is not issued | the domain's DNS record points at the VPS · port 80 is open · the Cloudflare cloud is off while it is being issued |
| A “from files” app does not start | the deployment log (dependency installation) · **App → Logs** · whether the port in the wizard matches the one the code listens on |
| No resource charts | the first points show up after a few minutes. An old node does not send them, so update it |

What next: the [guide](guide.md) explains what is what and how to do everyday things, and [configuration](config.md) describes the variables, ports and
folders.
