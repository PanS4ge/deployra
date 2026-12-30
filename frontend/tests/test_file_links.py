"""Udostępnianie plików linkiem: wysyłanie, limity, hasło, domeny i sprzątanie."""

import asyncio
import re
import time
from types import SimpleNamespace

import httpx
import pytest

from deployra_common.client import SignedClient
from deployra_panel.permissions import Permission
from deployra_panel.services import file_links, proxy_state

DATA = b"0123456789" * 5


class Node:
    """Węzeł w pamięci: te same trasy co `backend/deployra_backend/routes/share_routes.py`."""

    def __init__(self):
        self.files, self.down, self.old = {}, False, False

    def __call__(self, request):
        if self.down:
            raise httpx.ConnectError("nie odpowiada")
        parts = request.url.path.strip("/").split("/")
        if parts[:2] != ["api", "shares"] or self.old:
            return httpx.Response(404, json={"detail": "Not Found"})
        if len(parts) == 2:
            share = f"{len(self.files) + 1:032x}"
            self.files[share] = b""
            return httpx.Response(200, json={"id": share})
        share = parts[2]
        if request.method == "DELETE":
            self.files.pop(share, None)
            return httpx.Response(200, json={"ok": True})
        if share not in self.files:
            return httpx.Response(404, json={"detail": "brak"})
        if request.method == "POST":
            self.files[share] = self.files[share][: int(request.url.params["offset"])] + request.content
            return httpx.Response(200, json={"size": len(self.files[share])})
        data, wanted = self.files[share], request.headers.get("range")
        if wanted:
            start = int(re.match(r"bytes=(\d+)-", wanted).group(1))
            return self._stream(206, data[start:], {"Content-Range": f"bytes {start}-{len(data) - 1}/{len(data)}"})
        return self._stream(200, data, {"Accept-Ranges": "bytes"})

    @staticmethod
    def _stream(status, data, headers):
        async def parts():
            yield data

        return httpx.Response(status, content=parts(), headers={"Content-Length": str(len(data)), **headers})


@pytest.fixture
def node(admin, panel, monkeypatch):
    fake = Node()
    panel.db.insert("nodes", name="dom", transport="direct", api_url="http://node", status="paired", secret="x")
    monkeypatch.setattr(panel, "node_client", lambda row: SignedClient("http://node", b"k", transport=httpx.MockTransport(fake)))
    return fake


@pytest.fixture
def pushed(panel, monkeypatch):
    """Udawana bramka: zapamiętuje wysłane stany i odpowiada `result`."""
    log = {"states": [], "result": {"ok": True, "status": "applied"}}

    async def push(p):
        log["states"].append(proxy_state.build_state(p))
        return log["result"]

    monkeypatch.setattr(proxy_state, "push", push)
    monkeypatch.setattr(panel, "gateway_client", lambda: object())
    monkeypatch.setattr(panel.jobs, "start", lambda kind, title, work: log.setdefault("jobs", []).append(title))
    return log


def _upload(admin, data=DATA, **form):
    made = admin.post("/share", data={"name": "raport.pdf", "size": len(data), "node_id": 1, "hours": "24", **form})
    if made.status_code != 200:
        return made
    link = made.json()["id"]
    half = len(data) // 2
    assert admin.post(f"/share/{link}/part?offset=0", content=data[:half]).json() == {"size": half}
    assert admin.post(f"/share/{link}/part?offset={half}", content=data[half:]).json() == {"size": len(data)}
    return admin.post(f"/share/{link}/done")


def _row(panel):
    return panel.db.fetchone("SELECT * FROM file_links ORDER BY id DESC LIMIT 1")


@pytest.fixture
def guest(client, admin):
    """Obcy z linkiem: ta sama aplikacja, ale bez sesji i bez nagłówków panelu."""
    from fastapi.testclient import TestClient

    return lambda: TestClient(client.app, follow_redirects=False)


def _get(browser, token, password=""):
    begun = browser.post(f"/_dl/{token}", data={"password": password})
    if begun.status_code != 303:
        return begun
    assert begun.headers["location"] == f"{token}/file"
    return browser.get(f"/_dl/{token}/file")


def test_upload_and_download_without_login(admin, panel, node, guest):
    done = _upload(admin, name="C:\\tmp\\raport „żółty”.pdf")
    assert done.status_code == 204 and done.headers["HX-Redirect"] == "/share?new=1"
    link, browser = _row(panel), guest()
    page = browser.get(f"/_dl/{link['token']}")
    assert page.status_code == 200 and "raport „żółty”.pdf" in page.text and 'id="password"' not in page.text
    assert "script-src 'nonce-" in page.headers["content-security-policy"] and "dpl_session" not in str(page.headers)
    assert _row(panel)["downloads"] == 0  # samo wejście (podgląd linku w komunikatorze) nie zużywa limitu
    got = _get(browser, link["token"])
    assert got.content == DATA and got.headers["content-type"] == "application/octet-stream" and got.headers["x-content-type-options"] == "nosniff"
    assert "attachment" in got.headers["content-disposition"] and "raport%20%E2%80%9E%C5%BC" in got.headers["content-disposition"]
    assert _row(panel)["downloads"] == 1
    html = admin.get("/share?new=1", headers={"HX-Request": ""}).text
    assert f"https://deploy.example.com/_dl/{link['token']}" in html


def test_admin_session_does_not_need_csrf_on_public_link(admin, panel, node):
    _upload(admin)
    token = _row(panel)["token"]
    assert admin.post(f"/_dl/{token}", headers={"X-CSRF-Token": "", "HX-Request": ""}).status_code == 303


def test_download_limit_counts_browsers_and_allows_resume(admin, panel, node, guest):
    _upload(admin, max_downloads="1")
    token, first, second = _row(panel)["token"], guest(), guest()
    assert _get(first, token).content == DATA
    assert _get(second, token).status_code == 404 and second.get(f"/_dl/{token}").status_code == 404
    part = first.get(f"/_dl/{token}/file", headers={"Range": "bytes=45-"})  # wznowienie w tej samej przeglądarce
    assert part.status_code == 206 and part.content == DATA[45:] and part.headers["content-range"] == "bytes 45-49/50"
    assert _get(first, token).content == DATA and _row(panel)["downloads"] == 1
    back = second.get(f"/_dl/{token}/file")  # bez przepustki sam adres pliku nic nie daje
    assert back.status_code == 303 and back.headers["location"] == f"../{token}"


CURL = {"User-Agent": "curl/8.19.0"}


def test_curl_gets_file_right_away(admin, panel, node, guest):
    _upload(admin, max_downloads="2")
    token, first = _row(panel)["token"], guest()
    got = first.get(f"/_dl/{token}", headers=CURL)
    assert got.status_code == 200 and got.content == DATA and 'filename="raport.pdf"' in got.headers["content-disposition"]
    assert _row(panel)["downloads"] == 1 and panel.db.scalar("SELECT COUNT(*) FROM audit_log WHERE action = 'file_download'") == 1
    part = first.get(f"/_dl/{token}", headers={**CURL, "Range": "bytes=45-"})  # wget ponawia z ciasteczkiem: to wciąż to samo pobranie
    assert part.status_code == 206 and part.content == DATA[45:] and _row(panel)["downloads"] == 1
    assert guest().get(f"/_dl/{token}", headers={"User-Agent": "Wget/1.24.5"}).content == DATA and _row(panel)["downloads"] == 2
    gone = guest().get(f"/_dl/{token}", headers=CURL)
    assert gone.status_code == 404 and gone.headers["content-type"].startswith("text/plain") and gone.text == guest().get("/_dl/nie-ma", headers=CURL).text


def test_previews_still_do_not_use_the_limit(admin, panel, node, guest):
    _upload(admin, max_downloads="1")
    for agent in ("Mozilla/5.0", "TelegramBot (like TwitterBot)", "Mozilla/5.0 (compatible; Discordbot/2.0) curl/8", ""):
        page = guest().get(f"/_dl/{_row(panel)['token']}", headers={"User-Agent": agent})
        assert page.headers["content-type"].startswith("text/html") and _row(panel)["downloads"] == 0


def test_curl_with_password(admin, panel, node, guest):
    _upload(admin, password="tajne-haslo")
    address = f"/_dl/{_row(panel)['token']}"
    ask = guest().get(address, headers=CURL)
    assert ask.status_code == 401 and "--data-urlencode" in ask.text and "<html" not in ask.text
    assert guest().post(address, data={"password": "zle"}, headers=CURL).status_code == 401 and _row(panel)["downloads"] == 0
    got = guest().post(address, data={"password": "tajne-haslo"}, headers=CURL)
    assert got.status_code == 200 and got.content == DATA and _row(panel)["downloads"] == 1
    html = admin.get("/share?new=1", headers={"HX-Request": ""}).text
    assert "curl -fLOJ --data-urlencode &#34;password=HASLO&#34; &#34;https://deploy.example.com" in html


def test_curl_does_not_lose_download_when_node_is_silent(admin, panel, node, guest):
    _upload(admin, max_downloads="1")
    token, node.down = _row(panel)["token"], True
    silent = guest().get(f"/_dl/{token}", headers=CURL)
    assert silent.status_code == 503 and silent.headers["content-type"].startswith("text/plain") and _row(panel)["downloads"] == 0
    node.down = False
    assert guest().get(f"/_dl/{token}", headers=CURL).content == DATA


def test_pass_of_one_link_does_not_open_another(admin, panel, node, guest):
    _upload(admin)
    one = _row(panel)
    _upload(admin, password="tajne-haslo")
    two, browser = _row(panel), guest()
    _get(browser, one["token"])
    browser.cookies.set(file_links.cookie_name(two), browser.cookies.get(file_links.cookie_name(one)))
    assert browser.get(f"/_dl/{two['token']}/file").status_code == 303


def test_password(admin, panel, node, guest, monkeypatch):
    slept = []

    async def sleep(seconds):
        slept.append(seconds)

    # tylko w tym module: podmieniony wszędzie `asyncio.sleep` nie oddaje sterowania i pętla panelu w tle kręciłaby się bez końca
    monkeypatch.setattr("deployra_panel.routes.file_links.asyncio", SimpleNamespace(sleep=sleep))
    _upload(admin, password="tajne-haslo")
    link, browser = _row(panel), guest()
    assert "tajne-haslo" not in link["password"]  # w bazie tylko zaszyfrowane
    assert 'id="password"' in browser.get(f"/_dl/{link['token']}").text
    bad = _get(browser, link["token"], "zle")
    assert bad.status_code == 401 and 'role="alert"' in bad.text and _row(panel)["downloads"] == 0
    assert _get(browser, link["token"], "tajne-haslo").content == DATA
    other = guest()
    codes = [_get(other, link["token"], f"zle{i}").status_code for i in range(25)]
    assert codes[-1] == 429 and max(slept) > 0  # zgadywanie zwalnia, a potem staje
    assert _get(guest(), link["token"], "tajne-haslo").status_code == 429


def test_expired_and_unknown_links_look_the_same(admin, panel, node, guest):
    _upload(admin)
    link = _row(panel)
    panel.db.update("file_links", link["id"], expires_at=time.time() - 1)
    gone, unknown = guest().get(f"/_dl/{link['token']}"), guest().get("/_dl/nie-ma-takiego")
    assert gone.status_code == unknown.status_code == 404 and re.sub(r"nonce-\S+", "", gone.text) == re.sub(r"nonce-\S+", "", unknown.text)
    assert _get(guest(), link["token"]).status_code == 404 and guest().get("/_dl/").status_code == 404


def test_cleanup_waits_for_running_downloads(admin, panel, node, guest):
    _upload(admin, max_downloads="1")
    _get(guest(), _row(panel)["token"])
    asyncio.run(file_links.tick(panel))
    assert node.files and _row(panel)  # ktoś mógł jeszcze nie skończyć
    panel.db.update("file_links", _row(panel)["id"], last_at=time.time() - file_links.PASS_TTL - 1)
    asyncio.run(file_links.tick(panel))
    assert not node.files and not _row(panel)


def test_cleanup_of_abandoned_uploads_and_removed_nodes(admin, panel, node):
    admin.post("/share", data={"name": "a", "size": 5, "node_id": 1})
    asyncio.run(file_links.tick(panel))
    assert node.files
    panel.db.update("file_links", 1, last_at=time.time() - file_links.STALE_UPLOAD - 1)
    asyncio.run(file_links.tick(panel))
    assert not node.files and not _row(panel)
    _upload(admin)
    panel.db.delete("nodes", 1)
    asyncio.run(file_links.tick(panel))
    assert not _row(panel)


def test_delete_with_silent_node_stops_link_and_retries(admin, panel, node, guest):
    _upload(admin)
    token, node.down = _row(panel)["token"], True
    assert admin.post("/share/1/delete").status_code == 204
    assert guest().get(f"/_dl/{token}").status_code == 404 and node.files
    node.down = False
    asyncio.run(file_links.tick(panel))
    assert not node.files and not _row(panel)


def test_node_trouble(admin, panel, node, guest):
    node.old = True
    old = admin.post("/share", data={"name": "a", "size": 5, "node_id": 1})
    assert old.status_code == 400 and file_links.NODE_VERSION in old.headers["HX-Trigger"] and not _row(panel)
    node.old = False
    made = admin.post("/share", data={"name": "a", "size": 5, "node_id": 1}).json()["id"]
    node.down = True
    assert admin.post(f"/share/{made}/part?offset=0", content=b"abcde").status_code == 504  # przeglądarka ponowi ten kawałek
    node.down = False
    assert admin.post(f"/share/{made}/part?offset=0", content=b"abcdef").status_code == 400  # więcej niż zapowiedziano
    assert admin.post(f"/share/{made}/part?offset=0", content=b"abc").status_code == 200
    assert admin.post(f"/share/{made}/done").status_code == 400  # niecały plik
    admin.post(f"/share/{made}/part?offset=3", content=b"de")
    assert admin.post(f"/share/{made}/done").status_code == 204
    node.down, browser = True, guest()
    page = _get(browser, _row(panel)["token"])
    assert page.status_code == 503 and f'action="../{_row(panel)["token"]}"' in page.text and "<script" not in page.text


@pytest.mark.parametrize("form", [{"max_downloads": "0"}, {"max_downloads": "x"}, {"hours": "-1"}, {"password": "abc"}, {"size": "0"}, {"node_id": "9"},
                                  {"domain": "obca.example.com"}, {"domain": "new", "new_domain": "*.example.com"}, {"domain": "new", "new_domain": "zla domena"}])  # fmt: skip
def test_bad_forms(admin, panel, node, pushed, form):
    assert admin.post("/share", data={"name": "a", "size": 5, "node_id": 1, **form}).status_code == 400
    assert not node.files and not _row(panel)


def test_existing_domain_gets_extra_location(admin, panel, node, pushed):
    site = panel.db.insert("sites", kind="proxy", domains=["blog.example.com"], target={"type": "address", "host": "10.0.0.5", "port": 80}, cert_id=3)
    panel.db.insert("sites", kind="proxy", domains=["inna.example.com"], target={"type": "address", "host": "10.0.0.6", "port": 80})
    assert _upload(admin, domain="blog.example.com").status_code == 204
    sites = {s.domains[0]: s for s in pushed["states"][-1].sites}
    location = sites["blog.example.com"].locations[0]
    assert location.path == "/_dl/" and location.upstream.port == panel.config.port and location.upstream.path == ""
    assert sites["blog.example.com"].upstream.host == "10.0.0.5" and sites["inna.example.com"].locations == []
    assert file_links.url(panel, _row(panel), "http://x") == f"https://blog.example.com/_dl/{_row(panel)['token']}"
    assert panel.db.get("sites", site)["locations"] is None  # host w bazie bez zmian
    panel.db.update("sites", site, enabled=0)  # wyłączony host nie zabiera linku: pod adresem panelu działa dalej
    assert file_links.url(panel, _row(panel), "http://x") == f"https://deploy.example.com/_dl/{_row(panel)['token']}"
    panel.db.update("sites", site, enabled=1)
    admin.post("/share/1/delete")
    assert proxy_state.build_state(panel).sites[0].locations == []


def test_domain_with_access_list_is_not_offered(admin, panel, node, pushed):
    acl = panel.db.insert("access_lists", name="tajne", satisfy_any=0, pass_auth=0, users=[], clients=[], created_at="x")
    panel.db.insert("sites", kind="proxy", domains=["tajne.example.com"], target={"type": "address", "host": "10.0.0.5", "port": 80}, access_list_id=acl)
    assert file_links.domains(panel) == [] and _upload(admin, domain="tajne.example.com").status_code == 400
    assert _upload(admin, domain="new", new_domain="tajne.example.com").status_code == 400


def test_new_domain_shows_only_files(admin, panel, node, pushed):
    done = _upload(admin, domain="new", new_domain="https://Pliki.example.com/")
    assert done.status_code == 204 and len(pushed["jobs"]) == 1  # certyfikat wystawia się w tle
    site = pushed["states"][-1].sites[0]
    assert site.domains == ["pliki.example.com"] and site.upstream.path == "/_dl/" and site.locations == [] and site.ssl_forced
    assert file_links.url(panel, _row(panel), "http://x") == f"https://pliki.example.com/{_row(panel)['token']}"
    assert file_links.domains(panel) == ["pliki.example.com"]
    assert _upload(admin, domain="pliki.example.com").status_code == 204 and panel.db.scalar("SELECT COUNT(*) FROM sites") == 1


def test_rejected_by_nginx_leaves_nothing(admin, panel, node, pushed):
    pushed["result"] = {"ok": False, "status": "rejected", "message": "nginx: [emerg]"}
    assert _upload(admin, domain="new", new_domain="pliki.example.com").status_code == 400
    assert not node.files and not _row(panel) and not panel.db.all("sites") and not panel.db.all("certificates")


def test_last_download_is_taken_once(admin, panel, node):
    _upload(admin, max_downloads="2")
    link = _row(panel)
    assert [file_links.take(panel, link) for _ in range(3)] == [True, True, False]


def test_only_proxy_permission_and_no_audit_flood(admin, panel, node, client):
    _upload(admin)
    paths = [r["path"] for r in panel.db.fetchall("SELECT path FROM audit_log WHERE path LIKE '/share%'")]
    assert "/share" in paths and not [p for p in paths if p.endswith("/part")]
    panel.db.execute("UPDATE users SET permissions = ?", [Permission.ALLOW_DEPLOYMENT.value])
    assert client.get("/share").status_code == 403 and client.post("/share/1/delete").status_code == 403


def test_clean_name():
    assert file_links.clean_name("../../etc/passwd") == "passwd" and file_links.clean_name("a\r\nX: y.txt") == "aX: y.txt"
    assert file_links.clean_name("..") == "plik" and file_links.clean_name("\u202egpj.exe") == "gpj.exe"
    assert file_links.clean_name("x" * 300 + ".zip").endswith(".zip")
