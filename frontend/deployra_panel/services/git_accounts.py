"""Konta Git (GitHub, Gitea/Forgejo, GitLab): lista repozytoriów, webhooki, commity i pull requesty przez API serwera.

Token leży w tabeli `git_accounts` zaszyfrowany i trafia tylko na serwer swojego konta: repozytorium z innego adresu
nigdy go nie dostanie (`repo_of` zwraca wtedy None).
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from ..db import now
from ..i18n import t

PROVIDERS = {"github": ("GitHub", "https://github.com"), "gitea": ("Gitea / Forgejo", ""), "gitlab": ("GitLab", "https://gitlab.com")}
TRANSPORT: Any = None  # testy podstawiają httpx.MockTransport
PAGES = 5


class GitError(ValueError):
    def __init__(self, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


def all_accounts(panel: Any) -> list[dict[str, Any]]:
    return panel.db.fetchall("SELECT * FROM git_accounts ORDER BY name")


def get(panel: Any, account_id: Any) -> dict[str, Any] | None:
    return panel.db.get("git_accounts", int(account_id)) if account_id else None


def _api(account: dict[str, Any]) -> str:
    base = account["base_url"].rstrip("/")
    if account["provider"] == "github":
        return "https://api.github.com" if base == "https://github.com" else f"{base}/api/v3"
    return f"{base}/api/{'v1' if account['provider'] == 'gitea' else 'v4'}"


async def _call(panel: Any, account: dict[str, Any], method: str, path: str, **kwargs: Any) -> Any:
    token = panel.sealer.unseal(account["token"])
    headers = {"Accept": "application/json", "User-Agent": "Deployra"}
    headers.update({"PRIVATE-TOKEN": token} if account["provider"] == "gitlab" else {"Authorization": f"{'Bearer' if account['provider'] == 'github' else 'token'} {token}"})
    try:
        async with httpx.AsyncClient(timeout=15, transport=TRANSPORT) as http:
            response = await http.request(method, _api(account) + path, headers=headers, **kwargs)
    except httpx.HTTPError as exc:
        raise GitError(t("git.unreachable", name=account["name"], error=type(exc).__name__)) from None
    if response.status_code in (401, 403):
        raise GitError(t("git.denied", name=account["name"]), response.status_code)
    if response.status_code >= 400:
        try:
            data = response.json()
            detail = str(data.get("message") or data.get("error") or "") if isinstance(data, dict) else ""
        except ValueError:
            detail = ""
        raise GitError(t("git.api_error", name=account["name"], status=response.status_code, detail=detail[:200]), response.status_code)
    try:
        return response.json() if response.content else None
    except ValueError:  # np. strona logowania zamiast API: zły adres serwera
        raise GitError(t("git.not_api", name=account["name"])) from None


async def add(panel: Any, provider: str, base_url: str, token: str, name: str = "") -> int:
    if provider not in PROVIDERS:
        raise ValueError(t("msg.bad_data"))
    base = (base_url.strip() or PROVIDERS[provider][1]).rstrip("/")
    parts = urlsplit(base)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.query:
        raise ValueError(t("git.bad_url"))
    if not token.strip():
        raise ValueError(t("git.need_token"))
    account = {"provider": provider, "base_url": base, "token": panel.sealer.seal(token.strip()), "name": name.strip()[:60] or PROVIDERS[provider][0]}
    me = await _call(panel, account, "GET", "/user")
    login = str((me or {}).get("login") or (me or {}).get("username") or "") if isinstance(me, dict) else ""
    if not login:
        raise GitError(t("git.not_api", name=account["name"]))
    if not name.strip():
        account["name"] = f"{PROVIDERS[provider][0]} · {login}"[:60]
    return panel.db.insert("git_accounts", login=login, created_at=now(), **account)


def in_use(panel: Any, account_id: int) -> list[str]:
    rows = panel.db.all("apps") + panel.db.all("stacks")
    return [row["name"] for row in rows if (row.get("git") or {}).get("account") == account_id]


def repo_of(account: dict[str, Any] | None, url: str | None) -> str | None:
    """„właściciel/repo”, gdy adres należy do serwera tego konta; inaczej None."""
    if not account or not url:
        return None
    base = urlsplit(account["base_url"])
    if match := re.match(r"^git@([^:/]+):(.+)$", url):
        host, path = match.groups()
    else:
        parts = urlsplit(url)
        host, path = parts.hostname or "", parts.path
        if parts.scheme == "http" or (parts.scheme == "https" and (parts.port or 443) != (base.port or 443) and base.scheme == "https"):
            return None
    prefix = base.path.strip("/")
    path = path.strip("/").removesuffix(".git")
    if host.lower() != (base.hostname or "").lower() or (prefix and not path.startswith(prefix + "/")):
        return None
    path = path.removeprefix(prefix + "/") if prefix else path
    return path if re.fullmatch(r"[\w.-]+(/[\w.-]+)+", path) and not {".", ".."} & set(path.split("/")) else None


def _r(account: dict[str, Any], repo: str) -> str:
    return f"/projects/{quote(repo, safe='')}" if account["provider"] == "gitlab" else f"/repos/{repo}"


async def repos(panel: Any, account: dict[str, Any], query: str = "") -> list[dict[str, Any]]:
    """Repozytoria konta, ostatnio zmieniane najpierw."""
    out: list[dict[str, Any]] = []
    for page in range(1, PAGES + 1):
        if account["provider"] == "gitlab":
            path, params = "/projects", {"membership": "true", "order_by": "last_activity_at", "per_page": 100, "page": page, "search": query}
        elif account["provider"] == "gitea":
            path, params = "/user/repos", {"limit": 50, "page": page}
        else:
            path, params = "/user/repos", {"per_page": 100, "page": page, "sort": "pushed"}
        items = await _call(panel, account, "GET", path, params=params) or []
        out += [{"name": r.get("path_with_namespace") or r.get("full_name"), "url": r.get("http_url_to_repo") or r.get("clone_url"),
                 "branch": r.get("default_branch") or "main", "private": bool(r.get("private") or r.get("visibility") in ("private", "internal")),
                 "at": r.get("last_activity_at") or r.get("pushed_at") or r.get("updated_at") or ""} for r in items]  # fmt: skip
        if len(items) < (50 if account["provider"] == "gitea" else 100):
            break
    words = query.lower().split()
    found = [r for r in out if r["name"] and r["url"] and all(w in r["name"].lower() for w in words)]
    return sorted(found, key=lambda r: r["at"], reverse=True)[:60]


async def head(panel: Any, account: dict[str, Any], repo: str, branch: str) -> str | None:
    """Ostatni commit gałęzi; None, gdy gałęzi nie ma."""
    name = quote(branch, safe="" if account["provider"] == "gitlab" else "/")
    path = {"github": f"/git/ref/heads/{name}", "gitea": f"/branches/{name}", "gitlab": f"/repository/branches/{name}"}[account["provider"]]
    try:
        data = await _call(panel, account, "GET", _r(account, repo) + path)
    except GitError as exc:
        if exc.status == 404:
            return None
        raise
    if not isinstance(data, dict):
        return None
    return (data.get("object") or {}).get("sha") or (data.get("commit") or {}).get("id")


async def pulls(panel: Any, account: dict[str, Any], repo: str) -> list[dict[str, Any]]:
    """Otwarte pull requesty. `fork`: kod spoza repozytorium, takiego nie uruchamiamy."""
    if account["provider"] == "gitlab":
        items = await _call(panel, account, "GET", f"{_r(account, repo)}/merge_requests", params={"state": "opened", "per_page": 100})
        return [{"number": m["iid"], "title": m.get("title") or "", "branch": m["source_branch"], "sha": m.get("sha") or "", "url": m.get("web_url"),
                 "fork": m.get("source_project_id") != m.get("target_project_id")} for m in items or []]  # fmt: skip
    items = await _call(panel, account, "GET", f"{_r(account, repo)}/pulls", params={"state": "open", "per_page": 100, "limit": 50})
    return [{"number": p["number"], "title": p.get("title") or "", "branch": p["head"]["ref"], "sha": p["head"].get("sha") or "", "url": p.get("html_url"),
             "fork": str((p["head"].get("repo") or {}).get("full_name") or "").lower() != repo.lower()} for p in items or []]  # fmt: skip


async def ensure_hook(panel: Any, account: dict[str, Any], repo: str, url: str, secret: str) -> int:
    """Zakłada albo poprawia webhook tej aplikacji w repozytorium; zwraca jego numer."""
    path = f"{_r(account, repo)}/hooks"
    hooks = await _call(panel, account, "GET", path, params={"per_page": 100, "limit": 50}) or []
    old = next((h for h in hooks if (h.get("url") if account["provider"] == "gitlab" else (h.get("config") or {}).get("url")) == url), None)
    if account["provider"] == "gitlab":
        body: dict[str, Any] = {"url": url, "token": secret, "push_events": True, "merge_requests_events": True, "enable_ssl_verification": True}
    else:
        events = ["push", "pull_request"] + (["pull_request_sync"] if account["provider"] == "gitea" else [])
        body = {"active": True, "events": events, "config": {"url": url, "content_type": "json", "secret": secret}}
        if not old:
            body["name" if account["provider"] == "github" else "type"] = "web" if account["provider"] == "github" else "gitea"
    if old:
        method = "PUT" if account["provider"] == "gitlab" else "PATCH"
        await _call(panel, account, method, f"{path}/{old['id']}", json=body)
        return int(old["id"])
    return int((await _call(panel, account, "POST", path, json=body))["id"])


async def drop_hook(panel: Any, account: dict[str, Any], repo: str, hook_id: int) -> None:
    try:
        await _call(panel, account, "DELETE", f"{_r(account, repo)}/hooks/{hook_id}")
    except GitError as exc:
        if exc.status != 404:
            raise
