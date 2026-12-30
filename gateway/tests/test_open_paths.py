"""Adresy bez logowania i klucze na bramce. Pierwsza część czyta wygenerowane mapy, druga stawia prawdziwy nginx z aplikacją
i atrapą panelu: `/` jest zamknięte, a `/public/link` otwarte."""

from __future__ import annotations

import http.client
import os
import re
import shutil
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from deployra_common.schemas import AccessClient, AccessList, AccessUser, PanelAuth, ProxyState, Site
from deployra_gateway import nginx_driver
from deployra_gateway.analytics import SyslogReceiver

HOST = "app.example.com"
TOKEN = "a" * 48
OPEN = ["/public/link", "/film/*", "/api/*/podglad"]


def panel(port: int = 8080) -> PanelAuth:
    base = f"http://127.0.0.1:{port}"
    return PanelAuth(verify=f"{base}/auth/forward", callback=f"{base}/auth/forward/callback", login="https://panel.example.com/login",
                     base=base, gw_token=TOKEN)  # fmt: skip


def state(acl: AccessList, app: int = 3000, auth: int = 8080, **site) -> ProxyState:
    host = Site(id=1, domains=[HOST], upstream={"host": "127.0.0.1", "port": app}, access_list_id=acl.id, **site)
    return ProxyState(sites=[host], access_lists=[acl], panel_auth=panel(auth))


def files(acl: AccessList, **site) -> dict[str, str]:
    return nginx_driver.render(state(acl, **site), lambda cid: False, ipv6=False)


# --- wygenerowane mapy -------------------------------------------------------------------------------------------


def lookup(conf: str, var: str, text: str) -> str:
    """Wynik mapy nginx: pierwszy pasujący wiersz, a w nim podstawione grupy wyrażenia."""
    body = re.search(r"^map .+ " + re.escape(var) + r" \{\n(.*?)\n\}", conf, re.S | re.M).group(1)
    for row in body.splitlines()[1:]:
        key, value = re.fullmatch(r'\s*"(.*)" (\S+|".*");', row).groups()
        pattern = key.replace("\\\\", "\\")[1:].replace("(?<", "(?P<")
        if match := re.search(pattern, text):
            return re.sub(r"\$(\w+)", lambda m: match.group(m[1]) or "", value.strip('"'))
    return text if var != "$deployra_open_3" else "0"


@pytest.mark.parametrize(("uri", "is_open"), [
    ("/public/link", "1"), ("/public/link?t=30", "1"), ("/film/a.mp4", "1"), ("/film/2026/b.mp4?x=/../", "1"), ("/api/7/podglad", "1"),
    ("/", "0"), ("/public", "0"), ("/public/link2", "0"), ("/public/link/x", "0"), ("/Public/link", "0"), ("/film", "0"),
    ("/api/7/8/podglad", "0"), ("/x?u=/public/link", "0"), ("/x/film/a", "0"),
    ("/film/../admin", "0"), ("/film/%2e%2e/admin", "0"), ("/film/..%2fadmin", "0"), ("/film//admin", "0"), ("/film/..;/admin", "0"),
    ("/film/%252e%252e/admin", "0"), ("/film/a%00", "0"), ("/film/\\..\\admin", "0"), ("/film/..", "0"), ("/film/a%3f", "0"),
])  # fmt: skip
def test_only_listed_addresses_are_open(uri, is_open):
    conf = files(AccessList(id=3, deployra_login=True, open_paths=OPEN))["http/00-access.conf"]
    assert lookup(conf, "$deployra_open_3", " " + uri) == is_open
    assert lookup(conf, "$deployra_open_3", "/admin " + uri) == "0"  # nagłówek X-Original-URL podmieniłby adres w aplikacji


@pytest.mark.parametrize(("before", "after"), [
    ("a=1", "a=1"), ("dpl_key=k", ""), ("dpl_key=k&b=2", "b=2"), ("a=1&dpl_key=k", "a=1"), ("a=1&dpl_key=k&b=2", "a=1&b=2"), ("xdpl_key=k", "xdpl_key=k"),
])  # fmt: skip
def test_key_is_cut_out_of_the_address(before, after):
    assert lookup(nginx_driver.login_maps(), "$deployra_args", before) == after


@pytest.mark.parametrize(("before", "after"), [
    ("a=1; b=2", "a=1; b=2"), ("__Host-dpl_fs=x", ""), ("a=1; __Host-dpl_fs=x; b=2", "a=1; b=2"),
    ("dpl_fwd=y; dpl_fs=z; a=1; __Host-dpl_fs=x", "a=1"), ("my_dpl_fs=1", "my_dpl_fs=1"),
])  # fmt: skip
def test_login_cookie_never_reaches_the_app(before, after):
    maps = nginx_driver.login_maps()
    for var in ("$deployra_cookie1", "$deployra_cookie2", "$deployra_cookie"):
        before = lookup(maps, var, before)
    assert before == after


def test_open_address_skips_every_kind_of_rule():
    acl = AccessList(id=3, open_paths=OPEN, users=[AccessUser(username="u", htpasswd="$apr1$x$y")], clients=[AccessClient(address="10.0.0.0/8")])
    out = files(acl)
    site, maps = out["http/site-1.conf"], out["http/00-access.conf"]
    assert "auth_basic $deployra_realm_3;" in site and "proxy_set_header Authorization $deployra_authorization_3;" in site
    assert "if ($deployra_stop_3) {\n            return 403;" in site and "satisfy all;" in site
    assert "allow 10.0.0.0/8;" not in site and "deny all;" not in site  # zamknęłyby też otwarte adresy
    assert "geo $deployra_ip0_3 {\n    default 0;\n    10.0.0.0/8 1;\n}" in maps


def test_ip_rules_keep_their_order():
    clients = [AccessClient(address="10.1.0.0/16", directive="deny"), AccessClient(address="10.0.0.0/8"), AccessClient(address="all", directive="deny")]
    maps = files(AccessList(id=3, open_paths=["/x"], clients=clients))["http/00-access.conf"]
    assert 'map "$deployra_ip0_3$deployra_ip1_3" $deployra_ip_3 {\n    default 0;\n    "~^1" 0;\n    "~^01" 1;\n}' in maps


def test_list_without_open_addresses_stays_as_it_was():
    acl = AccessList(id=3, deployra_login=True, clients=[AccessClient(address="10.0.0.0/8")], satisfy_any=True)
    out = files(acl)
    assert "allow 10.0.0.0/8;" in out["http/site-1.conf"] and "return 204;\n        }" not in out["http/site-1.conf"]
    assert "lista dostępu" not in out["http/00-access.conf"]


def test_protected_page_is_not_kept_by_a_cdn_or_shared_between_people():
    site = files(AccessList(id=3, deployra_login=True), caching=True)["http/site-1.conf"]
    assert site.count('add_header Cloudflare-CDN-Cache-Control "no-store" always;') == 2  # drugi raz w lokacji, bo cache.conf ma własny add_header
    assert 'proxy_cache_key "$scheme$proxy_host$request_uri $remote_user $deployra_user";' in site
    public = files(AccessList(id=3, clients=[AccessClient(address="10.0.0.1", directive="deny"), AccessClient(address="all")]))["http/site-1.conf"]
    assert "CDN-Cache-Control" not in public  # same zakazy: strona jest publiczna


def test_sleeping_app_can_be_woken_through_an_open_address():
    def wake(acl):
        conf = files(acl, asleep=True)["http/site-1.conf"]
        return conf[conf.index("location = /__deployra/wake"):conf.index("location @deployra_noted")]

    assert "auth_request" not in wake(AccessList(id=3, deployra_login=True, open_paths=OPEN))
    assert "auth_request" in wake(AccessList(id=3, deployra_login=True))


def test_key_from_the_address_is_not_kept_in_statistics():
    class Log:
        seen: list[dict] = []

        def ingest(self, record):
            self.seen.append(record)

    SyslogReceiver(Log()).datagram_received(b'<190>deployra: {"h":"a","r":"/v/a.mp4?x=1&dpl_key=dpl_key_tajne&y=2"}', None)
    assert Log.seen[0]["r"] == "/v/a.mp4?x=1&dpl_key=***&y=2"


# --- prawdziwy nginx ----------------------------------------------------------------------------------------------


class Stub(ThreadingHTTPServer):
    """Serwer testowy, który pamięta żądania. Atrapa panelu wpuszcza sesję `dpl_fs=ok` i klucz `dobry`."""

    def __init__(self, is_panel: bool) -> None:
        self.seen: list[tuple[str, str, http.client.HTTPMessage]] = []
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                stub.seen.append((self.command, self.path, self.headers))
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                user, status, body = "", 200, b"aplikacja"
                if is_panel and self.path.startswith("/auth/forward/"):
                    body = b"logowanie"
                elif is_panel:
                    if self.headers.get("X-Deployra-Key") == "dobry" or "dpl_key=dobry" in self.headers["X-Original-URI"]:
                        user = "(key)"
                    elif "dpl_fs=ok" in (self.headers.get("Cookie") or ""):
                        user = "ola"
                    status, body = (204 if user else 401), b""
                self.send_response(status)
                self.send_header("X-Deployra-User", user)
                if status != 204:
                    self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_POST = do_GET

            def log_message(self, *args) -> None:
                pass

        super().__init__(("127.0.0.1", 0), Handler)
        self.port = self.server_address[1]
        threading.Thread(target=self.serve_forever, daemon=True).start()


def free_port() -> int:
    server = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    server.server_close()
    return server.server_address[1]


@pytest.fixture
def gateway(tmp_path):
    binary = shutil.which("nginx") or next((p for p in ("/usr/sbin/nginx",) if os.path.exists(p)), None)
    if not binary:
        if os.environ.get("DEPLOYRA_TEST_NGINX"):
            pytest.fail("brak nginx, a DEPLOYRA_TEST_NGINX go wymaga")
        pytest.skip("brak nginx")
    app, auth, port, running = Stub(False), Stub(True), free_port(), []
    root = tmp_path.as_posix()

    def start(acl: AccessList, **site):
        out = nginx_driver.render(state(acl, app.port, auth.port, **site), lambda cid: False, ipv6=False)
        out = {name: body for name, body in out.items() if name != "http/00-default.conf"}
        nginx_driver.write_snippets(tmp_path)
        for folder in ("http", "stream", "access", "cache"):
            (tmp_path / folder).mkdir(exist_ok=True)
        base = (Path(__file__).parents[1] / "nginx" / "nginx.conf").read_text(encoding="utf-8")
        for old, new in ((r"^user nginx;", ""), (r"/var/run/nginx\.pid", f"{root}/nginx.pid"), (r"/var/log/nginx/error\.log", f"{root}/error.log"),
                         (r"/var/cache/nginx/deployra", f"{root}/cache"), (r"include /etc/nginx/mime\.types;", ""), (r"^stream \{.*?^\}", "")):  # fmt: skip
            base = re.sub(old, new, base, flags=re.M | re.S)
        temp = "".join(f"    {kind}_temp_path {root}/tmp-{kind};\n" for kind in ("client_body", "proxy", "fastcgi", "uwsgi", "scgi"))
        out["nginx.conf"] = base.replace("http {\n", "http {\n" + temp, 1)
        for path in [*out, *(f"snippets/{p.name}" for p in (tmp_path / "snippets").iterdir())]:
            text = out.get(path) or (tmp_path / path).read_text(encoding="utf-8")
            text = text.replace("/etc/nginx/deployra", root).replace("listen 80;", f"listen 127.0.0.1:{port};")
            (tmp_path / path).write_text(text, encoding="utf-8")
        args = [binary, "-p", root, "-c", f"{root}/nginx.conf"]
        check = subprocess.run([*args, "-t"], capture_output=True, text=True)
        assert check.returncode == 0, check.stderr
        running.append(subprocess.Popen([*args, "-g", "daemon off;"]))
        for _ in range(100):
            try:
                http.client.HTTPConnection("127.0.0.1", port, timeout=1).connect()
                break
            except OSError:
                time.sleep(0.05)

        def ask(path: str, method: str = "GET", body: bytes | None = None, **headers):
            app.seen.clear(), auth.seen.clear()
            client = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            client.request(method, path, body, {"Host": HOST, **{k.replace("_", "-"): v for k, v in headers.items()}})
            response = client.getresponse()
            response.text = response.read().decode()
            return response

        return ask

    start.app, start.panel = app, auth
    yield start
    for process in running:
        process.terminate()
        process.wait(10)
    app.shutdown(), auth.shutdown()


def test_nginx_closed_site_with_an_open_address(gateway):
    ask = gateway(AccessList(id=3, deployra_login=True, open_paths=OPEN))
    closed = ask("/")
    assert closed.status == 302 and closed.getheader("Location").endswith("/__deployra_auth/login?rd=/") and not gateway.app.seen
    assert closed.getheader("CDN-Cache-Control") is None or "no-store" in closed.getheader("CDN-Cache-Control")

    link = ask("/public/link?t=5", Authorization="Bearer aplikacji", Cookie="a=1")
    assert (link.status, link.text) == (200, "aplikacja") and not gateway.panel.seen  # panel nie dostał nawet pytania
    assert link.getheader("CDN-Cache-Control") is None
    method, path, headers = gateway.app.seen[0]
    assert (method, path, headers["Authorization"], headers["Cookie"]) == ("GET", "/public/link?t=5", "Bearer aplikacji", "a=1")
    assert ask("/film/a.mp4", "POST", b"x").status == 200  # każda metoda, np. webhook
    for path in ("/film/../", "/film/%2e%2e/admin", "/film/..;/admin", "/public/link/x", "/film//a"):
        assert ask(path).status in (302, 400) and not gateway.app.seen, path
    assert ask("/film/a", X_Original_URL="/admin").status == 302


def test_nginx_session_and_keys(gateway):
    ask = gateway(AccessList(id=3, deployra_login=True, open_paths=OPEN))
    page = ask("/x", Cookie="a=1; dpl_fs=ok; b=2")
    assert page.status == 200 and page.getheader("Cloudflare-CDN-Cache-Control") == "no-store"
    assert gateway.app.seen[0][2]["Cookie"] == "a=1; b=2" and gateway.app.seen[0][2]["X-Deployra-User"] == "ola"
    assert ask("/x", X_Deployra_Key="dobry").status == 200
    assert gateway.app.seen[0][2]["X-Deployra-Key"] is None and gateway.app.seen[0][2]["X-Deployra-User"] == "(key)"
    assert ask("/x?a=1&dpl_key=dobry&b=2").status == 200 and gateway.app.seen[0][1] == "/x?a=1&b=2"
    bad = ask("/x.mp4", X_Deployra_Key="zly")
    assert bad.status == 401 and bad.getheader("Content-Type").startswith("text/plain") and not gateway.app.seen
    assert ask("/x?dpl_key=zly").status == 401


def test_nginx_cache_is_separate_for_each_person(gateway):
    ask = gateway(AccessList(id=3, deployra_login=True, open_paths=OPEN), caching=True)
    assert ask("/x", Cookie="dpl_fs=ok").getheader("X-Deployra-Cache") == "MISS"
    again = ask("/x", Cookie="dpl_fs=ok")
    assert again.getheader("X-Deployra-Cache") == "HIT" and again.getheader("CDN-Cache-Control") == "no-store"
    assert ask("/x", X_Deployra_Key="dobry").getheader("X-Deployra-Cache") != "HIT"
    assert ask("/x").status == 302


def test_nginx_password_and_address_rules(gateway):
    user = AccessUser(username="u", htpasswd="{PLAIN}haslo")
    ask = gateway(AccessList(id=3, users=[user], clients=[AccessClient(address="10.0.0.0/8")], open_paths=OPEN))  # potrzebne i hasło, i adres
    assert ask("/", Authorization="Basic dTpoYXNsbw==").status == 403 and ask("/film/a").status == 200


def test_nginx_address_or_password(gateway):
    user = AccessUser(username="u", htpasswd="{PLAIN}haslo")
    ask = gateway(AccessList(id=3, users=[user], clients=[AccessClient(address="10.0.0.0/8")], satisfy_any=True, open_paths=OPEN))
    assert ask("/").status == 401 and ask("/film/a").status == 200
    assert ask("/", Authorization="Basic dTpoYXNsbw==").status == 200 and gateway.app.seen[0][2]["Authorization"] is None


def test_nginx_allowed_address_enters_without_a_password(gateway):
    acl = AccessList(id=3, deployra_login=True, clients=[AccessClient(address="127.0.0.0/8")], satisfy_any=True, open_paths=OPEN)
    ask = gateway(acl)
    assert ask("/").status == 200 and not gateway.panel.seen
