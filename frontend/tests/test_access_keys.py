"""Adresy bez zabezpieczeń i stałe klucze listy dostępu (strona panelu; nginx sprawdza gateway/tests/test_open_paths.py)."""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from deployra_panel.db import now
from deployra_panel.services import access_accounts, access_keys, proxy_state

APP = "film.example.com"
TARGET = {"type": "address", "host": "10.8.0.2", "port": 3923, "scheme": "http", "path": ""}


@pytest.fixture
def acl(admin):
    panel = admin.app.state.panel
    acl_id = panel.db.insert("access_lists", name="Filmy", satisfy_any=0, pass_auth=0, users=[], clients=[], deployra_login=1,
                             login_mode="deployra", login_users=[], allow_panel=0, created_at=now())  # fmt: skip
    panel.db.insert("sites", kind="proxy", domains=[APP], enabled=1, target=TARGET, access_list_id=acl_id, created_at=now())
    return {"panel": panel, "id": acl_id}


def ask(admin, uri, key=None, v="2", token=True, host=APP):
    """Pytanie bramki o żądanie z adresem `uri`."""
    headers = {"X-Deployra-Host": host, "X-Original-URI": uri, "X-Real-IP": "203.0.113.9"}
    if token:
        headers["X-Deployra-Gw"] = access_accounts.gw_token(admin.app.state.panel)
    if key:
        headers["X-Deployra-Key"] = key
    return TestClient(admin.app, follow_redirects=False).get("/auth/forward", params={"v": v} if v else {}, headers=headers)


def test_key_opens_the_site_until_deleted(admin, acl):
    panel, base = acl["panel"], f"/proxy/access/{acl['id']}/keys"
    card = admin.post(base, data={"name": "aplikacja"})
    raw = re.search(r"dpl_key_[\w-]{43}", card.text).group(0)
    assert f"https://{APP}/?dpl_key={raw}" in card.text or f"http://{APP}/?dpl_key={raw}" in card.text
    assert f"{APP}/api/?dpl_key=" in admin.post(base, data={"name": "api", "paths": "/api/*"}).text  # przykład z adresem, który klucz otwiera
    row = panel.db.fetchone("SELECT * FROM access_keys ORDER BY id")
    assert raw not in str(row) and raw not in admin.get(f"/proxy/access/{acl['id']}").text  # później widać tylko początek

    ok = ask(admin, "/dowolny/adres", raw)
    assert ok.status_code == 204 and ok.headers["X-Deployra-User"] == access_keys.WHO
    assert ask(admin, f"/film.mp4?a=1&dpl_key={raw}&b=2").status_code == 204
    assert panel.db.get("access_keys", row["id"])["last_used_ip"] == "203.0.113.9"
    for uri, key in (("/", None), ("/", raw + "x"), ("/", raw[:-1]), (f"/?x=dpl_key={raw}", None), (f"/?dpl_key={raw}&dpl_key={raw}", None), (f"/dpl_key={raw}", None)):
        assert ask(admin, uri, key).status_code == 401, uri

    assert admin.post(f"{base}/{row['id']}/delete").status_code == 200
    assert ask(admin, "/", raw).status_code == 401
    assert admin.post(f"{base}/{row['id']}/delete").status_code == 404


def test_key_needs_a_gateway_that_hides_it_from_the_app(admin, acl):
    raw = access_keys.create(acl["panel"], acl["id"], "k")
    assert ask(admin, "/", raw).status_code == 204
    assert ask(admin, "/", raw, v=None).status_code == 401  # starsza bramka zostawiłaby klucz w żądaniu do aplikacji
    assert ask(admin, "/", raw, token=False).status_code == 401


def test_key_limited_to_addresses(admin, acl):
    raw = access_keys.create(acl["panel"], acl["id"], "k", "/api/*\n/film/a.mp4")
    assert ask(admin, "/api/lista?x=1", raw).status_code == 204 and ask(admin, f"/film/a.mp4?dpl_key={raw}").status_code == 204
    for uri in ("/", "/film/b.mp4", "/api/../admin", "/api/%2e%2e/admin", "/x?/api/"):
        assert ask(admin, uri, raw).status_code == 401, uri


def test_key_of_another_list_does_not_work(admin, acl):
    panel = acl["panel"]
    other = panel.db.insert("access_lists", name="Inna", satisfy_any=0, pass_auth=0, users=[], clients=[], login_mode="deployra", created_at=now())
    raw = access_keys.create(panel, other, "k")
    assert ask(admin, "/", raw).status_code == 401
    key_id = panel.db.fetchone("SELECT id FROM access_keys")["id"]
    assert admin.post(f"/proxy/access/{acl['id']}/keys/{key_id}/delete").status_code == 404
    admin.post(f"/proxy/access/{other}/delete")
    assert not access_keys.listing(panel, other)


def test_bad_keys_are_refused(admin, acl):
    base = f"/proxy/access/{acl['id']}/keys"
    assert admin.post(base, data={"name": " "}).status_code == 400
    assert admin.post(base, data={"name": "k", "paths": "api"}).status_code == 400
    acl["panel"].db.update("access_lists", acl["id"], login_mode="basic", deployra_login=0)
    assert admin.post(base, data={"name": "k"}).status_code == 400


def test_open_addresses_are_saved_and_sent_to_the_gateway(admin, acl):
    form = {"id": str(acl["id"]), "name": "Filmy", "login_mode": "deployra"}
    saved = admin.post("/proxy/access/save", data={**form, "open_paths": f"/public/link\n\n# komentarz\nhttps://{APP}/film/*\n/public/link"})
    assert saved.status_code == 204
    state = proxy_state.build_state(acl["panel"])
    assert state.access_lists[0].open_paths == ["/public/link", "/film/*"]
    page = admin.get(f"/proxy/access/{acl['id']}").text
    assert "/public/link\n/film/*</textarea>" in page
    for bad in ("/*", "/**", "public", "/a/../b", "/a b\x00", '/a";', "/a{}", "/a//b"):
        assert admin.post("/proxy/access/save", data={**form, "open_paths": bad}).status_code == 400, bad
    assert acl["panel"].db.get("access_lists", acl["id"])["open_paths"] == ["/public/link", "/film/*"]
    admin.post("/proxy/access/save", data={**form, "open_paths": ""})
    assert proxy_state.build_state(acl["panel"]).access_lists[0].open_paths == []


def test_site_form_warns_when_the_list_can_be_bypassed(admin, acl):
    panel = acl["panel"]
    site = panel.db.fetchone("SELECT * FROM sites")
    assert len(proxy_state.login_gaps(panel, site)) == 1  # brak HTTPS
    panel.db.update("sites", site["id"], ingress="cloudflare")
    assert not proxy_state.login_gaps(panel, panel.db.get("sites", site["id"]))
    panel.db.update("sites", site["id"], advanced="location /api {\n  proxy_pass http://10.8.0.2:1;\n}")
    page = admin.get(f"/proxy/hosts/{site['id']}").text
    assert "location" in proxy_state.login_gaps(panel, panel.db.get("sites", site["id"]))[0] and 'class="callout warn"' in page
    panel.db.update("sites", site["id"], access_list_id=None)
    assert not proxy_state.login_gaps(panel, panel.db.get("sites", site["id"]))


def test_restored_backup_does_not_give_keys_to_another_list(admin, acl):
    import json

    panel = acl["panel"]
    raw = access_keys.create(panel, acl["id"], "k")
    tables = {"access_lists": [{**panel.db.get("access_lists", acl["id"]), "name": "Całkiem inna"}], "sites": panel.db.all("sites")}
    done = admin.post("/settings/backup/import", files={"file": ("k.json", json.dumps({"deployra": 1, "tables": tables}))})
    assert done.status_code < 400, done.text
    assert not access_keys.listing(panel, acl["id"]) and ask(admin, "/", raw).status_code == 401
