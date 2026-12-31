# Deployra guide

*[Wersja polska](guide.pl.md)*

This guide explains what is what and how to do everyday things. Installation is covered by the [tutorial](tutorial.md), variables and files by
[configuration](config.md).

- [What is what](#what-is-what)
- [I want to… and where it is](#i-want-to-and-where-it-is)
- [Apps](#apps)
- [Compose stacks](#compose-stacks)
- [Projects](#projects)
- [Domains and HTTPS](#domains-and-https)
- [Who can open a site](#who-can-open-a-site)
- [Databases](#databases)
- [Backups](#backups)
- [Nodes](#nodes)
- [Users](#users)
- [Alerts, uptime and logs](#alerts-uptime-and-logs)
- [API, AI agents and plugins](#api-ai-agents-and-plugins)
- [Updates](#updates)
- [When something does not work](#when-something-does-not-work)

## What is what

| Name | What it is |
|---|---|
| **Panel** | the website where you click everything. It keeps the settings but does not run apps itself |
| **Node** | a server with Docker where the apps run. You can have many, also at home behind a router |
| **Gateway** | a server with a public address. It takes traffic from the internet, handles HTTPS and passes it to the nodes |
| **App** | one running thing: a site, a bot, an API, a game. It has its own domain, versions, logs, backups and alerts |
| **Stack** | a plain `docker-compose` file running on a node, without a domain from Deployra |
| **Project** | a folder for apps, stacks and databases that belong together |
| **Container** | what really runs in Docker. An app usually has one, a stack has several |
| **Proxy host** | a rule on the gateway: this domain leads to that target. An app with a domain gets one by itself |
| **Job** | longer work in the background, such as a deployment or a backup. The live log is in **Jobs** |

### App, stack or project?

| | App | Stack | Project |
|---|---|---|---|
| Runs something? | yes | yes | no, it only groups |
| Domain and HTTPS | set up by themselves | no, turn it into an app first | does not apply |
| How many containers | usually one, several with compose | as many as the file has | does not apply |
| Node | one | one | things can live on different nodes |
| After deleting | the app is gone, its data only if you tick that | the stack is gone | everything that was inside keeps running |

Example: an online shop is a site, a database and Redis. The site is an **app**, because it needs a domain. You create the database in
**Databases**. You put it all in a **project** called “Shop”, so one button stops everything and a friend gets access to all of its apps at once.

Projects are optional. With a few apps you may not need them at all.

### How traffic flows

```
visitor ──► gateway (domain, HTTPS) ──► node ──► app container
```

Sites come in by domain through the gateway, so they do not use up open ports of the node. Only things that cannot go through a proxy, such as
game servers, need an open port.

**The port in the container** and **the public port** are two different things:

- **the port the app listens on** is *inside* the container: 80 for nginx and Apache, 3000 for many Node.js programs;
- **the public port on the server** belongs to the node. Leave it empty and Deployra picks a free one. Enter it yourself only when your provider
  forwards specific ports.

## I want to… and where it is

| I want to… | Where |
|---|---|
| set up an app | **Apps → New app** |
| install a ready program or a game server | **Hangar** |
| paste a `docker run` command from a tutorial | **New app → Paste a docker command** |
| change variables, port, limit or domain | app → **Settings** |
| return to a version that worked | app → the **Versions** card |
| run an app only at certain hours | app → the **Working hours** card |
| move an app to another server | app → **Move to another server** |
| get inside the container | app → **Terminal** |
| expose a service that is not an app (e.g. a NAS) | **Proxy → Proxy hosts → Add** |
| lock a site with a password | **Proxy → Access lists** |
| create a database | **Databases** |
| choose where backups go | **Settings → Backup** |
| give someone access | **Settings → Users** |
| send someone a big file | **File sharing** |
| find anything | Ctrl+K |

## Apps

### Where an app comes from

| Source | When | What you need |
|---|---|---|
| **Docker image** | the program has a ready image | the image name and the port it listens on |
| **From files** | you have code in PHP, Python, Node.js, Go, Java… | a ZIP with the code. Without one you get a working example |
| **Git repository** | the code is on GitHub, GitLab, Gitea or Forgejo | the repository address. A Dockerfile is not required |
| **docker-compose** | the program has several services | the compose file. You pick the service that gets the domain |
| **Static site** | plain HTML, CSS and JS | a ZIP, or upload the files over SFTP |

The wizard asks for the source, the name and node, the details and the domain. After you click **Deploy** you see a live log. If you enter a domain,
Deployra sets up the gateway and the certificate, and with Cloudflare connected also the DNS record.

A bot or a script without a website needs no port or domain: leave the port empty or mark it as a background process.

Connect private repositories in **Settings → Git accounts** and private images in **Settings → Docker Registries**.

### Changing settings

You change variables, the image, port, volumes and limits in the app's **Settings**. If a change affects the container, the panel asks whether to
deploy it now or only save it. A saved change waits for the next deployment. Changing only the domain does not restart the app.

### Data that has to stay

A container is created from scratch on every deployment. Only what lies in a volume or in the data folder stays:

| Kind | Where to keep data |
|---|---|
| image, Git with a Dockerfile | in a volume, e.g. `blog-data:/var/lib/ghost/content` |
| from files, Git without a Dockerfile | in the `data/` folder next to the code |
| compose | in the volumes written in the file |

A volume is written as `name:/path/in/container`. With `/` at the start (`/mnt/photos:/photos`) you mount a folder from the node's disk. Ending it
with `:ro` makes it read-only for the container.

### Environment variables

Edit them as a form or as an `.env` file. By default a variable works in the running app. You can also pass it to the image build. Keep values that many
apps share in **Settings → Shared variables**.

### Versions and going back

Deployra remembers the last 15 deployed versions. **Return to this one** deploys the chosen version and pins it: new commits and images do not replace
it until you click **Return to the newest**. You can also bring back the settings and variables from that moment. Data in volumes does not go back,
that is what backups are for.

### When an app should run

| Feature | What for |
|---|---|
| **Working hours** | the app starts and stops at set hours, e.g. a game server from 14:00 to 23:00 |
| **Sleep** | a site stops when nobody visits it, and the first visit wakes it up |
| **Maintenance mode** | the app runs, but visitors see “we will be right back”. You turn it on in the proxy host |
| **Scheduled tasks** | a command run in the container on a cron schedule, e.g. `@daily` |
| **Zero downtime** | the new version starts next to the old one and takes over only once it works |

### Moving, cloning and a standby

| Feature | What it does |
|---|---|
| **Move to another server** | the same app, with its data and domain, continues on another node |
| **Clone** | creates a second, independent app with its own data. Handy for testing |
| **Standby node** | a stopped copy waits on another server and takes over the domain when the first one goes down. Only for apps without volumes and without compose |

### A small server

Building from a Dockerfile can take over a whole small server. In the node settings, in the **Building images** card, choose a stronger node. It builds
the image and the small one receives it ready. Both must have the same kind of CPU (amd64 or arm64).

Set a RAM limit for apps that can grow. Without one a single app can take the memory of all the others.

## Compose stacks

A stack is a `docker-compose` file running on a node: **Nodes → node → Stacks → New stack**. Paste a file or point to a Git repository. If the
repository has several compose files, you pick the right one from a list.

On the stack page you turn on profiles, restart single services, read the shared logs, return to one of the last 20 versions of the file, and set up
backups and image updates. If the services do not come up after a change, the previous version comes back.

**App or stack?** If something needs a domain, add it as a docker-compose app. Things without a website, such as a monitoring set in your home
network, are easier to keep as a stack. **Turn into a Deployra app** converts an existing stack without touching its volumes.

## Projects

1. **Projects → New project**: a name and a color.
2. **Add**: tick apps, stacks and databases. One thing can belong to only one project.
3. **Who has access**: choose an account and tick what it can do.

What you get:

- **Start, Restart and Stop all** works on the project's apps and stacks, even on different nodes;
- a person with access sees all apps of the project, including ones added later. Stacks and databases are visible to administrators only;
- an API token can be limited to one project.

You can also put an app into a project in its settings or right in the wizard.

## Domains and HTTPS

A domain works when its DNS record leads to the gateway. There are three ways:

- **Cloudflare**: enter a token in **Settings → DNS & Cloudflare** and the records are added for you;
- **a `*` record**: one `*.example.com` record with the gateway's address, and every new name works right away;
- **by hand**: you add an `A` record for each domain.

**Base domain for apps** (**Settings → General**) gives new apps the address `name.example.com`. Certificates come from Let's Encrypt and renew by
themselves.

No public address or open ports? Use **Cloudflare Tunnel** in **Settings → DNS & Cloudflare** and then choose it in the proxy host.

Tabs in **Proxy**:

| Tab | What for |
|---|---|
| **Proxy hosts** | a domain leads to an app, a port on a node or an address in a local network |
| **Not working** | sites whose target does not respond, with the reason |
| **Redirects** | one domain sends visitors to another |
| **404 hosts** | domains that should only show a 404 error |
| **Streams** | forwarding a TCP or UDP port for things that are not a website |
| **Access lists** | login and IP rules |

In a proxy host you can also set the allowed countries, a request limit per address and the largest upload size. When a site does not work, start with
**Diagnostics** in the same place. It checks DNS, the certificate and the way to the app, one by one.

## Who can open a site

An access list is a lock in front of a site. You create it in **Proxy → Access lists** and choose it in a proxy host. One list can guard many sites.

| Way | Who it is for |
|---|---|
| **Deployra login** | recommended: its own login page, 2FA, attempt limits |
| **Shared password** | one password for everyone, no accounts |
| **External accounts** | entry with a Google, GitHub or Discord account, or your own OpenID Connect server |
| **Browser prompt** | for programs that only know Basic Auth |
| **IP rules** | entry only from chosen addresses |

**Part of a site without login.** Enter addresses in **Addresses without protection**, one per line:

```
/public/link
/film/*
/api/*/preview
/**/*.css
```

`*` replaces one part of the address, at the end everything that follows, and `**` also goes through slashes.

**A program instead of a person.** Create a **permanent key** and send it in the `X-Deployra-Key` header, or add it to a link as `?dpl_key=…`.
Anyone who sees the link sees the key, so limit such a key to chosen addresses.

## Databases

**Databases** gathers the databases from your apps, from hosting and the ones created in the panel. **New database** sets up MySQL, MariaDB,
PostgreSQL or MongoDB on the chosen node and generates a password. You can turn on a daily backup right away.

A database is not visible from the internet by default. An app on the same node connects with the address shown in the panel. Access from outside the
node uses one of its ports, so turn it on only when you really need it.

The database browser shows tables, lets you change single values and runs queries.

## Backups

First set the storage in **Settings → Backup**: S3, R2, MinIO, SFTP, FTP or a disk. Preferably on a different server than the one you back up.

| What | Where to turn it on | What it contains |
|---|---|---|
| panel | **Settings → Backup** | accounts, apps, domains, settings. With a password it is full and encrypted |
| app files | app → **Data backups** | volumes and files |
| stack | stack → **Backups** | the compose file, variables, folder and volumes |
| database | **Settings → Backup → Database backups** | an SQL or MongoDB dump |

Three things that are easy to forget:

- **A full panel backup with a password matters most.** App backups are encrypted with the panel's key, so you cannot read them without it.
- **Keep the password of that backup outside the server.** Nobody can open the file without it.
- **Turn on the weekly backup check.** Deployra then tries to restore the backup aside and tells you when it fails.

**Recovering after a failure:** set up a new panel, choose **I have a full panel backup** on the first screen and upload the file. Then restore the app
data from the app pages.

## Nodes

**Nodes → Add node** gives you one command to paste on the server. First you choose the kind of server:

| Choice | When |
|---|---|
| **A regular server, VPS or home computer** | the easiest way: a tunnel to the gateway, no ports to open, works behind a router |
| **A server with a public IP address** | the panel connects directly, two open ports are enough |
| **A server without internet or a public IP** | connects through the gateway's WireGuard server and can get internet access through it |

**Your provider gives you only a few ports (e.g. mikr.us)?** In the node settings turn on **Node ingress (one port)** and enter one of them. All sites
on this server go through that one port, and the rest stays free, for example for games.

The node page has containers, stacks, images, volumes, networks and **Ports**, a list of what is taken and by what. Containers started outside Deployra
show up there too, and **Turn into a Deployra app** makes such a container an app without losing data.

The node cleans up old images and build cache by itself once a day. It never touches volumes.

## Users

You create accounts in **Settings → Users**. The **Access** field has three options:

| Access | Who it is for |
|---|---|
| **Whole panel** | administrators. You tick permissions, and give the ones marked as risky only to people you trust |
| **Assigned servers only** | someone who looks after chosen apps: starts them, reads logs, changes files. They see only **My servers** |
| **Sets up their own apps on selected nodes** | a friend you give some room on a server. You set the number of apps, RAM, CPU, disk and domains |

Friends' accounts cannot reach the host, and their apps can only see each other.

In **My account** everyone can turn on 2FA, add a passkey, link a Google, GitHub or Discord account and check their active sessions. Forgot your
password? With mail connected, use the link on the sign-in page. Without it another administrator sets a new one.

## Alerts, uptime and logs

**Settings → Alerts**: add a channel (Discord, Telegram, ntfy, Slack, e-mail…), click **Test**, and then choose channels for the rules. Good ones to
start with: node not responding, node disk, failed deployment, failed backups and an expiring certificate.

- **Uptime**: every app gets a monitor by itself. You can add any URL and make a public status page.
- **Logs** search all nodes at once, e.g. `app:blog level:error timeout`.
- **Vulnerabilities** show known holes in images and libraries. **Fix** redeploys the app with a patched image.
- **Traffic & security** shows suspicious addresses and lets you block them.
- **Audit log** tells who changed something and when.

Turn on phone notifications in **My account**. The panel needs a domain with HTTPS.

## API, AI agents and plugins

The **API** is for scripts and GitHub Actions. Create a token in **Settings → API**. Tick only what is needed and limit it to chosen apps or a project.

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" "https://panel.example.com/api/v1/apps/blog/deploy?wait=30"
```

All addresses are in the panel (**Settings → API → API documentation**) and in [api.md](api.md).

The **MCP server** (**Settings → MCP server**) lets programs such as Claude or Cursor operate Deployra. MCP tokens are separate from API tokens. An agent
can do as much as the account that created the token, so give it its own account with fewer permissions. The panel shows a ready configuration.

The **AI assistant** is a chat in the corner of the panel. It appears once you enter your own key in **Settings → AI assistant**.

**Plugins** add templates, pages, cards and languages. [plugins.md](plugins.md) explains how to write your own.

## Updates

**Deployra**: when there is a new version, the panel shows a banner. **Update** replaces the nodes, the gateway and finally the panel. If you do it by
hand, update the panel first and then the nodes. Before a bigger update download a full panel backup.

**Apps**: an arrow on the icon means a newer image. In **Settings → App updates** you choose whether Deployra only shows the arrow or updates by itself.
Every app can have its own setting. For databases it is better to keep just the arrow.

## When something does not work

Start with the log: **Jobs** show where a deployment stopped, and the app's **Logs** show what the program wrote.

| Symptom | What to check |
|---|---|
| The deployment succeeded but the site returns 502 | whether **the port the app listens on** is right and whether the program listens on `0.0.0.0`, not only on `127.0.0.1` |
| The domain does not respond at all | **Diagnostics** in the proxy host. Usually a DNS record is missing or port 80 or 443 is closed |
| There is no certificate | whether DNS leads to the gateway and port 80 is open |
| The app keeps restarting | the app's log. A common reason is a missing variable or a RAM limit that is too low |
| Data disappeared after a deployment | the data was in the container, not in a volume. See [Data that has to stay](#data-that-has-to-stay) |
| A new commit is not deployed | whether automatic deployment is on and the app is not pinned to an earlier version |
| The app stops by itself | whether it has working hours or sleep turned on |
| A port is taken | **Nodes → node → Ports** show by what. The easiest way is to leave the public port empty |
| A node does not respond | whether the server is up, and `docker logs deployra-backend` on it |
| A feature asks for a newer node | **Settings → Deployra updates** |

Every error ends with a line that has a code, such as `⌁ DPL-PORT`. The codes are explained in [errors.md](errors.md) (in Polish). When you report a
problem, paste that line and a few lines above it.
