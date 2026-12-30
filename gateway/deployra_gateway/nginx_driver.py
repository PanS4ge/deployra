"""Sterownik nginx: neutralny `ProxyState` → pliki konfiguracji.

Panel wysyła model (hosty, przekierowania, 404, streamy, listy dostępu),
a ten moduł zamienia go w konfigurację nginx. Wartości trafiające do plików
są wcześniej walidowane w `deployra_common.schemas`; pola `advanced` to
celowo surowy nginx (jak w Nginx Proxy Managerze).
"""

from __future__ import annotations

import html
from collections.abc import Callable
from pathlib import Path

from deployra_common import i18n, openpaths
from deployra_common.schemas import AccessList, PanelAuth, ProxyState, Site, Stream, Upstream

ROOT = "/etc/nginx/deployra"
INGRESS_HEADER = "X-Deployra-Ingress"  # dokłada go panel, gdy ruch idzie przez wspólne wejście węzła

SNIPPETS: dict[str, str] = {
    "acme.conf": """# Wyzwania ACME (HTTP-01) — zawsze publiczne, bez list dostępu
location ^~ /.well-known/acme-challenge/ {
    auth_basic off;
    allow all;
    default_type "text/plain";
    root /var/www/acme;
}
""",
    "proxy.conf": """proxy_http_version 1.1;
proxy_set_header Host $host;
proxy_set_header X-Real-IP $remote_addr;
proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
proxy_set_header X-Forwarded-Host $host;
proxy_set_header X-Forwarded-Port $server_port;
proxy_connect_timeout 15s;
proxy_send_timeout 300s;
proxy_read_timeout 300s;
""",
    "ssl.conf": """ssl_protocols TLSv1.2 TLSv1.3;
ssl_prefer_server_ciphers off;
ssl_session_cache shared:DeployraSSL:10m;
ssl_session_timeout 1d;
ssl_session_tickets off;
""",
    "block-exploits.conf": """# Blokowanie prostych ataków (na wzór NPM)
set $deployra_block 0;
if ($query_string ~ "[a-zA-Z0-9_]=(https?|ftp)://") { set $deployra_block 1; }
if ($query_string ~ "(\\.\\./|%2e%2e%2f|%2e%2e/)") { set $deployra_block 1; }
if ($query_string ~* "(<|%3C).*script.*(>|%3E)") { set $deployra_block 1; }
if ($query_string ~* "union.*select.*\\(") { set $deployra_block 1; }
if ($query_string ~* "(GLOBALS|_REQUEST)(=|\\[|%[0-9A-Z]{0,2})") { set $deployra_block 1; }
if ($request_uri ~* "/(\\.git|\\.env|\\.svn|\\.hg)(/|$)") { set $deployra_block 1; }
if ($http_user_agent ~* "(sqlmap|nikto|masscan|zgrab|nmap)") { set $deployra_block 1; }
if ($deployra_block = 1) { return 403; }
""",
    "cache.conf": """proxy_cache_valid 200 302 10m;
proxy_cache_valid 404 1m;
proxy_cache deployra_cache;
proxy_cache_use_stale error timeout updating http_500 http_502 http_503 http_504;
add_header X-Deployra-Cache $upstream_cache_status;
""",
}

def deployra_page() -> str:
    """Kosmiczna strona „nieznany host” — dla odwiedzających, w stałym języku bramki (DEPLOYRA_LANG)."""
    return _cosmic_page("unknown_host", "404", "Edge Gateway · 404 Not Found")


def banned_page() -> str:
    """Strona dla zbanowanego adresu (403) — zamiast zerwania połączenia, które Cloudflare pokazuje jako błąd 520."""
    return _cosmic_page("banned", "403", "Deployra · 403 Forbidden")


# Strony hosta aplikacji. Leżą w plikach (`alias`), bo mają skrypty, a w `return` nginx podstawiałby `$` i liczył się limit długości.
# `X-Deployra-App` mówi skryptowi, że to nadal strona bramki; odpowiedź bez niego dała już aplikacja, więc można ją otworzyć.
_WAKE_SCRIPT = (
    "<div class='bar'><i></i></div>"
    "<noscript><img src='/__deployra/wake' alt='' width='1' height='1'><meta http-equiv='refresh' content='4'></noscript>"
    "<script>(function(){function ask(){fetch('/__deployra/wake',{method:'POST',cache:'no-store'}).then(function(r){"
    "if(r.headers.get('X-Deployra-App'))setTimeout(ask,1000);else location.reload()}).catch(function(){setTimeout(ask,2000)})}ask()})()</script>"
)
_RETRY_SCRIPT = (
    "<script>(function(){function ask(){fetch(location.href,{method:'HEAD',cache:'no-store'}).then(function(r){"
    "if(r.headers.get('X-Deployra-App'))setTimeout(ask,5000);else location.reload()}).catch(function(){setTimeout(ask,5000)})}"
    "setTimeout(ask,5000)})()</script>"
)
PAGES: dict[str, tuple[str, str, tuple[str, ...]]] = {  # nazwa → (kod w stopce, dodatek, nagłówki)
    "sleep": ("503", _WAKE_SCRIPT, ("Retry-After 5", "X-Deployra-App asleep")),
    "down": ("503", _RETRY_SCRIPT, ("Retry-After 10", "X-Deployra-App down")),
    "maintenance": ("503", _RETRY_SCRIPT, ("Retry-After 300", "X-Deployra-App maintenance")),
    "limited": ("429", "", ("Retry-After 5",)),
    "country": ("403", "", ()),
}


def page_html(name: str, text: str = "") -> str:
    code, extra, _ = PAGES[name]
    return _cosmic_page(name, code, "Deployra · " + code, html.escape(text).replace("\n", "<br>"), extra)


def _page_location(name: str, path: str) -> str:
    headers = "\n".join(f"    add_header {h} always;" for h in ('Cache-Control "no-store"', *PAGES[name][2]))
    return (
        f"location = /__deployra/{name}.html {{\n    internal;\n    auth_request off;\n    auth_basic off;\n    allow all;\n"
        f'    types {{ }}\n    default_type "text/html; charset=utf-8";\n{headers}\n    alias {path};\n}}'
    )


def pages_snippet(root: str = ROOT) -> str:
    return "\n".join(_page_location(name, f"{root}/snippets/page-{name}.html") for name in PAGES if name != "maintenance") + "\n"


def _cosmic_page(key: str, code: str, foot: str, text: str = "", extra: str = "") -> str:
    lang = i18n.default_language()
    title, usual = (i18n.server.raw(f"gw.{key}.{part}", lang).replace('"', "'") for part in ("title", "text"))
    text = text or usual
    return (
        f"<!DOCTYPE html><html lang='{lang}'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{title} · {code}</title>"
        f"<style>"
        f"body{{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#03050d;color:#e6e8ff;"
        f"font-family:system-ui,-apple-system,sans-serif;overflow:hidden;position:relative;"
        f"background-image:radial-gradient(circle at 50% 20%,rgba(139,92,246,0.22),transparent 45%),"
        f"radial-gradient(circle at 80% 80%,rgba(34,211,238,0.15),transparent 40%);}}"
        f".stars-layer{{position:fixed;top:-50%;left:-50%;width:200%;height:200%;pointer-events:none;}}"
        f".stars-1{{background-image:radial-gradient(1.2px 1.2px at 25px 35px,#fff,transparent),"
        f"radial-gradient(1.8px 1.8px at 120px 80px,#a5b4fc,transparent),"
        f"radial-gradient(1px 1px at 240px 190px,#c4b5fd,transparent),"
        f"radial-gradient(2px 2px at 320px 50px,#67e8f9,transparent),"
        f"radial-gradient(1.2px 1.2px at 450px 320px,#f472b6,transparent);"
        f"background-size:450px 450px;animation:driftSlow 80s linear infinite;}}"
        f".stars-2{{background-image:radial-gradient(1px 1px at 60px 140px,#e0e7ff,transparent),"
        f"radial-gradient(2px 2px at 180px 260px,#67e8f9,transparent),"
        f"radial-gradient(1.5px 1.5px at 350px 110px,#c084fc,transparent);"
        f"background-size:360px 360px;animation:driftFast 50s linear infinite;opacity:.75;}}"
        f"@keyframes driftSlow{{from{{transform:translate(0,0);}}to{{transform:translate(-300px,300px);}}}}"
        f"@keyframes driftFast{{from{{transform:translate(0,0);}}to{{transform:translate(250px,-250px);}}}}"
        f".card{{position:relative;z-index:1;background:rgba(10,13,30,0.8);backdrop-filter:blur(24px);-webkit-backdrop-filter:blur(24px);"
        f"border:1px solid rgba(139,92,246,0.3);border-radius:24px;padding:44px 32px;max-width:440px;width:90%;text-align:center;"
        f"box-shadow:0 20px 60px rgba(0,0,0,0.8),0 0 50px rgba(139,92,246,0.18);}}"
        f".planet-logo{{display:block;margin:0 auto 16px;filter:drop-shadow(0 0 24px rgba(139,92,246,0.6));}}"
        f".orbit-spin{{animation:spin 16s linear infinite;transform-origin:32px 32px;}}"
        f"@keyframes spin{{to{{transform:rotate(360deg);}}}}"
        f"h1{{font-size:1.85rem;font-weight:800;margin:12px 0 8px;"
        f"background:linear-gradient(135deg,#ffffff 40%,#c4b5fd 80%,#67e8f9 100%);"
        f"-webkit-background-clip:text;-webkit-text-fill-color:transparent;letter-spacing:-.02em;}}"
        f"p{{color:#94a3b8;font-size:.95rem;line-height:1.5;margin:0 0 20px;}}"
        f".foot{{font-size:.8rem;color:#64748b;border-top:1px solid rgba(255,255,255,0.06);padding-top:16px;margin-top:8px;}}"
        + (".bar{height:4px;border-radius:4px;overflow:hidden;background:rgba(255,255,255,.08);margin:0 0 20px}"
           ".bar i{display:block;height:100%;width:35%;border-radius:4px;background:linear-gradient(90deg,#8b5cf6,#22d3ee);animation:slide 1.6s ease-in-out infinite}"
           "@keyframes slide{0%{transform:translateX(-100%)}100%{transform:translateX(290%)}}" if "class='bar'" in extra else "")
        + f"@media (prefers-reduced-motion:reduce){{.stars-1,.stars-2,.orbit-spin,.bar i{{animation:none;}}}}"
        f"</style></head>"
        f"<body>"
        f"<div class='stars-layer stars-1'></div><div class='stars-layer stars-2'></div>"
        f"<div class='card'>"
        f"<svg viewBox='0 0 64 64' width='96' height='96' fill='none' xmlns='http://www.w3.org/2000/svg' aria-hidden='true' class='planet-logo'>"
        f"<defs>"
        f"<radialGradient id='planet' cx='38%' cy='32%' r='70%'>"
        f"<stop offset='0' stop-color='#f0abfc'/><stop offset='0.45' stop-color='#8b5cf6'/><stop offset='1' stop-color='#1e1b4b'/>"
        f"</radialGradient>"
        f"<linearGradient id='ring' x1='0' y1='0' x2='1' y2='0'>"
        f"<stop offset='0' stop-color='#22d3ee' stop-opacity='0.15'/><stop offset='0.5' stop-color='#22d3ee'/><stop offset='1' stop-color='#f472b6' stop-opacity='0.2'/>"
        f"</linearGradient>"
        f"</defs>"
        f"<circle cx='32' cy='32' r='15' fill='url(#planet)'/>"
        f"<ellipse cx='32' cy='33' rx='27' ry='8.5' stroke='url(#ring)' stroke-width='2.2' transform='rotate(-18 32 32)'/>"
        f"<g class='orbit-spin'><circle cx='58' cy='24' r='2.6' fill='#67e8f9'/></g>"
        f"</svg>"
        f"<h1>{title}</h1>"
        f"<p>{text}</p>{extra}"
        f"<div class='foot'>{foot}</div>"
        f"</div></body></html>"
    )


def _ban_check(root: str) -> str:
    """Zbanowany adres: 418 → nazwana lokalizacja ze stroną 403 (pomija przepisywanie serwera, więc bez pętli)."""
    return f"if ($deployra_ban) {{\n    return 418;\n}}\ninclude {root}/snippets/banned.conf;"


def banned_snippet() -> str:
    return (
        "# Zbanowany adres: strona 403 zamiast zerwania połączenia (Cloudflare pokazywał wtedy 520)\n"
        "error_page 418 = @deployra_banned;\n"
        "location @deployra_banned {\n"
        "    default_type text/html;\n"
        '    add_header Cache-Control "no-store" always;\n'
        f'    return 403 "{banned_page()}";\n'
        "}\n"
    )


ALT_SVC = "add_header Alt-Svc 'h3=\":443\"; ma=86400' always;"  # ogłoszenie HTTP/3 dla klientów (tylko blok 443)


def _ind(text: str, level: int = 1) -> str:
    pad = "    " * level
    return "\n".join(pad + line if line.strip() else "" for line in text.strip("\n").splitlines())


def _listen(port: int, ipv6: bool, extra: str = "", default: bool = False) -> list[str]:
    suffix = (" default_server" if default else "") + (f" {extra}" if extra else "")
    lines = [f"listen {port}{suffix};"]
    if ipv6:
        lines.append(f"listen [::]:{port}{suffix};")
    return lines


def _upstream_url(up: Upstream) -> str:
    host = f"[{up.host}]" if ":" in up.host else up.host
    return f"{up.scheme}://{host}:{up.port}{up.path}"


def _deployra_lines(auth: PanelAuth | None, free: str = "") -> list[str]:
    """Logowanie Deployra: podrzędne żądanie do panelu; 401 przekierowuje do logowania."""
    if auth is None:  # panel nieosiągalny dla bramki: zamknięte, a nie otwarte
        return [f"if ({free} = 0) {{\n    return 503;\n}}"] if free else ["return 503;"]
    return [
        "auth_request /__deployra_auth;",
        "auth_request_set $deployra_user $upstream_http_x_deployra_user;",
        "error_page 401 = @deployra_login;",
    ]


def _auth_locations(auth: PanelAuth, root: str, free: str = "") -> str:
    """Wewnętrzne lokalizacje logowania Deployra (raz na serwer): sprawdzenie, callback tokenu i przekierowanie."""
    if auth.base and auth.gw_token:
        return _auth_locations_v2(auth, root, free)
    return "\n".join(
        [
            "location = /__deployra_auth {",
            "    internal;",
            *_free_pass(free),
            f"    proxy_pass {auth.verify};",
            "    proxy_method GET;",
            "    proxy_pass_request_body off;",
            '    proxy_set_header Content-Length "";',
            "    proxy_set_header Host $host;",
            "    proxy_set_header X-Deployra-Host $host;",
            "    proxy_set_header X-Original-URI $request_uri;",
            "    proxy_set_header Cookie $http_cookie;",
            "}",
            "location = /__deployra_auth/callback {",
            "    auth_request off;",
            f"    proxy_pass {auth.callback};",
            f"    include {root}/snippets/proxy.conf;",
            "}",
            # rd: bez query string (nginx nie koduje &), panel sprawdza, czy host należy do listy z logowaniem
            "location @deployra_login {",
            f"    return 302 {auth.login}?next=/auth/forward/start?rd=$scheme://$host$uri;",
            "}",
        ]
    )


def _free_pass(free: str) -> list[str]:
    """Adres otwarty na liście: odpowiada sama bramka, panel nie dostaje nawet pytania."""
    return [f"    if ({free}) {{", "        return 204;", "    }"] if free else []


def _auth_locations_v2(auth: PanelAuth, root: str, free: str = "") -> str:
    """Lista dostępu 2.0: strona logowania na samym hoście aplikacji (/__deployra_auth/…), przekazywana do panelu przez
    tunel. Panel przyjmuje te żądania tylko z tokenem bramki i dopiero wtedy ufa X-Real-IP (limity, bany)."""
    gw = f'proxy_set_header X-Deployra-Gw "{auth.gw_token}";'
    return "\n".join(
        [
            "location = /__deployra_auth {",
            "    internal;",
            *_free_pass(free),
            # v=2: panel wie, że bramka ukryje klucz dostępu przed aplikacją
            f"    proxy_pass {auth.base}/auth/forward?v=2;",
            "    proxy_method GET;",
            "    proxy_pass_request_body off;",
            '    proxy_set_header Content-Length "";',
            "    proxy_set_header Host $host;",
            "    proxy_set_header X-Deployra-Host $host;",
            "    proxy_set_header X-Original-URI $request_uri;",
            # za Cloudflare i tunelem gość ma HTTPS, choć tu dochodzi HTTP; bez tego ciasteczko logowania nie byłoby „Secure”
            "    proxy_set_header X-Forwarded-Proto $deployra_xfp;",
            "    proxy_set_header Cookie $http_cookie;",
            "    proxy_set_header X-Real-IP $remote_addr;",
            f"    {gw}",
            "}",
            "location ^~ /__deployra_auth/ {",
            "    auth_request off;",
            "    auth_basic off;",
            "    client_max_body_size 64k;",
            f"    proxy_pass {auth.base}/auth/forward/;",
            f"    include {root}/snippets/proxy.conf;",
            "    proxy_set_header X-Forwarded-Proto $deployra_xfp;",
            "    proxy_set_header X-Deployra-Host $host;",
            '    proxy_set_header X-Deployra-User "";',
            f"    {gw}",
            "}",
            # rd: sama ścieżka bez query (mapa $deployra_rd w nginx.conf) — nginx nie koduje znaków w adresie powrotu
            "location @deployra_login {",
            '    add_header Cache-Control "no-store" always;',
            "    types { }",
            '    default_type "text/plain; charset=utf-8";',
            # program ze złym kluczem dostaje 401, a nie stronę logowania z kodem 200
            f'    if ($deployra_keyed) {{\n        return 401 "{_text("bad_access_key")}";\n    }}',
            "    return 302 /__deployra_auth/login?rd=$deployra_rd;",
            "}",
        ]
    )


def _text(key: str) -> str:
    return i18n.server.raw(f"gw.{key}", i18n.default_language()).replace('"', "'")


def _map(source: str, var: str, rows: list[str]) -> str:
    return f"map {source} {var} {{\n{_ind(chr(10).join(rows))}\n}}"


def _regex(pattern: str) -> str:
    """Wyrażenie w pliku nginx: w cudzysłowie, a tam odwrotny ukośnik trzeba podwoić."""
    return '"~' + pattern.replace("\\", "\\\\") + '"'


def _without(source: str, var: str, name: str, sep: str, space: str = "") -> str:
    """Mapa, która z listy `a=1{sep}b=2` (parametry adresu, ciasteczka) wyjmuje jeden wpis `name`."""
    return _map(source, var, [
        f"default {source};",
        f'{_regex(f"^{name}=[^{sep}]*(?:{sep}{space}(?<dpl_rest>.*))?$")} $dpl_rest;',
        f'{_regex(f"^(?<dpl_before>.+){sep}{space}{name}=[^{sep}]*(?<dpl_after>{sep}.*)?$")} "$dpl_before$dpl_after";',
    ])  # fmt: skip


def login_maps() -> str:
    """Zmienne hostów z logowaniem: klucz i ciasteczko logowania są dla bramki i panelu, aplikacja ma ich nie widzieć."""
    session = "(?:__Host-dpl_fs|dpl_fs|dpl_fwd)"
    return "\n".join([
        "# Deployra: logowanie przed aplikacjami",
        _map('"$http_x_deployra_key $request_uri"', "$deployra_keyed", ["default 0;", f'{_regex("^[^ ]")} 1;', f'{_regex("[?&]dpl_key=")} 1;']),
        _without("$args", "$deployra_args", "dpl_key", "&"),
        # trzy razy, bo przeglądarka może mieć ciasteczko w każdej z trzech wersji
        _without("$http_cookie", "$deployra_cookie1", session, ";", " *"),
        _without("$deployra_cookie1", "$deployra_cookie2", session, ";", " *"),
        _without("$deployra_cookie2", "$deployra_cookie", session, ";", " *"),
    ]) + "\n"  # fmt: skip


def _cdn_headers(acl: AccessList | None) -> list[str]:
    """Strony z listą dostępu Cloudflare (i inny CDN) nie może zapamiętać, bo z pamięci dostałby ją każdy, bez logowania."""
    if not _restricted(acl):
        return []
    value = _var(acl, "cdn") if acl.open_paths else '"no-store"'
    return [f"add_header {name} {value} always;" for name in ("CDN-Cache-Control", "Cloudflare-CDN-Cache-Control")]


def _var(acl: AccessList, name: str) -> str:
    return f"$deployra_{name}_{acl.id}"


def _restricted(acl: AccessList | None) -> bool:
    """Lista kogoś wpuszcza, a reszcie odmawia. Same zakazy przy „allow all” to dalej strona publiczna."""
    return acl is not None and bool(acl.users or acl.deployra_login or (acl.clients and not any(c.address == "all" and c.directive == "allow" for c in acl.clients)))


def _login(acl: AccessList) -> bool:
    return bool(acl.users or acl.deployra_login)


def _free(acl: AccessList) -> str:
    """Zmienna „nie pytaj o logowanie”: otwarty adres, a przy „wystarczy jeden warunek” także dozwolone IP."""
    return _var(acl, "free" if acl.clients and acl.satisfy_any else "open") if acl.open_paths else ""


def access_vars(acl: AccessList) -> str:
    """Zmienne listy z otwartymi adresami (poziom http). Takie adresy mają omijać całą listę, a `allow`/`deny` w nginx nie
    da się wyłączyć dla części adresów, więc reguły IP przepisujemy na zmienne, w tej samej kolejności: decyduje pierwsza pasująca."""
    is_open = _var(acl, "open")
    out = [f"# Deployra: lista dostępu #{acl.id}"]
    # X-Original-URL i X-Rewrite-URL podmieniają adres w niektórych frameworkach, więc z nimi nic nie jest otwarte
    out.append(_map('"$http_x_original_url$http_x_rewrite_url $request_uri"', is_open,
                    ["default 0;", f'{_regex("^ " + openpaths.UNSAFE)} 0;', *(f'{_regex("^ " + openpaths.regex(p))} 1;' for p in acl.open_paths)]))  # fmt: skip
    if acl.clients:
        names, rows, default = [], [], 0
        for i, client in enumerate(acl.clients):
            allowed = int(client.directive == "allow")
            if client.address == "all":
                default = allowed
                break
            names.append(var := _var(acl, f"ip{i}"))
            out.append(f"geo {var} {{\n    default 0;\n    {client.address} 1;\n}}")
            rows.append(f'"~^{"0" * i}1" {allowed};')
        out.append(_map(f'"{"".join(names) or "-"}"', _var(acl, "ip"), [f"default {default};", *rows]))
        pair = f'"{is_open}{_var(acl, "ip")}"'
        out.append(_map(pair, _var(acl, "free"), ["default 1;", '"00" 0;']))
        out.append(_map(pair, _var(acl, "stop"), ["default 0;", '"00" 1;']))
    if acl.users:
        out.append(_map(_free(acl), _var(acl, "realm"), ['default "Dostep chroniony";', "1 off;"]))
        out.append(_map(is_open, _var(acl, "authorization"), ['default "";', "1 $http_authorization;"]))
    out.append(_map(is_open, _var(acl, "cdn"), ['default "no-store";', '1 "";']))
    return "\n".join(out) + "\n"


def _access_lines(acl: AccessList | None, root: str, auth: PanelAuth | None = None) -> list[str]:
    if acl is None:
        return []
    lines = []
    free = _free(acl)
    if acl.users:
        realm = _var(acl, "realm") if free else '"Dostep chroniony"'
        lines += [f"auth_basic {realm};", f"auth_basic_user_file {root}/access/{acl.id}.htpasswd;"]
        if not acl.pass_auth:
            lines.append(f"proxy_set_header Authorization {_var(acl, 'authorization') if free else chr(34) * 2};")
    if acl.open_paths:
        if acl.clients and not (acl.satisfy_any and _login(acl)):
            lines.append(f"if ({_var(acl, 'stop')}) {{\n    return 403;\n}}")
    else:
        for client in acl.clients:
            lines.append(f"{client.directive} {client.address};")
        if acl.clients and not any(c.address == "all" for c in acl.clients):
            lines.append("deny all;")
    if acl.deployra_login:
        lines += _deployra_lines(auth, free)
    if _login(acl) and acl.clients:
        lines.append(f"satisfy {'any' if acl.satisfy_any else 'all'};")
    return lines


def _gate_lines(site: Site) -> list[str]:
    """Co zatrzymuje żądanie, zanim dojdzie do aplikacji: kraj, przerwa techniczna, limit zapytań. Kody 451 i 521 są tylko
    wewnętrzne, dzięki nim odmowa listy dostępu (403) nie wygląda jak blokada kraju, a przerwa jak błąd aplikacji."""
    lines = []
    guard = site.guard
    if guard and guard.countries:
        lines += [f"if ($deployra_geo_{site.id}) {{\n    return 451;\n}}", "error_page 451 =403 /__deployra/country.html;"]
    if site.maintenance:
        lines.append("set $deployra_pause 1;")
        if site.maintenance.ip:
            lines.append(f'if ($remote_addr = "{site.maintenance.ip}") {{\n    set $deployra_pause 0;\n}}')
        lines += ["if ($deployra_pause) {\n    return 521;\n}", "error_page 521 =503 /__deployra/maintenance.html;"]
    if guard and guard.rate:
        burst = f" burst={guard.burst} nodelay" if guard.burst else ""
        lines += [f"limit_req zone=deployra_site_{site.id}{burst};", "limit_req_status 429;", "error_page 429 /__deployra/limited.html;"]
    return lines


def _sleep_locations(site: Site, acl_lines: list[str], public: bool = False) -> str:
    """Uśpiona aplikacja: strona budzenia zamiast proxy. `try_files` działa po liście dostępu (inaczej niż `return`),
    więc aplikacji za logowaniem nie obudzi nikt obcy. `public`: lista ma otwarte adresy, więc budzi ją też gość bez konta."""
    gate = _gate_lines(site)
    wake = [*gate, *([] if public else acl_lines), "try_files /__deployra_none @deployra_noted;"]
    page = [*gate, *acl_lines, "error_page 503 /__deployra/sleep.html;", "try_files /__deployra_none =503;"]
    noted = ['add_header Cache-Control "no-store" always;', "add_header X-Deployra-App asleep always;", "return 204;"]
    return "\n".join(f"location {path} {{\n{_ind(chr(10).join(body))}\n}}"
                     for path, body in (("= /__deployra/wake", wake), ("@deployra_noted", noted), ("/", page)))  # fmt: skip


def _proxy_location(path: str, up: Upstream, site: Site, acl_lines: list[str], advanced: str = "", headers: list[str] = ()) -> str:
    body = [f"proxy_pass {_upstream_url(up)};", f"include {ROOT}/snippets/proxy.conf;", *_gate_lines(site)]
    if "error_page" not in site.advanced + advanced:  # własne strony błędów z pola „nginx” mają pierwszeństwo
        body.append("error_page 502 504 =503 /__deployra/down.html;")  # 503, bo treść 502 i 504 Cloudflare podmienia na swoją
        # za wspólnym wejściem węzła 502 daje dopiero nginx węzła; przechwycenie objęłoby też 401 i 429 aplikacji, więc nie z logowaniem i limitem
        if INGRESS_HEADER in advanced and not any(code in line for line in body + acl_lines for code in ("error_page 401", "error_page 429")):
            body.append("proxy_intercept_errors on;")
    body.append(f"proxy_set_header X-Forwarded-Proto {'$deployra_xfp' if site.trust_forwarded_proto else '$scheme'};")
    # Upgrade zawsze (mapa daje pusty Connection dla zwykłych żądań) — terminal i SSE panelu działają bez zaznaczania „websockets”
    body += ["proxy_set_header Upgrade $http_upgrade;", "proxy_set_header Connection $connection_upgrade;"]
    if up.scheme == "https":
        body += ["proxy_ssl_server_name on;", "proxy_ssl_name $host;"]
    if site.caching:
        body.append(f"include {ROOT}/snippets/cache.conf;")
        login = "$deployra_user" if any(line.startswith("auth_request ") for line in acl_lines) else ""
        if (login or any(line.startswith("auth_basic ") for line in acl_lines)) and "proxy_cache_key" not in advanced:
            body.append(f'proxy_cache_key "$scheme$proxy_host$request_uri $remote_user {login}";')  # strona jednej osoby nie trafi do drugiej
        if login:
            body += ["proxy_cache_bypass $deployra_keyed;", "proxy_no_cache $deployra_keyed;"]  # klucz z adresu nie zostaje na dysku
    if site.caching or "add_header" in advanced:  # add_header w lokacji zastępuje wszystkie z bloku serwera, więc je powtarzamy
        body += list(headers)
    body += acl_lines
    text = f"location {path} {{\n{_ind(chr(10).join(body))}"
    if advanced.strip():
        text += "\n" + _ind(advanced)
    return text + "\n}"


def _site_body(site: Site, acl: AccessList | None, root: str, auth: PanelAuth | None = None, headers: list[str] = ()) -> str:
    parts = []
    acl_lines = _access_lines(acl, root, auth)
    login = acl is not None and acl.deployra_login and site.kind != "dead" and auth is not None
    if login:
        parts.append(_auth_locations(auth, root, _free(acl)))
        parts.append("if ($arg_dpl_key) {\n    set $args $deployra_args;\n}")
    if site.kind != "dead":
        parts += (cdn := _cdn_headers(acl))
        headers = [*headers, *cdn]
    if site.kind == "proxy":
        parts.append(f"client_max_body_size {site.max_body_mb}m;")
        if site.block_exploits:
            parts.append(f"include {root}/snippets/block-exploits.conf;")
        assert site.upstream is not None
        if site.advanced.strip():
            parts.append(site.advanced.strip())
        parts.append(f"include {root}/snippets/pages.conf;")
        if site.maintenance:
            parts.append(_page_location("maintenance", f"{root}/{maintenance_file(site)}"))
        if site.asleep:
            return "\n".join([*parts, _sleep_locations(site, acl_lines, acl is not None and bool(acl.open_paths))])
        # nagłówek z loginem tylko przy proxy_pass; bez logowania czyścimy go, żeby klient nie mógł go podrobić
        proxy_acl = acl_lines + [f"proxy_set_header X-Deployra-User {'$deployra_user' if login else chr(34) * 2};"]
        if login:
            proxy_acl += ['proxy_set_header X-Deployra-Key "";', "proxy_set_header Cookie $deployra_cookie;"]
        custom_paths = {loc.path for loc in site.locations}
        if "/" not in custom_paths:
            parts.append(_proxy_location("/", site.upstream, site, proxy_acl, headers=list(headers)))
        for loc in site.locations:
            parts.append(_proxy_location(loc.path, loc.upstream, site, proxy_acl, loc.advanced, list(headers)))
    elif site.kind == "redirect":
        assert site.redirect is not None
        r = site.redirect
        scheme = "$scheme" if r.scheme == "auto" else r.scheme
        target = f"{scheme}://{r.domain}" + ("$request_uri" if r.preserve_path else "")
        if site.block_exploits:
            parts.append(f"include {root}/snippets/block-exploits.conf;")
        if site.advanced.strip():
            parts.append(site.advanced.strip())
        parts.append(f"location / {{\n{_ind(chr(10).join(acl_lines + [f'return {r.code} {target};']))}\n}}")
    else:  # dead
        if site.advanced.strip():
            parts.append(site.advanced.strip())
        parts.append("location / {\n    return 404;\n}")
    return "\n".join(parts)


def maintenance_file(site: Site) -> str:
    return f"http/site-{site.id}-maintenance.html"


def _site_zones(site: Site) -> list[str]:
    """Dyrektywy poziomu http należące do hosta: strefa limitu zapytań i decyzja o kraju."""
    guard, lines = site.guard, []
    if site.kind != "proxy" or not guard:
        return lines
    if guard.rate:
        lines.append(f"limit_req_zone $binary_remote_addr zone=deployra_site_{site.id}:5m rate={guard.rate}r/s;")
    if guard.countries:
        listed, others = (1, 0) if guard.country_mode == "block" else (0, 1)
        rows = [f"default {others};", 'LAN 0;', *(f"{code} {listed};" for code in guard.countries)]
        lines.append(f"map $deployra_country $deployra_geo_{site.id} {{\n{_ind(chr(10).join(rows))}\n}}")
    return lines


def render_site(
    site: Site, acl: AccessList | None, cert_ready: bool, ipv6: bool, root: str = ROOT, auth: PanelAuth | None = None, http3: bool = False
) -> str:
    """`http3` = nginx ma moduł HTTP/3; listen quic tylko gdy host ma opcję, certyfikat i moduł są na miejscu."""
    names = " ".join(site.domains)
    out = ["\n".join([f"# Deployra: {site.kind} #{site.id} — {names}", *_site_zones(site)])]
    quic = http3 and site.http3 and cert_ready and site.cert_id is not None
    body = _site_body(site, acl, root, auth)
    http_lines = _listen(80, ipv6) + [f"server_name {names};", _ban_check(root), f"include {root}/snippets/acme.conf;"]
    if cert_ready and site.ssl_forced:
        if site.trust_forwarded_proto:
            http_lines.append(
                'if ($deployra_xfp != "https") {\n'
                '    set $deployra_redirect_https 1;\n'
                '}\n'
                'if ($request_uri ~* "^/\\.well-known/acme-challenge/") {\n'
                '    set $deployra_redirect_https 0;\n'
                '}\n'
                'if ($deployra_redirect_https = 1) {\n'
                '    return 301 https://$host$request_uri;\n'
                '}'
            )
            http_lines.append(body)
        else:
            http_lines.append("location / {\n    return 301 https://$host$request_uri;\n}")
    else:
        http_lines.append(body)
    out.append("server {\n" + _ind("\n".join(http_lines)) + "\n}")
    if cert_ready and site.cert_id is not None:
        tls = _listen(443, ipv6, "ssl")
        if site.http2:
            tls.append("http2 on;")
        if quic:  # reuseport jest tylko na serwerze domyślnym (nginx przyjmuje go raz na adres:port)
            tls += _listen(443, ipv6, "quic") + ["http3 on;"]
        tls += [
            f"server_name {names};",
            _ban_check(root),
            f"include {root}/snippets/acme.conf;",
            f"ssl_certificate /etc/deployra/certs/{site.cert_id}/fullchain.pem;",
            f"ssl_certificate_key /etc/deployra/certs/{site.cert_id}/privkey.pem;",
            f"include {root}/snippets/ssl.conf;",
        ]
        headers = [ALT_SVC] if quic else []
        if site.hsts:
            headers.append(f'add_header Strict-Transport-Security "max-age=63072000{"; includeSubDomains" if site.hsts_subdomains else ""}" always;')
        tls += [*headers, _site_body(site, acl, root, auth, headers)]
        out.append("server {\n" + _ind("\n".join(tls)) + "\n}")
    return "\n\n".join(out) + "\n"


def render_bans(bans: list[str]) -> str:
    """Zmienna $deployra_ban (1 = zbanowany) — plik ładuje się przed serwerami (00-bans < 00-default)."""
    lines = ["# Deployra: zbanowane adresy", "geo $deployra_ban {", "    default 0;"]
    lines += [f"    {net} 1;" for net in bans]
    return "\n".join(lines + ["}"]) + "\n"


PRIVATE = ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "::1/128", "fc00::/7", "fe80::/10")


def render_countries(networks: dict[str, list[str]]) -> str:
    """Zmienna $deployra_country: kod kraju z listy, `LAN` dla sieci prywatnych (te wchodzą zawsze), inaczej pusta."""
    lines = ["# Deployra: kraje adresów (tylko te, których używają hosty)", "geo $deployra_country {", '    default "";']
    lines += [f"    {net} LAN;" for net in PRIVATE]
    lines += [f"    {net} {code};" for code, nets in networks.items() for net in nets]
    return "\n".join(lines + ["}"]) + "\n"


def render_stream(stream: Stream, ipv6: bool, bans: list[str] = ()) -> str:
    host = f"[{stream.upstream_host}]" if ":" in stream.upstream_host else stream.upstream_host
    out = [f"# Deployra: stream #{stream.id} — :{stream.listen_port} → {host}:{stream.upstream_port}"]
    for proto, enabled in (("", stream.tcp), (" udp", stream.udp)):
        if enabled:
            lines = _listen(stream.listen_port, ipv6, proto.strip()) + [f"deny {net};" for net in bans]
            lines.append(f"proxy_pass {host}:{stream.upstream_port};")
            out.append("server {\n" + _ind("\n".join(lines)) + "\n}")
    return "\n\n".join(out) + "\n"


CUSTOM_FILE, CUSTOM_URI = "http/default-page.html", "/__deployra_404.html"  # własna strona dla nieznanych hostów


def render_default(ipv6: bool, page: str, root: str = ROOT, default_upstream: Upstream | None = None, quic: bool = False,
                   custom: bool = False) -> str:  # fmt: skip
    extra = ""
    if custom:  # treść w osobnym pliku: w `return` nginx podstawiałby zmienne ze znaków $
        body = "return 404;"
        extra = (
            f"\n    error_page 404 {CUSTOM_URI};\n    location = {CUSTOM_URI} {{\n        internal;\n        types {{ }}\n"
            f'        default_type "text/html; charset=utf-8";\n        add_header Cache-Control "no-store" always;\n'
            f"        alias {root}/{CUSTOM_FILE};\n    }}"
        )
    elif page == "passthrough" and default_upstream:
        target_url = _upstream_url(default_upstream)
        body = (
            f"include {root}/snippets/proxy.conf;\n"
            f"        proxy_pass {target_url};"
        )
    elif page == "deployra":
        body = f"default_type text/html;\n        return 404 \"{deployra_page()}\";"
    else:
        body = "return 404;"
    http = _listen(80, ipv6, default=True) + ["server_name _;", _ban_check(root), f"include {root}/snippets/acme.conf;"]
    https = _listen(443, ipv6, "ssl", default=True)
    if quic:  # UDP: nieznany SNI trafia tu i dostaje odrzucenie, zamiast certyfikatu pierwszego hosta
        https += _listen(443, ipv6, "quic reuseport", default=True)
    https += ["server_name _;", "ssl_reject_handshake on;"]
    return (
        "# Deployra: serwer domyślny\n"
        "server {\n" + _ind("\n".join(http)) + f"{extra}\n    location / {{\n        {body}\n    }}\n}}\n\n"
        "server {\n" + _ind("\n".join(https)) + "\n}\n"
    )


def render(
    state: ProxyState, cert_ready: Callable[[int], bool], ipv6: bool, root: str = ROOT, bans: list[str] = (), http3: bool = False,
    networks: Callable[[list[str]], dict[str, list[str]] | None] = lambda codes: None,
) -> dict[str, str]:  # fmt: skip
    """Zwraca {ścieżka względna: treść} dla katalogów http/, stream/, access/. `networks` daje sieci krajów; bez nich
    (baza jeszcze się pobiera) hosty działają bez blokady krajów, bo „tylko z Polski” zamknęłoby stronę dla wszystkich."""
    acls = {acl.id: acl for acl in state.access_lists}
    # serwer domyślny dostaje listen quic (z reuseport) tylko wtedy, gdy któryś host faktycznie ma HTTP/3
    quic = http3 and any(s.enabled and s.http3 and s.cert_id is not None and cert_ready(s.cert_id) for s in state.sites)
    files: dict[str, str] = {
        "http/00-bans.conf": render_bans(list(bans)),
        "http/00-default.conf": render_default(ipv6, state.default_page, root, state.default_upstream, quic=quic, custom=bool(state.default_html)),
    }
    if state.default_html:
        files[CUSTOM_FILE] = state.default_html
    access = [login_maps()] if any(acl.deployra_login for acl in state.access_lists) else []
    access += [access_vars(acl) for acl in state.access_lists if acl.open_paths]
    if access:
        files["http/00-access.conf"] = "\n".join(access)
    codes = sorted({c for site in state.sites if site.enabled and site.kind == "proxy" and site.guard for c in site.guard.countries})
    nets = networks(codes) if codes else None
    if nets is not None:
        files["http/00-geo.conf"] = render_countries(nets)
    for site in state.sites:
        if not site.enabled:
            continue
        if nets is None and site.guard and site.guard.countries:
            site = site.model_copy(update={"guard": site.guard.model_copy(update={"countries": []})})
        if site.maintenance and site.kind == "proxy":
            files[maintenance_file(site)] = page_html("maintenance", site.maintenance.text)
        acl = acls.get(site.access_list_id) if site.access_list_id is not None else None
        ready = site.cert_id is not None and cert_ready(site.cert_id)
        files[f"http/site-{site.id}.conf"] = render_site(site, acl, ready, ipv6, root, state.panel_auth, http3=http3)
    for stream in state.streams:
        if stream.enabled:
            files[f"stream/stream-{stream.id}.conf"] = render_stream(stream, ipv6, list(bans))
    for acl in state.access_lists:
        if acl.users:
            files[f"access/{acl.id}.htpasswd"] = "".join(f"{u.username}:{u.htpasswd}\n" for u in acl.users)
    return files


def write_snippets(nginx_dir: Path) -> None:
    snippets = nginx_dir / "snippets"
    snippets.mkdir(parents=True, exist_ok=True)
    pages = {f"page-{name}.html": page_html(name) for name in PAGES if name != "maintenance"}
    for name, content in {**SNIPPETS, "banned.conf": banned_snippet(), "pages.conf": pages_snippet(), **pages}.items():
        (snippets / name).write_text(content, encoding="utf-8")
