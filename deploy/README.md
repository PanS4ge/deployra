# deploy/ — which file is for what

**English** · [Polski](README.pl.md)

## You need one file per server

You don't run them all. Find the row that matches the server:

| This server should be… | Paste into Portainer | From the repository (`docker compose -f deploy/…`) |
|---|---|---|
| **the gateway and the panel** (a VPS with a public IP, the most common choice) | `stacks/vps.yml` | `vps.compose.yml` |
| just the gateway | `stacks/gateway.yml` | `gateway.compose.yml` |
| just the gateway, without WireGuard | `stacks/gateway-pure.yml` | `gateway-pure.compose.yml` |
| **a node** that runs apps | `stacks/node.yml` | `node.compose.yml` |
| the panel and a node together, e.g. at home | `stacks/panel-node.yml` | `panel-node.compose.yml` |
| just the panel | — | `panel.compose.yml` |
| a Proxmox VE host | — | `proxmox.compose.yml`, or `install-native.sh` without Docker on the host |

**How do the two columns differ?** They run the same thing. A file from `stacks/` stands alone: change the lines marked `←` and paste it.
A file from the repository reads its settings from `deploy/.env`, can build from source, and starts an updater next to the panel and the
gateway, so you can update them with one click even on a machine without a node. Don't mix the two on one server.

You usually don't start a node from a file: the panel gives you a ready command under **Nodes → Add node**.

The `docker-compose.yml` of **your own apps** has nothing to do with this folder. Paste it in the panel: **Apps → Paste a docker command**.

Two gateways ("fork"): public traffic on one VPS (e.g. Oracle), WireGuard on another (e.g. mikr.us). The edge gateway is the same
`gateway.compose.yml` with `DEPLOYRA_HUB` and `DEPLOYRA_JOIN` (the panel gives you the command: **Tunnel → Edge gateway**):

```
 Oracle:   gateway.compose.yml + DEPLOYRA_HUB=srv12.mikr.us:20123 DEPLOYRA_JOIN=…   (80/443, certificates, statistics)
 mikr.us:  gateway.compose.yml + DEPLOYRA_WG_PORT / DEPLOYRA_BOOTSTRAP_PORT        (WireGuard hub)
 Home:     panel-node.compose.yml  or  node.compose.yml
```

Panel at home next to the apps, gateway alone on the VPS:

```
 VPS:    gateway.compose.yml
 Home:   panel-node.compose.yml  = panel.compose.yml + node.compose.yml (paired automatically)
```

## Files from `stacks/`

They have no updater containers: a node updates itself from the panel, and a node on the same machine replaces the panel and the gateway.
Without one there, use **Pull and redeploy** in Portainer (or `docker compose pull && docker compose up -d`).

## Updater (`*-updater` services)

The panel shows an “Update available” banner. After you click “Update” it asks the nodes, the gateway and finally itself to update.

- **A node** needs no updater: the backend has `docker.sock` anyway, so it briefly starts a copy of itself
  (`deployra-backend-update`) that pulls the new image, replaces the container (same variables, volumes, network and stack labels),
  waits for the new version to come up and restores the old one if it doesn't. Then the copy is gone.
  Works for Portainer stacks too. A version pinned in `.env` (`DEPLOYRA_VERSION`) isn't moved — change it by hand.
- **The panel and the gateway** get no access to Docker, so a small `deployra-*-updater` container sits next to them
  (~1 MB RAM when idle, no network, only `docker.sock`).

## External WireGuard (wg-easy, home router)

If your home machines already sit in another WireGuard server's network (e.g. `10.8.0.0/24` behind wg-easy on a separate VPS),
the gateway can join it as a regular client: **Network → External WireGuard**, paste the client's `.conf` file (in wg-easy: new
client → download). Proxy hosts can then point straight at `10.8.0.x` addresses — no Deployra needed on those machines.

- Only the listed subnets go through the tunnel (by default the one from `Address`). wg-easy's `AllowedIPs = 0.0.0.0/0` is
  dropped — otherwise all of the gateway's traffic would go through someone else's server. `DNS` and `PostUp/PostDown` are dropped too.
- The configuration lives in the gateway's data, so the tunnel comes back by itself after a restart and after “Pull and redeploy”.
- An interface brought up earlier by hand under the same name (e.g. `wg1`) is taken over.
- A subnet can't also be assigned to a Deployra peer — remove it from the peer first (or remove the dead peer altogether).

## Images

Ready-made images from GHCR by default (`linux/amd64` and `linux/arm64`), so there's nothing to build:

```
ghcr.io/pans4ge/deployra-panel     ghcr.io/pans4ge/deployra-wg
ghcr.io/pans4ge/deployra-backend   ghcr.io/pans4ge/deployra-updater
```

Variables in `deploy/.env` (next to the compose files):

| Variable | Default | Purpose |
|---|---|---|
| `DEPLOYRA_PUBLIC_HOST` | — (required for the gateway) | the VPS's public address/IP |
| `DEPLOYRA_IMAGES` | `ghcr.io/pans4ge/deployra` | image prefix; `deployra` = build from the repo (`up -d --build`, updates via git) |
| `DEPLOYRA_VERSION` | `latest` | pin a version, e.g. `1.0.0` (the panel's and gateway's updater moves the pin by itself) |
| `DEPLOYRA_NAME`, `DEPLOYRA_GATEWAY`, `DEPLOYRA_JOIN` | — | joining a node; the panel gives you the values (Nodes → Add node) |
| `DEPLOYRA_UPDATE_REPO` | `PanS4ge/deployra` | where the panel checks for releases |
| `DEPLOYRA_LANG` | `pl` (panel: from the browser) | language of logs, visitor pages and the panel default (`pl` / `en`) |
| `DEPLOYRA_HUB`, `DEPLOYRA_JOIN` | — | edge gateway: WireGuard hub address and the token from the panel (Tunnel → Edge gateway) |
| `DEPLOYRA_WG_PORT`, `DEPLOYRA_BOOTSTRAP_PORT` | `51820`, `51821` | gateway ports (e.g. the ones mikr.us assigns) |
| `DEPLOYRA_MAX_TRANSFER_MB` | `51200` | node: largest bundle accepted when an app moves here |
| `DEPLOYRA_PLUGINS_DIR` | `<DEPLOYRA_DATA>/plugins` | panel: plugin directory ([docs/plugins.md](../docs/plugins.md)) |
| `DEPLOYRA_GEOIP` | `on` | country and ISP of IP addresses (DB-IP Lite databases, downloaded by the gateway) |
| `DEPLOYRA_IP_RETENTION_DAYS` | `7` | how long the gateway keeps raw IP addresses |
| `DEPLOYRA_BAN_FIREWALL` | `on` | bans also in ipset/iptables, not only in nginx |
