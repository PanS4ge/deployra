# Deployra API

This file is generated from the code: `python scripts/api_docs.py`. The same documentation, with the address of your panel, is in Settings → API.

The API controls Deployra from scripts, GitHub Actions and your own programs. All addresses start with `/api/v1`. The machine-readable description (OpenAPI) is at `/api/v1/openapi.json`.

## Getting started

Create a token in Settings → API. Send it in the `Authorization: Bearer dpl_api_…` header.

```bash
export TOKEN=dpl_api_…
curl -H "Authorization: Bearer $TOKEN" https://panel.example.com/api/v1
```

- Answers and errors are JSON. An error always has an `error` field with a description.
- Longer things (deployment, backup, removal) return 202 and a job number at once. Check it at `url`, or add `?wait=30` to wait a moment.
- Code 200 for a job only means it has finished. Whether it worked is in `status`: `ok` or `error`.
- A token can never do more than its owner can at that moment.
- A token for chosen apps or a project cannot see the rest. It also cannot mount the disk of the node or a volume of another app.
- The API gives no SSH access to nodes.

## Token scopes

| Scope | Description |
|---|---|
| `read` (view) | List and state of apps, projects, stacks, nodes and proxy hosts. No passwords or variables |
| `deploy` (deploy) | Deploying, going back to an older version and updating a stack |
| `power` (start, stop, restart) | Start, stop and restart |
| `logs` (logs) | Logs of apps, stacks and jobs |
| `metrics` (metrics) | Metrics for Prometheus |
| `manage` (change settings) | Creating and changing apps, projects, stacks and working hours |
| `env` (variables and secrets) | Reading and changing variables, and reading compose files. These are usually passwords |
| `backup` (backups) | Listing, making and restoring backups |
| `proxy` (proxy hosts) | Creating and changing proxy hosts |
| `delete` (delete) | Deleting apps, projects, stacks and proxy hosts |

## Errors

Example: `{"error": "No such app"}`

| | |
|---|---|
| `400` | A wrong value in the data |
| `401` | No token, a wrong one or an expired one |
| `403` | The token or its owner lacks this right |
| `404` | No such thing, or this token cannot see it |
| `409` | Not possible now: another job is running, the node does not answer or something is taken |
| `422` | A required field is missing, has a wrong type or a misspelled name. `error` lists the fields |
| `502` | The node returned an error |
| `504` | The node did not answer in time |

## Token, jobs and metrics

### Check the token

`GET /api/v1`

Tells you what the token can do and which apps it covers. `apps: null` means all of them.

```bash
curl -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1
```

```json
{
  "token": "GitHub Actions",
  "scopes": [
    "deploy",
    "read"
  ],
  "apps": [
    "blog"
  ],
  "project": null
}
```

### Jobs

`GET /api/v1/jobs`

Jobs started with this token and the latest jobs of the apps it can see. Without logs.

| Field | Type | Description |
|---|---|---|
| `limit` | integer | How many jobs, 100 at most (default: `20`) |

```bash
curl -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/jobs
```

```json
{
  "jobs": [
    {
      "id": "3f9c2a7be1d04c58",
      "kind": "deploy",
      "title": "Deploy blog",
      "status": "ok",
      "done": true,
      "error": null,
      "created": 1798653851.2,
      "finished": 1798653874.9
    }
  ]
}
```

### Job status

`GET /api/v1/jobs/{job_id}`

`status` is `queued`, `running`, `ok` or `error`. The `log` field needs the `logs` scope.

| Field | Type | Description |
|---|---|---|
| `job_id` \* | string | Job number from the `job` field |
| `wait` | integer | How many seconds to wait for the job to finish, 50 at most |

```bash
curl -H "Authorization: Bearer $TOKEN" \
  "https://panel.example.com/api/v1/jobs/3f9c2a7be1d04c58?wait=30"
```

```json
{
  "id": "3f9c2a7be1d04c58",
  "kind": "deploy",
  "title": "Deploy blog",
  "status": "ok",
  "done": true,
  "error": null,
  "created": 1798653851.2,
  "finished": 1798653874.9,
  "log": [
    "…"
  ]
}
```

### Prometheus metrics

`GET /api/v1/metrics` · scope: `metrics`

Plain text in the Prometheus format. A ready Grafana dashboard is in Settings → API.

```bash
curl -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/metrics
```

```text
# TYPE deployra_app_running gauge
deployra_app_running{app="blog",node="node-1"} 1
```

## Apps

### List apps

`GET /api/v1/apps` · scope: `read`

| Field | Type | Description |
|---|---|---|
| `status` | string | Only apps in this state, e.g. `running` |
| `project` | string | Project name or number |

```bash
curl -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/apps
```

```json
{
  "apps": [
    {
      "id": 12,
      "slug": "blog",
      "name": "Blog",
      "kind": "image",
      "status": "running",
      "domains": [
        "blog.example.com"
      ],
      "node": "node-1",
      "project": "Shop",
      "last_deploy_at": "2026-12-30T18:04:11+00:00",
      "last_error": null,
      "last_job": "3f9c2a7be1d04c58"
    }
  ]
}
```

### An app and its settings

`GET /api/v1/apps/{app}` · scope: `read`

Only the names of variables are shown. The compose file needs the `env` scope, because it may hold passwords.

| Field | Type | Description |
|---|---|---|
| `app` \* | string | App `slug` or number |

```bash
curl -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/apps/blog
```

```json
{
  "id": 12,
  "slug": "blog",
  "name": "Blog",
  "kind": "image",
  "status": "running",
  "domains": [
    "blog.example.com"
  ],
  "node": "node-1",
  "project": "Shop",
  "last_deploy_at": "2026-12-30T18:04:11+00:00",
  "last_error": null,
  "last_job": "3f9c2a7be1d04c58",
  "config": {
    "image": "ghost:5-alpine",
    "runtime": null,
    "git": null,
    "container_port": 2368,
    "host_port": 20003,
    "volumes": [
      "blog-content:/var/lib/ghost/content"
    ],
    "memory_mb": 512,
    "cpus": null,
    "health_path": null,
    "zero_downtime": false,
    "https": true,
    "force_ssl": true,
    "env_keys": [
      "NODE_ENV"
    ],
    "pinned": false
  },
  "hours": null,
  "usage": {
    "cpu": 1.4,
    "mem": 73400320,
    "containers": 1
  }
}
```

### Create an app

`POST /api/v1/apps` · scope: `manage`

Saves the app and deploys it at once. With `dry_run=true` it only checks the data and shows the traffic path. A project token adds the app to its project. Add private repositories in the panel, because they need a Git account.

| Field | Type | Description |
|---|---|---|
| `dry_run` | boolean | Only check, save nothing |
| `wait` | integer | How many seconds to wait for the job to finish, 50 at most |
| `name` \* | string | Name, up to 60 characters |
| `kind` \* | "image" \| "runtime" \| "compose" \| "git" \| "static" | `image` is a Docker image, `runtime` files with a ready environment, `compose` a compose file, `git` a repository with a Dockerfile, `static` a static site |
| `node` \* | integer \| string | Node name or number |
| `slug` | string | Name used in addresses, made from `name` by default |
| `image` | string | Image, e.g. `nginx:1.27-alpine` |
| `command` | string | Command instead of the image default |
| `runtime` | string | Environment, e.g. `node-web`, `php`, `python-fastapi`. A wrong name returns the full list |
| `start_command` | string | Start command for `runtime` |
| `install_command` | string | Dependency install command for `runtime` |
| `compose` | string | The whole docker-compose.yml file |
| `expose_service` | string | Service from the compose file that the domain leads to |
| `git_url` | string | Repository address |
| `git_branch` | string | Branch, the default one if empty |
| `dockerfile` | string | Path to the Dockerfile in the repository |
| `build_context` | string | Folder in the repository to build from |
| `git_static_dir` | string | Folder with a ready static site in the repository |
| `container_port` | integer | Port the app listens on inside the container |
| `host_port` | integer | Fixed port on the node. Empty means a free port from the pool |
| `background` | boolean | Bot or background process: no port and no domain |
| `domains` | string[] | Domains |
| `env` | object | Variables: name and value |
| `volumes` | string[] | Volumes as `source:target` or `source:target:ro` |
| `memory_mb` | integer | Memory limit in MB |
| `cpus` | number | CPU limit, e.g. `0.5` |
| `health_path` | string | Health check path, e.g. `/health` |
| `zero_downtime` | boolean | Deploy without downtime |
| `https` | boolean | Issue a certificate and turn on HTTPS (default: `true`) |
| `force_ssl` | boolean | Redirect HTTP to HTTPS (default: `true`) |
| `dns` | boolean | Add a DNS record in Cloudflare |
| `project` | integer \| string | Project: name or number |
| `deploy` | boolean | Deploy at once (default: `true`) |

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"name": "Blog", "kind": "image", "node": "node-1", "image": "ghost:5-alpine", "container_port": 2368, "domains": ["blog.example.com"], "env": {"NODE_ENV": "production"}, "memory_mb": 512}' \
  https://panel.example.com/api/v1/apps
```

```json
{
  "app": {
    "id": 12,
    "slug": "blog",
    "name": "Blog",
    "kind": "image",
    "status": "deploying",
    "domains": [
      "blog.example.com"
    ],
    "node": "node-1",
    "project": "Shop",
    "last_deploy_at": "2026-12-30T18:04:11+00:00",
    "last_error": null,
    "last_job": "3f9c2a7be1d04c58"
  },
  "warnings": [],
  "job": "3f9c2a7be1d04c58",
  "status": "running",
  "error": null,
  "url": "/api/v1/jobs/3f9c2a7be1d04c58"
}
```

### Change an app

`PATCH /api/v1/apps/{app}` · scope: `manage`

Changes only the fields you send and redeploys. With `deploy: false` the changes wait for the next deployment. Variables have their own address.

| Field | Type | Description |
|---|---|---|
| `app` \* | string | App `slug` or number |
| `wait` | integer | How many seconds to wait for the job to finish, 50 at most |
| `name` | string | Name, up to 60 characters |
| `image` | string | Image, e.g. `nginx:1.27-alpine` |
| `command` | string | Command instead of the image default |
| `start_command` | string | Start command for `runtime` |
| `install_command` | string | Dependency install command for `runtime` |
| `compose` | string | The whole docker-compose.yml file |
| `git_branch` | string | Branch, the default one if empty |
| `container_port` | integer | Port inside the container. `0` means a background process without a port |
| `host_port` | integer | Fixed port on the node. `0` goes back to a port from the pool |
| `domains` | string[] | New list of domains. An empty list removes them |
| `volumes` | string[] | New list of volumes as `source:target` |
| `memory_mb` | integer | Memory limit in MB |
| `cpus` | number | CPU limit, e.g. `0.5` |
| `health_path` | string | Health check path, e.g. `/health` |
| `zero_downtime` | boolean | Deploy without downtime |
| `https` | boolean | Issue a certificate and turn on HTTPS |
| `force_ssl` | boolean | Redirect HTTP to HTTPS |
| `project` | integer \| string | Project: name or number. `null` takes the app out of its project |
| `deploy` | boolean | Deploy at once (default: `true`) |

```bash
curl -X PATCH -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"image": "ghost:5.90-alpine", "memory_mb": 768}' \
  https://panel.example.com/api/v1/apps/blog
```

```json
{
  "app": {
    "id": 12,
    "slug": "blog",
    "name": "Blog",
    "kind": "image",
    "status": "running",
    "domains": [
      "blog.example.com"
    ],
    "node": "node-1",
    "project": "Shop",
    "last_deploy_at": "2026-12-30T18:04:11+00:00",
    "last_error": null,
    "last_job": "3f9c2a7be1d04c58"
  },
  "job": "3f9c2a7be1d04c58",
  "status": "running",
  "error": null,
  "url": "/api/v1/jobs/3f9c2a7be1d04c58"
}
```

### Delete an app

`DELETE /api/v1/apps/{app}` · scope: `delete`

Removes the container and the domain. Data stays unless you pass `delete_data=true`. This cannot be undone.

| Field | Type | Description |
|---|---|---|
| `app` \* | string | App `slug` or number |
| `delete_data` | boolean | Delete the data of the app too |
| `wait` | integer | How many seconds to wait for the job to finish, 50 at most |

```bash
curl -X DELETE -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/apps/blog
```

```json
{
  "job": "3f9c2a7be1d04c58",
  "status": "running",
  "error": null,
  "url": "/api/v1/jobs/3f9c2a7be1d04c58"
}
```

### Deploy

`POST /api/v1/apps/{app}/deploy` · scope: `deploy`

Pulls the newest image or commit and recreates the container. A second deployment during the first one gets 409 with the number of the running job.

| Field | Type | Description |
|---|---|---|
| `app` \* | string | App `slug` or number |
| `wait` | integer | How many seconds to wait for the job to finish, 50 at most |

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  "https://panel.example.com/api/v1/apps/blog/deploy?wait=30"
```

```json
{
  "job": "3f9c2a7be1d04c58",
  "status": "running",
  "error": null,
  "url": "/api/v1/jobs/3f9c2a7be1d04c58"
}
```

### Start an app

`POST /api/v1/apps/{app}/start` · scope: `power`

| Field | Type | Description |
|---|---|---|
| `app` \* | string | App `slug` or number |

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/apps/blog/start
```

```json
{
  "app": "blog",
  "action": "start",
  "status": "running"
}
```

### Stop an app

`POST /api/v1/apps/{app}/stop` · scope: `power`

| Field | Type | Description |
|---|---|---|
| `app` \* | string | App `slug` or number |

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/apps/blog/stop
```

```json
{
  "app": "blog",
  "action": "stop",
  "status": "stopped"
}
```

### Restart an app

`POST /api/v1/apps/{app}/restart` · scope: `power`

| Field | Type | Description |
|---|---|---|
| `app` \* | string | App `slug` or number |

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/apps/blog/restart
```

```json
{
  "app": "blog",
  "action": "restart",
  "status": "running"
}
```

### App logs

`GET /api/v1/apps/{app}/logs` · scope: `logs`

| Field | Type | Description |
|---|---|---|
| `app` \* | string | App `slug` or number |
| `tail` | integer | How many last lines (default: `100`) |

```bash
curl -H "Authorization: Bearer $TOKEN" \
  "https://panel.example.com/api/v1/apps/blog/logs?tail=50"
```

```json
{
  "app": "blog",
  "tail": 50,
  "lines": [
    "…"
  ]
}
```

### CPU and memory use

`GET /api/v1/apps/{app}/usage` · scope: `read`

The latest reading, at most 3 minutes old. `cpu` is a percentage of one core, `mem` is in bytes. `null` when the app is not running.

| Field | Type | Description |
|---|---|---|
| `app` \* | string | App `slug` or number |

```bash
curl -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/apps/blog/usage
```

```json
{
  "app": "blog",
  "usage": {
    "cpu": 1.4,
    "mem": 73400320,
    "containers": 1
  }
}
```

## Environment variables

### Read variables

`GET /api/v1/apps/{app}/env` · scope: `env`

Returns names with values, so give this scope carefully.

| Field | Type | Description |
|---|---|---|
| `app` \* | string | App `slug` or number |

```bash
curl -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/apps/blog/env
```

```json
{
  "app": "blog",
  "env": {
    "NODE_ENV": "production"
  }
}
```

### Change some variables

`PATCH /api/v1/apps/{app}/env` · scope: `env`

Other variables stay. If nothing changes, the app is not redeployed.

| Field | Type | Description |
|---|---|---|
| `app` \* | string | App `slug` or number |
| `wait` | integer | How many seconds to wait for the job to finish, 50 at most |
| `set` | object | Variables to add or change |
| `unset` | string[] | Names of variables to remove |
| `deploy` | boolean | Deploy at once (default: `true`) |

```bash
curl -X PATCH -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"set": {"LOG_LEVEL": "info"}, "unset": ["DEBUG"]}' \
  https://panel.example.com/api/v1/apps/blog/env
```

```json
{
  "app": {
    "id": 12,
    "slug": "blog",
    "name": "Blog",
    "kind": "image",
    "status": "running",
    "domains": [
      "blog.example.com"
    ],
    "node": "node-1",
    "project": "Shop",
    "last_deploy_at": "2026-12-30T18:04:11+00:00",
    "last_error": null,
    "last_job": "3f9c2a7be1d04c58"
  },
  "job": "3f9c2a7be1d04c58",
  "status": "running",
  "error": null,
  "url": "/api/v1/jobs/3f9c2a7be1d04c58"
}
```

### Replace all variables

`PUT /api/v1/apps/{app}/env` · scope: `env`

Variables missing from `env` are removed.

| Field | Type | Description |
|---|---|---|
| `app` \* | string | App `slug` or number |
| `wait` | integer | How many seconds to wait for the job to finish, 50 at most |
| `env` \* | object | Variables: name and value |
| `deploy` | boolean | Deploy at once (default: `true`) |

```bash
curl -X PUT -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"env": {"NODE_ENV": "production", "LOG_LEVEL": "info"}, "deploy": false}' \
  https://panel.example.com/api/v1/apps/blog/env
```

```json
{
  "app": {
    "id": 12,
    "slug": "blog",
    "name": "Blog",
    "kind": "image",
    "status": "running",
    "domains": [
      "blog.example.com"
    ],
    "node": "node-1",
    "project": "Shop",
    "last_deploy_at": "2026-12-30T18:04:11+00:00",
    "last_error": null,
    "last_job": "3f9c2a7be1d04c58"
  },
  "job": null
}
```

## Versions

### Deployed versions

`GET /api/v1/apps/{app}/versions` · scope: `read`

Newest first. `exact` tells you whether the same image or commit can be restored.

| Field | Type | Description |
|---|---|---|
| `app` \* | string | App `slug` or number |

```bash
curl -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/apps/blog/versions
```

```json
{
  "app": "blog",
  "pinned": false,
  "versions": [
    {
      "id": 41,
      "at": 1798653874.9,
      "current": true,
      "title": "ghost:5-alpine",
      "ref": "9f2c1b7a04de",
      "exact": true,
      "changes": []
    }
  ]
}
```

### Go back to a version

`POST /api/v1/apps/{app}/versions/{version_id}/restore` · scope: `deploy`

The app stays on this version until you return to the latest. `with_settings` also needs the `manage` scope.

| Field | Type | Description |
|---|---|---|
| `app` \* | string | App `slug` or number |
| `version_id` \* | integer | Number from the list of versions |
| `wait` | integer | How many seconds to wait for the job to finish, 50 at most |
| `with_settings` | boolean | Restore the settings and variables of that time too |

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"with_settings": false}' \
  https://panel.example.com/api/v1/apps/blog/versions/41/restore
```

```json
{
  "job": "3f9c2a7be1d04c58",
  "status": "running",
  "error": null,
  "url": "/api/v1/jobs/3f9c2a7be1d04c58"
}
```

### Return to the latest

`POST /api/v1/apps/{app}/versions/latest` · scope: `deploy`

Deploys whatever the tag or branch points to now.

| Field | Type | Description |
|---|---|---|
| `app` \* | string | App `slug` or number |
| `wait` | integer | How many seconds to wait for the job to finish, 50 at most |

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/apps/blog/versions/latest
```

```json
{
  "job": "3f9c2a7be1d04c58",
  "status": "running",
  "error": null,
  "url": "/api/v1/jobs/3f9c2a7be1d04c58"
}
```

## Working hours

### Read working hours

`GET /api/v1/apps/{app}/hours` · scope: `read`

`hours: null` means the app runs all the time.

| Field | Type | Description |
|---|---|---|
| `app` \* | string | App `slug` or number |

```bash
curl -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/apps/blog/hours
```

```json
{
  "app": "blog",
  "hours": {
    "on": true,
    "zone": "Europe/Warsaw",
    "windows": [
      {
        "days": [
          0,
          1,
          2,
          3,
          4
        ],
        "from": "08:00",
        "to": "18:00"
      }
    ]
  },
  "next": "Stops today at 18:00"
}
```

### Set working hours

`PUT /api/v1/apps/{app}/hours` · scope: `manage`

The app starts and stops by itself. The schedule takes effect within a minute, and a manual start or stop holds until the next scheduled change.

| Field | Type | Description |
|---|---|---|
| `app` \* | string | App `slug` or number |
| `windows` \* | object[] | When the app should run, up to 14 ranges |
| `windows[].days` \* | integer[] | Days: `0` is Monday, `6` is Sunday |
| `windows[].from` \* | string | Start, e.g. `08:00` |
| `windows[].to` \* | string | End, e.g. `18:00`. Earlier than the start means the next day, equal means all day |
| `zone` | string | Time zone, e.g. `Europe/Warsaw`. Empty means the server clock |

```bash
curl -X PUT -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"zone": "Europe/Warsaw", "windows": [{"days": [0, 1, 2, 3, 4], "from": "08:00", "to": "18:00"}]}' \
  https://panel.example.com/api/v1/apps/blog/hours
```

```json
{
  "app": "blog",
  "hours": {
    "on": true,
    "zone": "Europe/Warsaw",
    "windows": [
      {
        "days": [
          0,
          1,
          2,
          3,
          4
        ],
        "from": "08:00",
        "to": "18:00"
      }
    ]
  },
  "next": "Stops today at 18:00"
}
```

### Turn off working hours

`DELETE /api/v1/apps/{app}/hours` · scope: `manage`

The app stays in its current state.

| Field | Type | Description |
|---|---|---|
| `app` \* | string | App `slug` or number |

```bash
curl -X DELETE -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/apps/blog/hours
```

```json
{
  "app": "blog",
  "hours": null,
  "next": null
}
```

## Backups

### App backups

`GET /api/v1/apps/{app}/backups` · scope: `backup`

| Field | Type | Description |
|---|---|---|
| `app` \* | string | App `slug` or number |

```bash
curl -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/apps/blog/backups
```

```json
{
  "app": "blog",
  "schedule": {
    "cron": "0 3 * * *",
    "retention": 7,
    "enabled": 1,
    "last_status": "ok",
    "last_run_at": 1798599600.0
  },
  "backups": [
    {
      "name": "vol-4-20261230-030000.tar.gz.enc",
      "size": 10485760,
      "stamp": "20261230-030000"
    }
  ],
  "error": null
}
```

### Back up now

`POST /api/v1/apps/{app}/backups` · scope: `backup`

Set up the backup schedule in the panel first. Without it the answer is 409.

| Field | Type | Description |
|---|---|---|
| `app` \* | string | App `slug` or number |
| `wait` | integer | How many seconds to wait for the job to finish, 50 at most |

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/apps/blog/backups
```

```json
{
  "job": "3f9c2a7be1d04c58",
  "status": "running",
  "error": null,
  "url": "/api/v1/jobs/3f9c2a7be1d04c58"
}
```

### Restore a backup

`POST /api/v1/apps/{app}/backups/restore` · scope: `backup`

Replaces the current data of the app with the data from the backup.

| Field | Type | Description |
|---|---|---|
| `app` \* | string | App `slug` or number |
| `wait` | integer | How many seconds to wait for the job to finish, 50 at most |
| `name` \* | string | Backup name from the list |

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"name": "vol-4-20261230-030000.tar.gz.enc"}' \
  https://panel.example.com/api/v1/apps/blog/backups/restore
```

```json
{
  "job": "3f9c2a7be1d04c58",
  "status": "running",
  "error": null,
  "url": "/api/v1/jobs/3f9c2a7be1d04c58"
}
```

## Projects

### List projects

`GET /api/v1/projects` · scope: `read`

```bash
curl -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/projects
```

```json
{
  "projects": [
    {
      "id": 3,
      "name": "Shop",
      "color": "violet",
      "note": "",
      "apps": [
        "blog",
        "shop"
      ],
      "stacks": [
        {
          "node": "node-1",
          "ep": "local",
          "name": "monitoring"
        }
      ],
      "databases": [
        "shop-db"
      ]
    }
  ]
}
```

### A project

`GET /api/v1/projects/{project}` · scope: `read`

| Field | Type | Description |
|---|---|---|
| `project` \* | string | Project name or number |

```bash
curl -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/projects/3
```

```json
{
  "id": 3,
  "name": "Shop",
  "color": "violet",
  "note": "",
  "apps": [
    "blog",
    "shop"
  ],
  "stacks": [
    {
      "node": "node-1",
      "ep": "local",
      "name": "monitoring"
    }
  ],
  "databases": [
    "shop-db"
  ]
}
```

### Create a project

`POST /api/v1/projects` · scope: `manage`

| Field | Type | Description |
|---|---|---|
| `name` \* | string | Name, up to 60 characters |
| `color` | string | `violet`, `blue`, `teal`, `green`, `amber`, `red`, `pink` or `gray` |
| `note` | string | Note |

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"name": "Shop", "color": "violet"}' \
  https://panel.example.com/api/v1/projects
```

```json
{
  "id": 3,
  "name": "Shop",
  "color": "violet",
  "note": "",
  "apps": [],
  "stacks": [],
  "databases": []
}
```

### Change a project

`PATCH /api/v1/projects/{project}` · scope: `manage`

| Field | Type | Description |
|---|---|---|
| `project` \* | string | Project name or number |
| `name` | string | Name, up to 60 characters |
| `color` | string | `violet`, `blue`, `teal`, `green`, `amber`, `red`, `pink` or `gray` |
| `note` | string | Note |

```bash
curl -X PATCH -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"note": "Online shop"}' \
  https://panel.example.com/api/v1/projects/3
```

```json
{
  "id": 3,
  "name": "Shop",
  "color": "violet",
  "note": "Online shop",
  "apps": [
    "blog",
    "shop"
  ],
  "stacks": [
    {
      "node": "node-1",
      "ep": "local",
      "name": "monitoring"
    }
  ],
  "databases": [
    "shop-db"
  ]
}
```

### Delete a project

`DELETE /api/v1/projects/{project}` · scope: `delete`

Only the project and the access it gave disappear. Apps, stacks and databases stay.

| Field | Type | Description |
|---|---|---|
| `project` \* | string | Project name or number |

```bash
curl -X DELETE -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/projects/3
```

```json
{
  "deleted": "Shop"
}
```

### Start a whole project

`POST /api/v1/projects/{project}/start` · scope: `power`

| Field | Type | Description |
|---|---|---|
| `project` \* | string | Project name or number |
| `wait` | integer | How many seconds to wait for the job to finish, 50 at most |

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/projects/3/start
```

```json
{
  "job": "3f9c2a7be1d04c58",
  "status": "running",
  "error": null,
  "url": "/api/v1/jobs/3f9c2a7be1d04c58"
}
```

### Stop a whole project

`POST /api/v1/projects/{project}/stop` · scope: `power`

| Field | Type | Description |
|---|---|---|
| `project` \* | string | Project name or number |
| `wait` | integer | How many seconds to wait for the job to finish, 50 at most |

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/projects/3/stop
```

```json
{
  "job": "3f9c2a7be1d04c58",
  "status": "running",
  "error": null,
  "url": "/api/v1/jobs/3f9c2a7be1d04c58"
}
```

### Restart a whole project

`POST /api/v1/projects/{project}/restart` · scope: `power`

| Field | Type | Description |
|---|---|---|
| `project` \* | string | Project name or number |
| `wait` | integer | How many seconds to wait for the job to finish, 50 at most |

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/projects/3/restart
```

```json
{
  "job": "3f9c2a7be1d04c58",
  "status": "running",
  "error": null,
  "url": "/api/v1/jobs/3f9c2a7be1d04c58"
}
```

## Stacks

### List stacks

`GET /api/v1/stacks` · scope: `read`

Asks all paired nodes. Stacks of a node that does not answer are left out.

| Field | Type | Description |
|---|---|---|
| `node` | string | Node name or number |

```bash
curl -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/stacks
```

```json
{
  "stacks": [
    {
      "node": "node-1",
      "ep": "local",
      "name": "monitoring",
      "project": "Shop"
    }
  ]
}
```

### A stack and its services

`GET /api/v1/stacks/{node}/{name}` · scope: `read`

A token with the `env` scope also gets the `compose` and `env` fields.

| Field | Type | Description |
|---|---|---|
| `node` \* | string | Node name or number |
| `name` \* | string | Stack name |
| `ep` | string | Which Docker of the node: `local`, or `ct-<number>` on Proxmox (default: `"local"`) |

```bash
curl -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/stacks/node-1/monitoring
```

```json
{
  "node": "node-1",
  "ep": "local",
  "name": "monitoring",
  "project": "Shop",
  "git": false,
  "services": [
    {
      "name": "web",
      "image": "nginx:alpine",
      "running": 1
    }
  ]
}
```

### Save and deploy a stack

`PUT /api/v1/stacks/{node}/{name}` · scope: `manage`

Creates a stack or replaces the file of an existing one. Without `env` the current variables stay. A stack from a repository is changed in the repository.

| Field | Type | Description |
|---|---|---|
| `node` \* | string | Node name or number |
| `name` \* | string | Stack name |
| `ep` | string | Which Docker of the node: `local`, or `ct-<number>` on Proxmox (default: `"local"`) |
| `wait` | integer | How many seconds to wait for the job to finish, 50 at most |
| `compose` \* | string | The whole docker-compose.yml file |
| `env` | object | Variables: name and value. Without this field the current ones stay |
| `note` | string | Note |
| `pull` | boolean | Pull new images before starting |

```bash
curl -X PUT -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"compose": "services:\n  web:\n    image: nginx:alpine\n    ports: ['\''20080:80'\'']\n", "env": {"TZ": "Europe/Warsaw"}, "note": "nginx alpine"}' \
  https://panel.example.com/api/v1/stacks/node-1/monitoring
```

```json
{
  "job": "3f9c2a7be1d04c58",
  "status": "running",
  "error": null,
  "url": "/api/v1/jobs/3f9c2a7be1d04c58"
}
```

### Update a stack

`POST /api/v1/stacks/{node}/{name}/update` · scope: `deploy`

Pulls new images, and for a stack from a repository also the newest commit.

| Field | Type | Description |
|---|---|---|
| `node` \* | string | Node name or number |
| `name` \* | string | Stack name |
| `ep` | string | Which Docker of the node: `local`, or `ct-<number>` on Proxmox (default: `"local"`) |
| `wait` | integer | How many seconds to wait for the job to finish, 50 at most |

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/stacks/node-1/monitoring/update
```

```json
{
  "job": "3f9c2a7be1d04c58",
  "status": "running",
  "error": null,
  "url": "/api/v1/jobs/3f9c2a7be1d04c58"
}
```

### Start a stack

`POST /api/v1/stacks/{node}/{name}/start` · scope: `power`

| Field | Type | Description |
|---|---|---|
| `node` \* | string | Node name or number |
| `name` \* | string | Stack name |
| `ep` | string | Which Docker of the node: `local`, or `ct-<number>` on Proxmox (default: `"local"`) |
| `wait` | integer | How many seconds to wait for the job to finish, 50 at most |

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/stacks/node-1/monitoring/start
```

```json
{
  "job": "3f9c2a7be1d04c58",
  "status": "running",
  "error": null,
  "url": "/api/v1/jobs/3f9c2a7be1d04c58"
}
```

### Stop a stack

`POST /api/v1/stacks/{node}/{name}/stop` · scope: `power`

| Field | Type | Description |
|---|---|---|
| `node` \* | string | Node name or number |
| `name` \* | string | Stack name |
| `ep` | string | Which Docker of the node: `local`, or `ct-<number>` on Proxmox (default: `"local"`) |
| `wait` | integer | How many seconds to wait for the job to finish, 50 at most |

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/stacks/node-1/monitoring/stop
```

```json
{
  "job": "3f9c2a7be1d04c58",
  "status": "running",
  "error": null,
  "url": "/api/v1/jobs/3f9c2a7be1d04c58"
}
```

### Restart a stack

`POST /api/v1/stacks/{node}/{name}/restart` · scope: `power`

| Field | Type | Description |
|---|---|---|
| `node` \* | string | Node name or number |
| `name` \* | string | Stack name |
| `ep` | string | Which Docker of the node: `local`, or `ct-<number>` on Proxmox (default: `"local"`) |
| `wait` | integer | How many seconds to wait for the job to finish, 50 at most |

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/stacks/node-1/monitoring/restart
```

```json
{
  "job": "3f9c2a7be1d04c58",
  "status": "running",
  "error": null,
  "url": "/api/v1/jobs/3f9c2a7be1d04c58"
}
```

### Stack logs

`GET /api/v1/stacks/{node}/{name}/logs` · scope: `logs`

| Field | Type | Description |
|---|---|---|
| `node` \* | string | Node name or number |
| `name` \* | string | Stack name |
| `ep` | string | Which Docker of the node: `local`, or `ct-<number>` on Proxmox (default: `"local"`) |
| `tail` | integer | How many last lines (default: `100`) |
| `service` | string | Only this service |

```bash
curl -H "Authorization: Bearer $TOKEN" \
  "https://panel.example.com/api/v1/stacks/node-1/monitoring/logs?tail=50&service=web"
```

```json
{
  "stack": "monitoring",
  "lines": [
    {
      "at": "2026-12-30T18:04:11.120Z",
      "service": "web",
      "line": "…"
    }
  ]
}
```

### Delete a stack

`DELETE /api/v1/stacks/{node}/{name}` · scope: `delete`

Data volumes stay unless you pass `volumes=true`. This cannot be undone.

| Field | Type | Description |
|---|---|---|
| `node` \* | string | Node name or number |
| `name` \* | string | Stack name |
| `ep` | string | Which Docker of the node: `local`, or `ct-<number>` on Proxmox (default: `"local"`) |
| `volumes` | boolean | Delete data volumes too |
| `wait` | integer | How many seconds to wait for the job to finish, 50 at most |

```bash
curl -X DELETE -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/stacks/node-1/monitoring
```

```json
{
  "job": "3f9c2a7be1d04c58",
  "status": "running",
  "error": null,
  "url": "/api/v1/jobs/3f9c2a7be1d04c58"
}
```

## Nodes

### List nodes

`GET /api/v1/nodes` · scope: `read`

```bash
curl -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/nodes
```

```json
{
  "nodes": [
    {
      "id": 1,
      "name": "node-1",
      "status": "paired",
      "version": "6.0.0"
    }
  ]
}
```

### A node and its resources

`GET /api/v1/nodes/{node}` · scope: `read`

`usage` is the latest reading: `cpu`, `ram`, `swap` and `disk` in percent, the rest in bytes.

| Field | Type | Description |
|---|---|---|
| `node` \* | string | Node name or number |

```bash
curl -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/nodes/node-1
```

```json
{
  "id": 1,
  "name": "node-1",
  "status": "paired",
  "version": "6.0.0",
  "port_pool": [
    20000,
    29999
  ],
  "apps": [
    "blog"
  ],
  "usage": {
    "cpu": 7.5,
    "ram": 41.0,
    "swap": 0,
    "disk": 38.2,
    "ram_used": 1717986918,
    "ram_total": 4190109696,
    "disk_used": 20401094656,
    "disk_total": 53417607168,
    "load": [
      0.2,
      0.3,
      0.2
    ]
  }
}
```

## Proxy hosts

### List proxy hosts

`GET /api/v1/proxy-hosts` · scope: `read`

Domains of apps are here too, with the app name in the `app` field.

```bash
curl -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/proxy-hosts
```

```json
{
  "hosts": [
    {
      "id": 7,
      "domains": [
        "app.example.com"
      ],
      "node": "node-1",
      "port": 20005,
      "target": null,
      "https": true,
      "ssl_forced": true,
      "enabled": true,
      "app": null
    }
  ]
}
```

### Create a proxy host

`POST /api/v1/proxy-hosts` · scope: `proxy`

Give `node` and `port`, or `target`. If the domain has no certificate yet, the answer includes the job that issues one.

| Field | Type | Description |
|---|---|---|
| `wait` | integer | How many seconds to wait for the job to finish, 50 at most |
| `domains` \* | string[] | Domains |
| `node` | integer \| string | Node name or number |
| `port` | integer | Port on the node |
| `scheme` | "http" \| "https" | How the gateway connects to the service (default: `"http"`) |
| `target` | string | Any address instead of a node, e.g. `http://192.168.1.10:8123` |
| `https` | boolean | Issue a certificate and turn on HTTPS (default: `true`) |
| `ssl_forced` | boolean | Redirect HTTP to HTTPS (default: `true`) |
| `websockets` | boolean | Allow WebSockets (default: `true`) |
| `max_body_mb` | integer | Largest upload in MB, `0` for no limit (default: `100`) |

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"domains": ["app.example.com"], "node": "node-1", "port": 20005}' \
  https://panel.example.com/api/v1/proxy-hosts
```

```json
{
  "host": {
    "id": 7,
    "domains": [
      "app.example.com"
    ],
    "node": "node-1",
    "port": 20005,
    "target": null,
    "https": true,
    "ssl_forced": true,
    "enabled": true,
    "app": null
  },
  "gateway": "OK",
  "job": "3f9c2a7be1d04c58",
  "status": "running",
  "error": null,
  "url": "/api/v1/jobs/3f9c2a7be1d04c58"
}
```

### Change a proxy host

`PATCH /api/v1/proxy-hosts/{host_id}` · scope: `proxy`

Changes only the fields you send. Change the domain of an app on the app itself.

| Field | Type | Description |
|---|---|---|
| `host_id` \* | integer | Proxy host number |
| `wait` | integer | How many seconds to wait for the job to finish, 50 at most |
| `domains` | string[] | Domains |
| `node` | integer \| string | Node name or number |
| `port` | integer | Port on the node |
| `scheme` | "http" \| "https" | How the gateway connects to the service |
| `target` | string | Any address instead of a node, e.g. `http://192.168.1.10:8123` |
| `https` | boolean | Issue a certificate and turn on HTTPS |
| `ssl_forced` | boolean | Redirect HTTP to HTTPS |
| `websockets` | boolean | Allow WebSockets |
| `max_body_mb` | integer | Largest upload in MB, `0` for no limit |

```bash
curl -X PATCH -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"port": 20006}' \
  https://panel.example.com/api/v1/proxy-hosts/7
```

```json
{
  "host": {
    "id": 7,
    "domains": [
      "app.example.com"
    ],
    "node": "node-1",
    "port": 20006,
    "target": null,
    "https": true,
    "ssl_forced": true,
    "enabled": true,
    "app": null
  },
  "gateway": "OK",
  "job": null
}
```

### Delete a proxy host

`DELETE /api/v1/proxy-hosts/{host_id}` · scope: `delete`

| Field | Type | Description |
|---|---|---|
| `host_id` \* | integer | Proxy host number |

```bash
curl -X DELETE -H "Authorization: Bearer $TOKEN" \
  https://panel.example.com/api/v1/proxy-hosts/7
```

```json
{
  "deleted": [
    "app.example.com"
  ],
  "gateway": "OK"
}
```
