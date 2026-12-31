# Deployra ✦

**English** · [Polski](README.pl.md)

**Coolify for LowEnd boxes.** One place to deploy: app → domain → DNS → certificate → tunnel to your home lab.
It replaces the *FTP page + Portainer + Nginx Proxy Manager (×2 with WireGuard)* combo and runs on 512 MB of RAM.

```
                      Internet (80/443 or Cloudflare Tunnel)
                                   │
 ┌──────────── VPS ────────────────▼──────────────────────────┐
 │ Deployra-WG   WireGuard hub 10.66.0.1 · nginx · lego · cloudflared │
 └──────┬──────────────────────────────┬──────────────────────┘
        │ WG tunnel                    │ WG tunnel
 ┌──────▼─────────────┐        ┌───────▼──────────────────────┐
 │ Deployra (panel)   │──wg──► │ Deployra Backend 10.66.0.N   │
 │ anywhere           │ HMAC   │ Docker, stacks, apps,        │
 └────────────────────┘        │ Git, SFTP, terminal, Proxmox │
                               └──────────────────────────────┘
```

Public traffic takes **a single hop**: `nginx on the gateway → wg0 → node → container` (instead of NPM → NPM-with-WG → host).

## Features

| Area | What you get |
|---|---|
| **Apps** | wizard: Docker image, **a pasted `docker run` command**, docker-compose, static site (ZIP + SFTP), Git repository (with or without a Dockerfile, a connected GitHub, Gitea, Forgejo or GitLab account, automatic deploys on changes and **pull request previews** under their own address) · domain, Cloudflare DNS record, Let's Encrypt and a test through the tunnel in one step · **history of 15 versions** with a one-click way back · optional **zero downtime** · build-time variables, `.env` editor, shared variables · scheduled tasks (cron) inside the container · **internet through WireGuard**: a switch on the app page sends the container's outgoing traffic through your `wg0.conf` or the gateway's WireGuard server, and if the tunnel drops, the app goes offline instead of showing the node's IP (not for compose stacks) · **sleeping apps**: a site with no visitors stops and frees its RAM, and the first visit wakes it up · **quick settings**: attach a JSON/YAML/TOML/`.env` file from the container and change chosen values from the app page · **one SFTP address for all nodes**: the gateway gives one port, the login picks the node, so clients need no WireGuard (password logins) |
| **Hangar (app catalog)** | one-click databases and **game servers** (Minecraft, Terraria, Valheim, Factorio, Palworld, Satisfactory, Counter-Strike 2, 7 Days to Die, Necesse, Enshrouded), plus a search over a thousand projects from [selfh.st](https://selfh.st/apps/): the panel finds the install command in the project's repository and fills in the wizard with it |
| **Docker** (instead of Portainer) | containers, live logs and stats, in-browser terminal, images, volumes, networks, compose stacks (**from a file or straight from a Git repository**, backups, automatic image updates, profiles, actions on single services, version history and **going back to the working version**, combined logs, file upload next to `compose.yaml`: Dockerfile, sources, configs, ZIP) · file manager (whole folders too: upload and download as ZIP; also in a container that crashed: browse, edit and upload files, then start it again) · **turn a container or a stack into a Deployra app** (from Portainer too) without touching its volumes · quick actions for databases and web servers (SQL dump, VACUUM, processes, `df -h`) |
| **Proxmox** | a backend on the Proxmox host shows **every LXC container running Docker** — no agent inside each CT |
| **Proxy** (instead of NPM) | proxy hosts, redirects, 404 hosts, your own 404 page for unknown domains (an HTML file served by the gateway), TCP/UDP streams, access lists, custom locations, raw `advanced` nginx with automatic rollback · HTTP/3 (QUIC) · **Deployra login** in front of any app · **step-by-step diagnostics** of a domain (DNS, certificate, route to the app, HTTPS from outside — each problem with a fix) and **self-healing HTTPS** (domains without a certificate get one automatically) · per-domain **country blocking**, **request limit** per address and **maintenance mode** with a “we'll be right back” page |
| **Import from NPM** | from `database.sqlite` (including access list passwords) or through the API; map old targets to nodes; move certificates or reissue them |
| **Tunnel** | WireGuard hub, join nodes with a token, LAN subnet routing (NAS, Home Assistant…), nodes can reach each other · several gateways, including plain nginx without WireGuard · nodes behind an **external WireGuard** (wg-easy) |
| **WireGuard server** (instead of wg-easy) | VPN clients for people and devices in the gateway: configs and QR codes, enable/disable, expiry dates, traffic, an alert when a chosen client drops · always on, brought back by itself if it goes down · runs on the gateway, no extra container |
| **Cloudflare** | per-host A/AAAA records (no wildcard needed), wildcard certificates (DNS-01), **Cloudflare Tunnel** (cloudflared — no public IP, no open ports) |
| **Visits** | unique and returning visitors per domain, Cloudflare-style charts — no cookies, no bots, counted on the gateway from nginx logs |
| **Vulnerabilities (CVE)** | scans the software in containers (PHP, Node, Python, nginx, databases… from image metadata) and app dependencies (composer.lock, package-lock.json, poetry.lock…) against OSV.dev, flags ones exploited in the wild (CISA KEV), alerts and a one-click fix (redeploy with a fresh image), hide the ones you don't care about — no API key |
| **App updates** | new builds of the same tag (`php:8.3-apache`, `ghost:5-alpine`) and newer versions of pinned tags (`grafana:11.2.0` → `11.3.0`) — an arrow on the app icon or automatic updates, chosen in settings and per app |
| **Traffic & security** | top IP addresses with country and ISP (DB-IP Lite), suspicious addresses (floods, scanners, vulnerability probes), bans in nginx and the firewall (ipset), optional auto-ban with an allowlist · **security checkup**: databases open to the world, accounts without 2FA, missing backups, sites without HTTPS |
| **Uptime** (à la Uptime Kuma) | monitors for apps, containers, nodes and URLs, 24 h / 7 d / 30 d uptime, notifications (panel, Discord, ntfy, Slack) · **public status page** of chosen services under its own link, no login |
| **Panel** | FastAPI + Jinja2 + htmx + Alpine (no build step), **seven themes** (light, dark ones and “follow the system”) chosen per account, users and permissions, SQLite or MySQL/MariaDB with **moving a running panel to your own MySQL** · **quick search** (Ctrl+K) · bottom bar and home screen icon on phones |
| **Sign-in** | password, **passkeys**: fingerprint, face, phone or USB key, **Google, GitHub, Discord or your own OpenID Connect server** (with your own app keys) · 2FA from an app or by e-mail · the same accounts can open sites behind Deployra login |
| **Mail** | connect a mailbox you already have (SMTP, optionally IMAP): activation links for new accounts, password reset, 2FA codes and account warnings; over IMAP the panel notices messages that bounced |
| **AI assistant** | a chat in the corner of the panel that can look things up and act through the same tools as the MCP server (never deletes) — Claude, ChatGPT, Gemini, OpenRouter, Mistral, Groq, DeepSeek, Grok, a local Ollama or any OpenAI-compatible API; hidden until you add a key (Settings → AI assistant) |
| **Languages** | Polish and English — every user picks their own with a button in the top bar, and it is saved with the account; a new language is a single JSON file |
| **Apps from files** | upload a ZIP (or use SFTP) and Deployra runs it: PHP + Apache, Python (script, Flask, FastAPI, Django), Node.js (script, Express, Next/Nuxt/Astro), Bun, Deno, Go, Rust, Ruby, Java (.jar), .NET, shell — dependencies installed automatically |
| **Resources & alerts** | each node's hardware (machine, CPU, RAM, disks, GPU) · CPU / RAM / disk history per node and per app, thresholds with duration, OOM and restart-loop detection · works where the provider has no RAM/CPU limits too (mikr.us and other LXC, OpenVZ, rootless Docker): the node detects it and skips only those limits · notifications to the panel, webhook, Discord, Slack, Telegram, ntfy, Gotify, Pushover or email — you pick the channels per rule · **if the panel itself goes down**, the gateway tells you |
| **Costs & traffic** | each node's traffic in its billing period with a forecast and an alert before the limit, payment dates with reminders and the monthly cost of all servers |
| **Working hours** | an app starts and stops by itself at the hours you pick, separately for days of the week, e.g. a game server only in the afternoon |
| **Building on another node** | a stronger server builds the image from a Dockerfile, and the small one receives it ready to run |
| **RAM sharing** | optional per node: Deployra watches usage and, without restarts, takes unused limits back from some apps and gives more to those that run short |
| **Accounts for friends** | an account with assigned servers only, or a **node account**: a friend uses the same wizard as you (Docker image, compose, static site, Git, PHP/Python/Node and other code from files, templates, `docker run`) on the nodes you choose; the number of apps, RAM, CPU and disk are each a limit or unlimited. Websites get a subdomain of a domain you allow or the friend's own domain: Deployra shows which DNS record to add, watches it and turns on HTTPS once it works. Sites go through the reverse proxy and databases stay internal, so the node's open ports are left for games. Their apps see only each other, and the administrator sees all of them with the owner's name |
| **Moving apps** | one click moves an app with its files, volumes and SFTP accounts to another node; the domain switches over, a failed move rolls back; optional automatic moves off a node that runs out of RAM |
| **Cloning apps** | a second, independent copy of an app on the same or another node, with or without its data: its own name, ports and volumes, the original stays as it is |
| **Standby node** | a stopped copy of the app waits on another server; when the main one stops responding, the domain switches to it on its own and later goes back. For apps without volumes and without compose |
| **Databases** | MySQL/MariaDB, PostgreSQL and MongoDB databases in one place: from your hosting plan, from apps and created in one click with a random login. Table viewer, row editing, one database for several apps. Each account sees only its own, the administrator sees all |
| **Phone notifications** | alerts as regular browser notifications, also when the panel is closed, with no extra app or account |
| **File sharing** | drop a file and get a download link on the domain you choose: with a password, a download limit and an end date. The file is stored on the node you pick and removed on its own |
| **Projects** | apps, stacks and databases that belong together in one place, even from different nodes: start and stop them all, give a person access to the whole project, or create an API token just for it |
| **API** | `/api/v1`: apps, variables, versions, working hours, backups, projects, stacks and proxy hosts. A token can do only what you tick and only for the apps or the project you choose · [documentation](docs/api.md), also in the panel, with examples, and an OpenAPI file · a ready GitHub Actions example · **metrics for Prometheus** and a ready Grafana dashboard |
| **Backups** | **the whole panel in one encrypted file** you can use to rebuild it on another server, data of apps and stacks, and **app databases** (PostgreSQL, MySQL/MariaDB, MongoDB) on a schedule to S3/R2/MinIO, SFTP, FTP or disk — with retention, download, restore and a **backup test** that checks they can really be restored |
| **Disk space** | the node removes old build cache and unused images that can be downloaded again; volumes, containers and the previous version of each app stay. Friends' accounts can have a disk limit |
| **Map** | a graph of the whole infrastructure: panel → gateways → nodes → LXC containers → apps → domains, with the state of each element |
| **Plugins** | app templates for the wizard (PostgreSQL, MariaDB, MySQL, Redis, MongoDB built in), language packs, Python code with its own pages, cards, scheduled work, webhooks and AI tools |
| **Updates** | the panel checks for releases, shows an “Update available” banner and on “Update” replaces nodes, every gateway and itself in the background (or does it on its own if you enable auto-update) · node services (ingress, static sites) get their images refreshed from the same table |

## Quick start

Step-by-step tutorial (DNS, firewall, first app, alerts): [docs/tutorial.md](docs/tutorial.md). What is what and how to do everyday things:
[docs/guide.md](docs/guide.md). All documentation: [docs/](docs/README.md).

Requirements: Linux with Docker and the compose plugin. Ready-made images (amd64 + arm64) live in GHCR — nothing to build.
Which file in `deploy/` is for what: [deploy/README.md](deploy/README.md).

Add `DEPLOYRA_LANG=en` (in `deploy/.env` or in front of the commands) to get English container logs and visitor pages.

### 1. VPS — gateway and panel

```bash
git clone https://github.com/PanS4ge/deployra.git && cd deployra
DEPLOYRA_LANG=en DEPLOYRA_PUBLIC_HOST=vps.example.com docker compose -f deploy/vps.compose.yml up -d
docker logs deployra-wg | grep "Sync code"
docker logs deployra-panel 2>&1 | grep "setup code"   # code for the first panel setup (/setup)
```

Open the panel (e.g. via `ssh -L 8080:127.0.0.1:8080 vps`), finish the setup, then on **Tunnel** enter `127.0.0.1:51821`, the code,
and tick “The panel runs on the same server as the gateway”. Expose the panel publicly by adding a proxy host `deploy.example.com → 127.0.0.1:8080`.

VPS firewall ports: `80/tcp`, `443/tcp`, `443/udp` (HTTP/3), `51820/udp`, `51821/tcp` (bootstrap — only needed while nodes join).

The panel can also live elsewhere (`deploy/panel.compose.yml`): it then sets up its own tunnel to the gateway. Panel and apps on one machine (e.g. at home)
with only the gateway on the VPS: `deploy/panel-node.compose.yml` — the panel pairs the node next to it automatically.

### 2. Node (e.g. a home server)

In the panel: **Nodes → Add node**. Choose how the panel should reach it and you get one command to paste on the server:

- **a server with a public address**: the panel connects directly. If the provider opens only some ports, list them: the first goes to
  the node, the second to all sites at once (ingress). With one port or none, choose one of the two ways below;
- **a server without a public IP**: through the gateway's WireGuard tunnel, e.g. a home server behind NAT;
- **a server in your VPN**: the WireGuard client is created together with the node, and the command saves its config and brings the tunnel
  up. The domain then leads to the Deployra gateway, and from there through the tunnel to the server. A server with no internet access
  also needs that tunnel as its way out.

From the repository, without clicking (the panel gives you the token):

```bash
DEPLOYRA_GATEWAY=vps.example.com:51821 DEPLOYRA_JOIN=dplr1.… docker compose -f deploy/node.compose.yml up -d
```

The node generates its own WireGuard key (the private key never leaves the machine), joins the gateway, and the panel finishes pairing.

### 3. Proxmox VE

- with Docker on the host: `docker compose -f deploy/proxmox.compose.yml up -d`
- without Docker on the host: `sudo bash deploy/install-native.sh` (a systemd service, only the Docker CLI for stacks)

The backend finds running CTs (`/proc/*/cgroup`), their Docker sockets (`/proc/<pid>/root/run/docker.sock`) and names (`/etc/pve/lxc/*.conf`).
The node page gets a **Host / CT 101 · nextcloud / …** switcher. Apps deployed into a CT are reachable at the container's IP —
add its subnet under the node's “LAN subnets” so the gateway can reach it.

**Without installing anything on Proxmox:** another node can manage it over SSH. Node settings → **Proxmox over SSH**: paste one command
in the Proxmox shell (it adds the node's key), enter the address and compare the host key fingerprint. The panel then shows LXC
containers and virtual machines, starts and stops them, opens a terminal and deploys apps to CTs that run Docker. The private key never leaves
the node. SSH carries management only: for websites the node must reach the CT's IP itself, so it fits a node in the same network as Proxmox,
connected through the tunnel and with the CT subnet in “LAN subnets”.

### 4. Node behind an external WireGuard (wg-easy)

When the server already runs its own WireGuard, use **Nodes → Add node → External WireGuard**: enter the node's address in that
network (e.g. `10.8.0.1`), the subnet and — if the node should share the network of the WireGuard container — its name (`wg-easy`).
The panel opens a page with a ready compose file (`network_mode: "container:wg-easy"` or the host network), checks that it can reach
the node API and that the gateway has a tunnel with a route to that network (**Tunnel → External WireGuard**: a wg-easy client for
the gateway), and finally pairs the node with the code from `docker logs deployra-backend`. You add the wg-easy clients yourself.

## Updates

Every 6 hours the panel checks for releases in `PanS4ge/deployra` (Settings → Updates, where you can also change the source). When a new
version appears it shows a banner: **Update / Later / Skip this version**. “Update” starts a background job: nodes first (in parallel),
then the gateway, the panel last — each step waits until the component is back on the new version. If anything fails, the panel stays put.

A node replaces itself: the backend briefly starts a copy of itself that pulls the new image, swaps the container, restores the old
one if the new version doesn't come up, and then disappears. A node that can't do this itself (it doesn't see its own container,
an old image) gets the **updater from the panel** mode in the components table: the panel starts the same updater container with
the new image on it through the container API (with `docker.sock` and the node's data volume) — it works on very old nodes too.
The panel and the gateway get no `docker.sock`, so since 1.3.0 **the
Deployra node on the same machine** swaps their container (the panel sends the request, the node recreates the container on the new
version, checks the healthcheck and rolls back on failure). A node older than 1.3.0 is updated first. A gateway on a machine without
a node and older installs still use the `*-updater` container; with neither, use “Pull and redeploy”. The components table shows how
each component will be updated, and for “none” — why. Modes:

- **GHCR images** (default): `docker compose pull` + `up -d`;
- **from source** (`DEPLOYRA_IMAGES=deployra` in `deploy/.env`): `git` fast-forwards the repository to the `vX.Y.Z` tag, then `build` + `up -d`;
- **Proxmox without Docker**: `install-native.sh --update` via `systemd-run`.

### Cutting a release

1. Bump `__version__` in `shared/`, `backend/`, `gateway/` and `frontend/` (`*/__init__.py`) and `version` in `shared/pyproject.toml`.
2. `git tag v1.1.0 && git push origin main v1.1.0`.

GitHub Actions ([.github/workflows/build.yml](.github/workflows/build.yml)) runs the tests, builds four images for `amd64` and `arm64`,
pushes them to `ghcr.io/pans4ge/deployra-*` (`1.1.0`, `1.1`, `latest`) and creates a release with notes. A regular push only runs tests;
build `:edge` images from `main` manually (Actions → Build → Run workflow).

If the repository is private, the panel can't see releases through the GitHub API — it then checks the tags of the public
`ghcr.io/pans4ge/deployra-panel` image. The GHCR packages must be public for a plain `docker pull` without logging in.

## Languages

The panel speaks Polish and English. Each user picks a language in the account menu (stored with the account); set the default in
Settings → General or with `DEPLOYRA_LANG` — otherwise the panel follows the browser. The gateway and nodes receive the user's language
with every request, so errors and deployment logs come back in English too. `DEPLOYRA_LANG` (pl / en) also sets the language of container
logs and visitor-facing pages (“unknown host”, the placeholder of a new site).

Code and templates only contain keys (`t("nodes.add")`); the texts live in language packs:

- `frontend/deployra_panel/locales/<lang>.json` — the panel,
- `shared/deployra_common/locales/<lang>.json` — the gateway, nodes and shared code (validation, pairing).

New language: copy both `en.json` files to e.g. `de.json` and translate the values — the panel adds it to the switcher by itself.
A language can also come as a [plugin](docs/plugins.md#languages). Missing keys fall back to English, then Polish. `frontend/tests/test_i18n.py` checks that the packs have the same keys and parameters, and that no page
rendered in English contains Polish letters.

## Traffic & security

The gateway counts requests per IP from the same nginx logs as the visit statistics. The **Traffic & security** page shows:

- **top IP addresses** (24 h / 7 days, per domain) with country and ISP — from the free DB-IP Lite databases the gateway downloads monthly
  (`DEPLOYRA_GEOIP=off` disables it);
- **suspicious addresses** from the last 5 minutes: request floods (over the threshold per minute), scanners (≥ 80% 4xx) and vulnerability
  probes (`/.env`, `/wp-login.php`, `/.git/` …);
- **bans** for an address or subnet, for 1 h, a day, 7 days or permanently. nginx shows an “Access blocked” page (403), which also works for
  traffic through Cloudflare; with `ipset` available the gateway also drops packets in the firewall (`DEPLOYRA_BAN_FIREWALL=off` disables it);
- **auto-ban** (off by default) for addresses above the threshold, with an allowlist of addresses that are never banned.

Raw IPs are kept for 7 days (`DEPLOYRA_IP_RETENTION_DAYS`) — an IP address is personal data.

## App updates

**Settings → App updates** decides what Deployra does with newer images (every 3–24 h or on **Check now**):

- **Off** — no checks;
- **Show an arrow** (default) — a green arrow in the corner of the app icon, a warning on the app page, an **Update** button and a
  notification from the **App updates** alert rule;
- **Update automatically** — new builds of the same tag are deployed automatically, one by one, in a single job; with “also patch
  versions” pinned tags move within X.Y too (`11.2.0` → `11.2.3`). Deployra never makes bigger version jumps on its own.

Every app can have its own mode (app settings or the table in settings) — e.g. automatic for websites, arrow only for databases.
In the table, selected apps are updated one by one (**Update selected**) or ignored — an ignored update comes back when a newer build or
version appears.

How it works: the node reports the digests of container images (apps from files report the language image their base image was built
from), and the panel asks the registry with a HEAD request for the tag's manifest — like Watchtower, so Docker Hub doesn't count it
against the pull limit. For a tag with an exact version it also reads the tag list and looks for newer versions of the same shape
(`29.0.7-apache` → `29.0.9-apache`, no pre-releases). Private registries use the credentials from **Settings → Registries**. An update is a
redeploy with a fresh image (in compose the exact `image:` line is replaced); apps from Git are built from a Dockerfile, so they are not
checked. `DEPLOYRA_IMAGE_CHECKS=off` turns checks off.

**Compose stacks** work the same way: an arrow on the list, an **Update** bar on the stack page and a separate mode for each. If services don't
come up after an update, the stack goes back to the previous images.

## Vulnerabilities (CVE)

The **Vulnerabilities** page lists known holes in what runs on your nodes — e.g. PHP2Shell (CVE-2026-109618, CVE-2026-109619) in PHP 5.4–8.5.
Every 6 hours (or on **Scan now**) the panel:

1. asks every node for a software inventory. The node runs nothing inside containers (stopped ones work too) — versions come from image
   metadata: the variables of official images (`PHP_VERSION`, `NODE_VERSION`, `PG_VERSION`, `MARIADB_VERSION`…, inherited ones too —
   WordPress and Nextcloud are built on the PHP image), the `org.opencontainers.image.version` label or an exact tag (`grafana/grafana:11.2.0`).
   For apps from files and from Git it also reads lock files: `composer.lock`, `package-lock.json`, `yarn.lock`, `requirements.txt` (`==`),
   `poetry.lock`, `uv.lock`, `Pipfile.lock`, `go.mod`, `Cargo.lock`, `Gemfile.lock`, plus what the install step actually put on disk
   (`vendor/composer/installed.json`, `node_modules/.package-lock.json`, the venv);
2. checks the versions in [OSV.dev](https://osv.dev) (software from images is the “Bitnami” ecosystem, dependencies are Packagist, npm, PyPI,
   Go, crates.io, RubyGems). No API key or account needed;
3. marks vulnerabilities from the [CISA KEV](https://www.cisa.gov/known-exploited-vulnerabilities-catalog) catalog (exploited in the wild),
   shows the severity (from the source database or the CVSS 3 vector) and the version where everything is patched.

Critical and exploited vulnerabilities show a bar at the top of the panel, the app gets a warning on its page, and the
**Known vulnerabilities (CVE)** alert rule notifies the channels you pick (severity threshold — in the settings on the Vulnerabilities page).

**Fix** redeploys the app with a freshly pulled image: image and compose apps `pull`, Git apps build with `--pull`, and apps from files
rebuild their runtime image (e.g. `php:8.3-apache` with extensions) — otherwise that base image stays at the version from the first deploy.
Then the panel scans again. If the fix is only in a newer branch (e.g. PHP 8.0 → 8.2), the scan looks in the registry for a tag with the
fix in the same variant (`php:8.0-apache` → `php:8.2-apache`, `8.0.30-apache` → `8.2.35-apache`) and shows it next to the finding — **Fix**
then switches the app's image, checks HTTP after the start (apps with a domain: status < 500) and goes back to the old image on failure.
After a successful switch the old image is removed (unless something else uses it), and so is an adopted container from outside Deployra
(after the test). Containers outside Deployra apps are yours to update (container page or stack). Deployra's own containers (panel,
node, gateway) show **Update Deployra** instead of **Fix** — a new release patches them. When part of the holes is only fixed in a newer
branch, the "Fixed in" column shows the current branch's fix first (e.g. Python 3.13.17 → 3.13.18, the rest in 3.15.0).

**Ignore** hides a package until a new vulnerability shows up for it. Several apps at once: select them and pick **Fix selected**
(one by one in a single job — a failed one doesn't stop the rest, one rescan at the end) or **Ignore selected**. A node that doesn't answer keeps its results unchanged (no inventory
is not a fix). `DEPLOYRA_VULN_CHECKS=off` turns off automatic scans (e.g. a panel without internet access).

Limits: the image's system packages (apt/apk, e.g. OpenSSL) are not scanned, and software without a version variable or a known tag
is not recognised.

## Access lists and login in front of an app

An access list has three login modes (plus IP allow/deny rules and “any condition is enough”):

| Mode | What users see | Protection |
|---|---|---|
| **No login** | IP rules only | — |
| **Deployra login** | a sign-in page on the app host (`/__deployra_auth/login`) | list accounts and/or panel accounts, optional 2FA (TOTP), attempt limits, account lockout, IP ban on the gateway, revocable sessions |
| **Browser prompt** | the classic nginx Basic Auth dialog | password only (no 2FA or limits) |

**List accounts** are created when editing the list: username + password (a button generates a strong one), optionally 2FA — the
panel shows the secret and the `otpauth://` link once, to hand over. The same accounts work in both modes (scrypt + apr1 hashes).

Deployra login runs entirely on the app host, so it needs no public panel domain and works through any chain (internet → edge
gateway → hub → node → WireGuard server). The gateway forwards `/__deployra_auth/…` to the panel through the tunnel with a gateway
token; without it the panel refuses the request, so passwords can only be guessed through the gateway and its limits:
- growing delay after 5 failures per account, a 15-minute lockout after 10 (alert “Access list account locked”),
- 20 failures per hour from one address = a one-hour ban on the gateway,
- `__Host-dpl_fs` cookie (HttpOnly, Secure, this host only); only a hash of the session token is stored; disabling an account,
  changing its password or the list mode ends its sessions immediately; “Sign everyone out” on the list,
- a JavaScript-free sign-in page with a strict CSP, a CSRF token and an `Origin` check.

The app receives an `X-Deployra-User` header (account username or panel account email); the header is always cleared from clients.
The app never sees the login cookie. Cloudflare does not keep pages behind the login, and the gateway cache is separate for each person.

**Addresses without protection** are entered on the list, one per line. The gateway passes them straight to the app, with no login
and no IP rules, so the site can be closed while a link to a video stays public:

| Entry | What it opens |
|---|---|
| `/public/link` | exactly this address |
| `/film/*` | everything under `/film/` |
| `/api/*/preview` | `*` in the middle stands for one segment |
| `/**/*.css` | `**` also crosses slashes |

Addresses the app could read differently than the gateway (`..`, `//`, `;`, encoded dots and slashes) always require the login.

**Permanent keys** are for programs and scripts on sites with the Deployra login. A key is created on the list, works until you
delete it, and can cover the whole site or only selected addresses:

```bash
curl -H 'X-Deployra-Key: dpl_key_…' https://app.example.com/api/list
```

It can also go into a link: `https://app.example.com/film.mp4?dpl_key=dpl_key_…`. The gateway cuts the key out before the request
reaches the app. Every visitor can see a key placed in a link or in page code, so limit it to selected addresses there.

Addresses without protection and keys need gateway 5.3.2.
A list's **shared password** lets people in without an account (the header is then `(passphrase)`); it can't be combined with required 2FA.
**Panel accounts can sign in too** (optionally only selected ones) keeps panel-account login, which needs the panel domain. Older
lists with Basic passwords move to accounts automatically when the panel starts.

## Proxy through a node (chain)

A proxy host can target an **address behind a node** (e.g. a service `10.8.0.2:3923` in the network of a WireGuard server running on
the node): internet → edge gateway → hub → node → WG server. When a host with **Through node** is saved, the panel adds the address's
subnet (/24 by default) in three places: the hub (peer AllowedIPs), the node (live NAT, no tunnel restart) and the edge gateway
(routes). NAT on the node doesn't assume an outgoing interface, so it also works for networks behind the WG server's `wg0` or a
Docker bridge. **Route test** in the host form checks each hop: panel → node (API), node → target (TCP, with the interface used),
gateway → target (HTTP as nginx sees it). **Config on gateways** shows what each gateway's nginx has on disk for the host, and saving
a host names the gateway that didn't accept the config.

The **Node's local network** target (e.g. `192.168.0.29:80`) also works on nodes without a tunnel: the gateway sends traffic to the
node and a small nginx there passes it on inside its own network. No routes or subnets; http only for now.

## WebSSH and terminal

The **container terminal** is in the app header (no detour through Files). It survives Cloudflare and nginx idle timeouts (ping every
25 s), reconnects on its own, has copy/paste (Ctrl+Shift+C/V, right click), font size, user and start directory. On the node a
terminal doesn't hold a pool thread, so several terminals at once don't choke the node.

**WebSSH** (button in the node header; greyed out without SSH details) — a shell on the node server. Node settings → SSH: address
(the tunnel address by default), username and password or a private key (encrypted, never sent back to the browser). The panel
connects over SSH directly, so it's end-to-end encrypted even for nodes without the tunnel. Host key: **Check host key** and accept
the fingerprint (compare with `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`); the key is verified before the password is sent and
a changed key aborts the connection. Opening a shell needs the **WebSSH** permission and re-confirming the password (and 2FA) every
15 min; sessions close after 30 min idle; start and end go to the audit log.

## Volume backups

The **Volume backups** card in an app: schedule (cron), how many to keep, optionally stop the app during the backup. The node packs
volumes, site files and the stack (as when moving), the panel encrypts the bundle (AES-256-GCM in chunks, key from the panel's
`secret.key` — truncation or changes are detected when reading) and sends it to backup storage (Settings → Backup: S3/R2, SFTP, FTP,
disk). **Restore** stops the app, loads the data and starts it. Without `secret.key` backups can't be read — it is part of the full panel
backup (below). Failed backups, scheduled tasks, expiring certificates and unreachable gateways have their own alerts.

Every **compose stack** has the same card (the **Backups** tab).

**Test backup** sends it to the node, unpacks it on the side, checks every file and removes it. The real data is not touched. It can run once a
week; a failed test sends an alert.

Backups won't choke a small server: they run with low CPU priority, one at a time per node, check free space before starting and stop when it
runs low. An app stopped for the backup starts again as soon as its data is packed.

## Full panel backup

**Settings → Backup → Full panel backup** makes one `.dpb` file encrypted with your password: accounts, apps, stacks, domains, settings, plugins
and `secret.key`. Chart history and the audit log are not included.

- On a new server: choose **I have a full panel backup** on the first screen and enter the code from the logs, the file and the password.
- On a running panel: the same page, **Restore**. The current state is saved next to it as `before-restore-*.dpb`.
- **Password for automatic backups** makes the copies sent to storage every 6/12/24 h full and encrypted too.

Nobody can open the file without the password, so keep it off the server. Local storage with the path `./backups` is part of the panel data; any
other path must be mounted into the panel container as a volume.

## HTTP/3

A proxy host with a certificate can turn on **HTTP/3** (QUIC): the gateway adds `listen 443 quic` and an `Alt-Svc` header, provided
its nginx has the `http_v3` module (official 1.25+ images). Open `443/udp` on the firewall; if UDP doesn't get through, browsers stay
on HTTP/2.

## Logs

**Logs** searches container logs on all nodes at once — no Elasticsearch and no extra RAM (read from Docker on demand).
Syntax: `error timeout` (all words), `"phrase"`, `/regex/`, `-word`, `app:`, `container:`, `node:`, `level:error|warn`;
range 15 min – 7 days, a hits-over-time chart, clicking a container narrows the results.

## Disk space

**Node → Images → Automatic disk cleanup** (on by default): once a day unnamed images and old build cache are removed, and when the
disk passes the chosen threshold (80%), also unused images that can be downloaded again. Volumes, containers, the previous version of
each app and images built outside Deployra stay.

Node accounts can have a **disk limit** for all their apps together. You get an alert from 90%, from 100% the account cannot add apps
or files, and from 120% its apps can be stopped.

## Map

**Map** draws the infrastructure as a graph (force-graph): panel, gateways, nodes, LXC containers, apps and domains, with the state
as the ring colour and traffic flowing along the links. Clicking opens the element; free, layered or radial layout, and element
types can be hidden.

## Apps from files

**Apps → New → From files** lists ready runtimes. Pick one, upload a ZIP (or skip it and get starter files), choose the node and domain.
The files land in `/srv/deployra/sites/<slug>` on the node (also reachable over SFTP), a one-off container installs dependencies
(`pip`, `npm`, `bundle`, `go build`, `cargo`…) and the app container starts from the official language image with the files mounted.

| Runtime | Starts with | Port |
|---|---|---|
| PHP + Apache | `index.php`, `.htaccess` (mod_rewrite, mysqli, pdo_mysql) | 80 |
| Python / Flask / FastAPI / Django | `python main.py` / `gunicorn app:app` / `uvicorn main:app` / `gunicorn project.wsgi` | — / 8000 |
| Node.js / Express / Next, Nuxt, Astro | `node index.js` / `npm start` / `npm run build` + `npm start` | — / 3000 |
| Bun · Deno · Go · Rust | `bun run index.ts` · `deno run main.ts` · `go build` · `cargo build` | 3000 · 8000 · 8080 · 8080 |
| Ruby · Java · .NET · shell | `rackup` · `java -jar *.jar` · `dotnet App.dll` · `sh run.sh` | 9292 · 8080 · 8080 · — |

No port = a background process (bot, worker, script) without a domain. The start and install commands can be overridden, and for Python, Flask,
FastAPI, Node.js, Bun, Ruby and shell you can just enter the **entry file** (e.g. `bot.py`).
`data/` (persistent data, e.g. SQLite) and `.deployra/` (caches) survive a new ZIP; a new ZIP redeploys the app (PHP picks changes up live).

## Apps from Git

**Settings → Git** connects a GitHub, Gitea, Forgejo or GitLab account with a token. The wizard then lets you pick the repository and
branch from a list, and Deployra sets up change notifications: a new commit on the branch deploys the app right away.

- **Without a Dockerfile**: the node detects the language from the files (PHP, Python, Node.js, Bun, Deno, Go, Rust, Ruby…) and runs
  the code in the same environment as “Apps from files”. If the repository has a `Dockerfile`, it is used. A deploy overwrites files
  uploaded by hand with the repository version, except for the `data/` directory.
- **Pull request previews**: each pull request gets its own copy of the app under its own address, refreshed on changes and removed
  when closed. Pull requests from forks are skipped, because they would run someone else's code.
- **Building on another node**: a Dockerfile build can take over a whole small server. In the node settings (**Building images**) or in a
  single app you pick a stronger server. It builds the image and the node with the app receives it ready to run. Both nodes need version
  6.0.0 and the same CPU type (amd64 or arm64). Apps of friends with a node account always build on their own node.

## Sleeping apps

A site nobody visits stops and frees its memory. The first visit wakes it up: the visitor sees that the app is asleep, and the page
opens on its own once it is up. In **Settings** you choose whether only selected apps sleep, all of them or none, and after how long;
the app page has its own switch. Bots, databases, games and static sites never sleep. The gateway must be version 5.2.0 or newer.

## Working hours

In the **Working hours** card on the app page you pick the days and hours when the app should run, e.g. a game server from 14:00 to 23:00.
Outside them it is stopped and uses no memory. If you start or stop it by hand, it stays that way until the next change in the plan.
Hours follow your time zone, and you get an alert when the app cannot be switched several times in a row.

## Projects

**Projects** gather apps, compose stacks and databases that belong together, even from different nodes. One button starts, restarts or
stops everything. You can give a person access to a project: they see all of its apps, including ones added later. Stacks and databases
are visible to administrators only. Deleting a project does not delete what was in it.

## Zero-downtime deploys

With **Zero downtime** on an app (image, Git, from files — with a published port) the node starts the new container next to the old
one on a free port and waits until it runs and — if you set a **health check path** (e.g. `/up`) — answers below 500. Only then does
the panel switch the gateway to the new port; the old container goes away after 10 s (in-flight connections finish). If the new
version doesn't come up, the old one keeps serving without a gap. Off by default: for a moment both containers mount the same volumes.

## Environment variables

Every app variable has a scope: **runtime** (default), **build** (`docker build` arguments — the Dockerfile needs an `ARG`) or
**both**. Variables can be edited as a form or as `.env` text (quotes, multi-line values, comments). **Settings → Shared variables**
holds named, encrypted variable sets attached to many apps; the app's own variables win over a set, and a changed set applies on
the next deploy.

## Scheduled tasks

The **Tasks** card on the app page runs a command inside the running container (`sh -c`) on a cron schedule (`*/15 * * * *`,
`@daily`…), with a timeout, the history of the last 50 runs (exit code, duration, output) and a “Run now” button. Creating and
running tasks needs the same permission as the container terminal.

## Database backups

**Settings → Backup → Database backups**: scheduled dumps of a database container (`pg_dump`, `mysqldump`, `mongodump`) to the same
storage as the panel backup (S3/R2/MinIO, SFTP, FTP, disk), keeping the last N copies. Each schedule shows its last result and the
stored files to download or **restore** into the container; a failed dump sends an alert.

A **backup test** loads the latest dump into a temporary container from the same image (no network, no volumes) and counts the tables.
The real database is not touched. The test can run regularly for a schedule, and a failed one sends an alert.

Dumps, restores and file downloads are streamed, so a large database does not fill the memory of the node or the panel.

## Databases and the database browser

**Tools → Databases** keeps MySQL/MariaDB, PostgreSQL and MongoDB databases in one place.

- **One-click new database**: you pick a node and a type, and Deployra starts the container, generates a random login, password and
  database name, and saves the credentials. MongoDB needs a CPU with AVX (on ARM: 8.2 or newer); the panel warns you if the node
  lacks it.
- **One database for several apps**: tick any number of apps on a connection, or pick a saved database on the app page. Deleting an
  app only unlinks it.
- **Browsing**: databases and tables (collections in MongoDB), data with sorting, search and paging, structure and a console (several
  statements at once, Ctrl+Enter). The MongoDB console takes `mongosh`-style commands but does not run JavaScript.
- **Editing** (MySQL/MariaDB and PostgreSQL): click a value to change it, add and delete rows. Changing and deleting need a primary
  key on the table. Views, system databases and binary data are read-only.

Where databases come from:

- **Local**: running database containers on nodes show up on their own; a database service in an app's stack (e.g. `db` in compose)
  is detected on the app page. The node connects to the container by its Docker network address (or a published port) and takes the
  login from the container's variables (`MYSQL_ROOT_PASSWORD`, `POSTGRES_USER`, `MONGO_INITDB_ROOT_USERNAME`…, `*_FILE` too).
- **Remote**: an external server (database type, host, port, user, password, optional SSL). The chosen node connects, usually the one
  running the app, so the database server must accept its IP. When the app's variables hold a connection (`DB_HOST`,
  `WORDPRESS_DB_*`, `DATABASE_URL`, `MONGODB_URI`…), the form is pre-filled and the panel reads the password from them.
  `mongodb+srv://` addresses are not supported.

Connection passwords are encrypted with the panel key. Permissions: **Browsing databases** (read) and **SQL queries and database
connections** (console, editing data, adding and editing connections). PostgreSQL, MongoDB and editing data need node version 5.2.0
or newer.

## File sharing

**Tools → File sharing**: pick a file and get a link. Whoever opens it downloads the file right away, without a panel account.

- **Domain**: the panel's address, a domain already in the proxy (the link is then `domain/_dl/…` and the site keeps working as before),
  or a new domain just for files. Deployra sets the new one up on the gateway and issues its certificate.
- **Node**: the file is stored on the server you pick and goes through the gateway, so it takes no port on the node.
- **Time and limit**: from an hour to 90 days or until you delete it, with any download limit. A link preview in a messenger does not count
  as a download, and an interrupted download can be resumed. When the link ends, the file is removed from the node on its own.
- **Password**: your own or a generated one.
- **Terminal**: `curl -fLOJ LINK` saves the file under its own name right away. Each link has a ready command to copy, with a place for the
  password.

Domains with an access list cannot be picked. The node must be version 5.2.3 or newer, and your account needs the proxy permission.

## Panel on your own MySQL

**Settings → Panel database**: enter an empty MySQL or MariaDB database, the panel checks the connection, copies all the data and only then
switches. If anything fails, it stays on SQLite. The same page can move it back. The address and password are kept encrypted in
`database.json` in the panel's volume. If that database is lost and the panel no longer starts, delete `database.json` and start the panel
again: it goes back to the SQLite file from the day of the move. The `DEPLOYRA_DB` variable takes precedence and disables this page.

## Standby node

Turn it on on the app page. The copy is refreshed after every deployment and at the interval you choose (once a day by default). The panel
switches the domain when the main node has not responded for the set number of minutes **and** the gateway cannot reach it either, so losing
only the link to the panel changes nothing. When the old node returns, its version is stopped and refreshed, and its previous files stay next
to it as `.bak-…`.

- Files changed since the last refresh will not be on the standby server if the main one goes down suddenly.
- The panel and the gateway must be running. If they live on the server that went down, nothing can switch the domain.
- Both nodes need version 5.1.0 or newer.

## Resources and alerts

Every minute the panel collects CPU, RAM and disk of each node and CPU/RAM of every app container: 48 hours at one-minute resolution,
30 days as hourly averages and peaks. Charts live on the node page (24 h / 7 d / 30 d) and on the app page.

**Settings → Alerts**:

- **channels**: panel, webhook (JSON, optional HMAC signature in `X-Deployra-Signature`), Discord, Slack, Telegram, ntfy, Gotify,
  Pushover, email (SMTP); every channel has a **Test** button;
- **rules**: node CPU / RAM / disk above a threshold for N minutes, node not responding, app RAM near its limit, app killed by OOM,
  restart loop, Docker not responding, container cut off from the network, VPN client offline (the bell next to a client), uptime monitor down, failed deployment, app moved, new version — each rule has its own threshold, duration and channels.

**If the panel itself goes down**: the panel sends the alerts, so it cannot report its own failure. In the same settings you can let the
gateway watch it: when the panel is silent for the chosen time, the gateway sends a notification, and another one when the panel is
back. The gateway receives the addresses and tokens of the chosen channels for this, so the option is off by default. It cannot send
email. If the gateway runs on the same server as the panel, also set an external watchdog address (e.g. healthchecks.io) that the
panel opens every minute.

**Nodes → Costs and traffic**: how much each server has transferred in the current period, a forecast to its end, a limit with an alert,
the payment date and amount with a reminder, and a “Paid” button that moves the date. Counting starts once the node is updated to 5.2.0.

Protection against overflow: the first deploy checks that the node has enough free RAM (the app's limit or 64 MB) and disk, and suggests
a node with more room. The wizard shows free RAM next to every node; runtimes come with a default memory limit.

A container that shares another container's network (a VPN with a torrent client, for example) loses it when that other one is
recreated. Deployra notices this and attaches it again by itself after a minute (at most three times a day; the switch is in
**Settings → Alerts**). The **Fix** button on the node page does the same on demand.

**Proxy → Not working** lists the sites whose target does not respond, grouped by the reason ("nas is offline in the VPN"), so you can
disable, archive or delete several at once.

## Minecraft

The **Minecraft** section manages servers running the **DeployraBridge** plugin (Paper/Spigot/Purpur 1.8.8–1.21): console with
macros, players (game mode, heal, OP, whitelist, kick, ban), **plugins** (disable until restart or permanently, enable),
`server.properties`, files and PlaceholderAPI.

- **Server on a node**: Apps → New → **Minecraft (Paper)** (`itzg/minecraft-server`, game port 25565). The plugin downloads from the
  panel and pairs itself.
- **External hosting**: Minecraft → Add external server, install the plugin, run `deployra pair <panel-url> <code>` in the console.
  Optional hosting FTP is used for files while the server is stopped.

The server opens no port: the plugin connects to the panel itself (long polling over HTTPS) and requests and responses are signed
with HMAC and replay protection. Details: `minecraft-plugin/README.md`.

Files without FTP and without an extra port: since DeployraBridge 1.2, files over 8 MB and whole folders go through the plugin in
4 MB chunks, in the background (progress in the job, SHA-256 check and file swap at the end); downloading large files works the same
way. An older plugin can be updated from the panel (**Files** or **Settings → Update plugin**): the new jar goes to `plugins/update/`
and loads on the next server restart. Renaming files needs DeployraBridge 1.3 (over FTP it always works).

File managers (containers and Minecraft): drop files and whole folders onto the list (drag & drop); the icon next to a file renames it.

## Moving apps between nodes

**App → Move to another server**: the old node stops the app and packs its files, Docker volumes, compose stack and SFTP accounts,
the panel carries the bundle to the new node, which unpacks it, and a normal deploy follows — the proxy host gets the new address;
the domain, DNS and certificate stay. If anything fails before the switch, the app starts again on the old node. The old copy is kept
unless you tick "delete the data". Host paths mounted into an app (e.g. `/mnt/media`) are not moved — the log lists them.

Automatic moves: enable them per app (only apps without volumes and without compose) and in the **Node: RAM** rule. When a node stays
above the threshold, the biggest such app moves to the node with the most free memory (at most one app per hour per node).

## Cloning apps

The **Clone** button on the app page makes a second, independent copy with the same settings, variables and secrets, but its own name,
ports, volumes and data folder. The data can be copied or skipped. The original can stop while it is being packed, so the copy is
consistent, and starts again right after. If something fails, nothing is left of the clone.

The clone does not get the original's domain, webhook, automatic Git deploys, scheduled tasks, backups or saved databases. If the app
uses a writable server folder, or a compose stack would touch the original's data, the panel refuses and says why. Copying data needs
node version 5.2.0 or newer.

## Compose stacks

**Node → Stacks** are plain docker-compose projects, without a domain (**Turn into a Deployra app** gives you one). A stack page has:

- **Git**: a stack can come from a repository. Deployra lists every compose file it finds there and you pick the right one. New commits deploy
  on their own (a webhook, or a check every 5 minutes), while `.env` and data stay on the node.
- **Backups**: the file, variables, stack folder and volumes, with a schedule, a test and restoring.
- **Updates**: an arrow when there is a newer image, a one-click update or an automatic one.
- **Profiles** (`profiles:` in the file): a switch for each. A service in a switched-off profile doesn't start and its container is removed. You can
  also start it once without turning the profile on. The choice is saved in `.env` as `COMPOSE_PROFILES`.
- **Services**: update, restart, stop, logs and terminal for each one. **Update** pulls the images and replaces the containers right away.
- **Start watching**: after a deployment Deployra checks that services don't crash, don't restart in a loop and that no healthcheck fails.
  If something is wrong, the job shows the last logs, and a stack that worked before goes back to its previous file, variables and images.
  Data in volumes and uploaded files are not reverted.
- **History**: the last 20 versions of the file and variables, with a note, a comparison and restoring.
- **Live preview** while editing: errors with the line number, variables without a value (passwords can be generated), a database open to the
  internet, services that won't come back after a server restart, and what is going to change.
- **Logs** of all services together, with a filter and a choice of services, plus copying a stack and removing it with its data.

This needs a node in version 5.3.2 or newer, and 6.0.0 for stacks from Git and their backups. On an older one you can edit, restart, stop and read logs.

## Adopting containers started outside Deployra

**Node → Containers → Adopt as an app** (or the button on the container page). Deployra reads `docker inspect`: image, command, port,
variables (without the image defaults), volumes and limits. The old container stops and stays as a copy `<name>-pre-deployra`, and an app
with the same image, data and host port takes its place — now with deployments, a domain, alerts and moving. If the new container
doesn't start, the old one comes back by itself. Containers of compose stacks are adopted as a stack (Node → Stacks).

An app registered without adopting (e.g. by a script, with just the image and port) whose container is exactly one container outside
Deployra is adopted automatically on its first deployment (**Fix** and **Update** too) — with the configuration taken from that container.
The port moves to the new container, and the old one is removed once the new one runs (and answers over HTTP if the app has a domain);
otherwise the old one comes back.

**In-place update**: on **Fix** and **Update**, such a container (and a compose stack container, e.g. from Portainer — always) is not adopted
but recreated on the new image: same name, ports, networks, volumes (anonymous ones too) and stack labels; variables, command and working
directory that came from the old image don't carry over. The old one waits as `<name>-pre-update` and comes back if the new one doesn't
start (or doesn't answer). Change the image in the stack file in Portainer too — otherwise redeploying the stack brings the old one back.

**Apps → Containers** lists every container on every node that is not an app (with a **Take over** button).

## Accounts with assigned servers (Pterodactyl-style)

**Settings → Users → edit → Access: Assigned servers only.** Such an account only sees **My servers** in the panel — every other address
is closed (not just hidden in the menu). Next to the user (servers icon) you assign apps or containers and pick permissions for each:
**power** (start / stop / restart / kill), **logs**, **console**, **files** (a full file manager — browse, edit, upload files and folders,
download, rename, delete — limited to that app's container; plus ZIP upload), **deploy** and **variables** (app env). Permissions are per
assigned server, so one server can have files and another only logs. The user sees RAM/CPU usage, status and address of their servers.

## Two gateways ("fork")

Public traffic can enter through another machine than the WireGuard hub — e.g. Oracle (80/443) + mikr.us (WireGuard). The edge
gateway joins the hub like a node (**Tunnel → Edge gateway**) and the panel moves proxy hosts, certificates, statistics and bans to it.
Step by step: [docs/tutorial.md](docs/tutorial.md).

## Plugins

**Settings → Plugins** lists the plugins, enables and disables them and installs new ones from a ZIP. A plugin is a directory with
`plugin.json` in `<DEPLOYRA_DATA>/plugins/` and can add:

- app templates to the wizard — the built-in *App catalog* brings Uptime Kuma, Vaultwarden, Gitea, n8n, Grafana, File Browser
  and WordPress + MariaDB, with `${RANDOM}` secrets generated on the spot;
- language packs, including new languages;
- Python code: pages with menu entries, cards on the dashboard and the app page, handlers for events (deployed, failed, alert, backup…),
  work every few minutes, addresses for other programs, AI tools and settings with a ready form.

Uploaded plugins start disabled, and code plugins can only be enabled by users with the risky settings permission — plugin code runs
with the panel's privileges. A new version of a plugin works right after the upload, without restarting the panel.

Reference: [docs/plugins.md](docs/plugins.md). Examples: [notes](examples/plugins/notes) (notes and reminders, shows everything a plugin can do;
also downloadable from the panel) and [events-log](examples/plugins/events-log) (an event log with a webhook).

## Moving off Portainer and NPM

1. Set up the gateway and a node (above). Your existing containers show up right away under **Containers**.
2. **Import from NPM**: upload `database.sqlite` (`docker cp npm:/data/database.sqlite .`), point out that the old address (e.g. `10.8.0.2`
   from the second NPM) is now the “home” node, and import.
3. Point your domains' DNS at the gateway IP (or tick DNS records / Cloudflare Tunnel). Certificates are issued after the import.
4. Once everything works — turn off the NPMs and Portainer. 🎉

## Sign-in and mail

Add **passkeys** in **My account**. They replace the password and the code. They only work on the panel domain with HTTPS where they were added.

**Google, GitHub, Discord, OpenID Connect**: in **Settings → Sign-in** enter the client ID and secret of your own OAuth2 app, and give the provider
the callback address shown by the panel. Link your account in **My account**. In an access list you can allow the same account to open a site
behind Deployra login.

**Mail** (**Settings → Mail**) uses a mailbox you already have; Deployra does not run a mail server. With SMTP connected, new accounts are activated
with a link, and password reset, 2FA codes by e-mail and warnings about account changes work. IMAP is optional: the panel uses it to notice
messages that came back undelivered.

## API

Create a token in **Settings → API**: tick what it can do and choose apps or a project. The **API documentation** card there lists every
address with its fields, examples and the address of your panel. The same text is in [docs/api.md](docs/api.md), and the description for
programs (OpenAPI) is at `/api/v1/openapi.json`.

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" "https://panel.example.com/api/v1/apps/blog/deploy?wait=30"
```

A token can never do more than its owner. A token for chosen apps or a project does not see the rest.

## Metrics for Prometheus and Grafana

`GET /api/v1/metrics` reports nodes, apps, monitors, backups and certificates. Create a token with only the **metrics** scope (**Settings → API**),
paste it into the Prometheus configuration from the **Prometheus + Grafana** tab and import the ready dashboard.

## Security

- **Sync** (the former “Diffie-Hellman”): X25519 + HKDF, messages sealed with an HMAC of a one-time code / token —
  keys can't be swapped without the code. The old DH on primes < 100 with XOR is gone.
- Every panel → gateway/node request is signed with HMAC-SHA256 (±60 s timestamp, nonce against replays); traffic goes through the WG tunnel.
- The node and gateway APIs only listen on the tunnel address; the app port pool is reachable only from `wg0` (`DOCKER-USER` rule).
- Passwords: scrypt (N=2^15, r=8, p=3 — OWASP-equivalent to N=2^17 at a quarter of the memory; older hashes upgraded at sign-in). Sessions:
  httponly cookie + CSRF token, a new session on every sign-in, active sessions with sign-out in **My account**; a tab opened before
  signing in again picks up the new CSRF token by itself. Panel pages are sent with `Cache-Control: no-store, private` so no CDN or
  proxy can keep someone's page. Forms with other people's or third-party credentials are hidden from password managers, so the
  browser never offers them as your panel login. Secrets are AES-GCM encrypted in the database.
- **2FA** (TOTP or a code by e-mail, plus 10 backup codes) and **passkeys** in **My account**; the administrator can require 2FA from everyone (Settings → Users).
- Persistent sign-in limits: 10 failures per 15 min per address, a growing delay per account (no lockout a stranger could trigger);
  the real client address also behind the edge gateway (gateway tunnel addresses are trusted proxies).
- **First setup** (`/setup`) needs a code from the panel logs — nobody can create the administrator on a fresh install or after a reset.
- Headers: `X-Frame-Options`, CSP `frame-ancestors`, `nosniff`, `Referrer-Policy`, HSTS over HTTPS.
- **Audit log** (Settings → Audit log): sign-ins (failed too), every change (method, path, status — no form bodies), WebSSH,
  terminal, access list sign-ins; filters and CSV export; alerts for sign-ins from a new address and failed sign-in spikes.
- Risky permissions (granted only by an account with “risky permissions”): terminal, raw nginx, tunnel, deletion, editing accounts,
  the database browser, **host access from containers** (system paths, `docker.sock`, host network, `privileged`, `cap_add` — compose
  too) and **WebSSH**. Nobody without full access can change an administrator account; changing your own password needs the current one.
- API tokens have a scope, expire and never grant more than the account; a new token is shown once.
- SSRF protection: notifications, URL monitors and remote databases can't reach cloud metadata services (169.254.169.254 etc.).
- The gateway trusts `X-Forwarded-Proto` only from trusted proxies; node signatures from before a restart (unknown nonces) are refused;
  the pairing lockout is per IP; the git token never appears on a command line.

## RAM usage

Everything runs on `python:3.13-alpine` with a single uvicorn worker; heavy libraries load lazily (e.g. asyncssh only with the first SFTP account).
Compose limits: panel 160 MB, backend 192 MB, Deployra-WG 128 MB, nginx 96 MB. Measured RSS in the Windows dev environment
(CPython 3.14, with DLL overhead): panel ~87 MB, backend ~70 MB (without SFTP; docker-py weighs the most), gateway ~72 MB.
An idle node in 6.0.0 uses less than half the CPU of 5.3.2.
Linux/musl usually comes in lower — check `docker stats` on your box. The updater is a `sleep` loop (~1 MB + a few MB of Docker overhead per container).

## Development

```bash
python -m venv .venv && .venv/Scripts/pip install -e shared fastapi uvicorn jinja2 python-multipart httpx cryptography docker psutil asyncssh pymysql loguru pyyaml websockets pytest
python scripts/dev_stack.py --reset --seed   # gateway + node (fake Docker) + panel on localhost, with sample data
```

Panel: http://127.0.0.1:8080 (`admin@deployra.local` / `kosmos-demo`). Works on Windows — no WireGuard, nginx or Docker needed.

Tests: `pytest shared/tests`, `cd backend && pytest tests`, `cd gateway && pytest tests`, `cd frontend && pytest tests`,
`bash updater/tests/test_updater.sh` (the updater with a fake Docker and a real git).

Layout: `shared/` (signatures, pairing, WireGuard, jobs, schemas, updates, i18n) · `backend/` (node) · `gateway/` (Deployra-WG) ·
`frontend/` (panel) · `updater/` (update sidecar) · `deploy/` (compose) · `docs/` ([documentation](docs/README.md), with sources behind the decisions in `docs/research/`).
The old NiceGUI code lives on in the git history.

## Known limitations

- Hosts behind the Cloudflare proxy (orange cloud, not the tunnel) count visitors by Cloudflare edge addresses.
- Stacks inside a Proxmox CT: compose files live on the host, so relative path mounts won't work — use named volumes.
- Zero-downtime deploys, Deployra login, HTTP/3 and database restores are covered by tests with a fake Docker and nginx — on first
  use watch the deploy log and run `nginx -t` on the gateway.
