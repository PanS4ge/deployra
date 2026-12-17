"""Własna strona 404: plik wgrany w ustawieniach trafia do stanu bramki."""

from __future__ import annotations

from deployra_panel.services import proxy_state

PAGE = b"<!doctype html><title>Ups</title><p>$host</p>"


def save(admin, page="custom", file=None):
    files = {"default_page_file": ("404.html", file, "text/html")} if file is not None else {"default_page_file": ("", b"")}
    return admin.post("/settings", data={"default_page": page}, files=files)


def test_upload_replace_and_turn_off(admin):
    panel = admin.app.state.panel
    assert save(admin).status_code == 400 and panel.db.setting("default_page") != "custom"  # bez pliku nie ma czego pokazać
    assert save(admin, file=PAGE).status_code == 200
    state = proxy_state.build_state(panel)
    assert state.default_html == PAGE.decode() and state.default_page == "deployra"  # starsza bramka pokaże domyślną
    save(admin)  # zapis innych ustawień nie gubi strony
    assert proxy_state.build_state(panel).default_html
    save(admin, page="404")
    state = proxy_state.build_state(panel)
    assert state.default_html is None and state.default_page == "404"


def test_bad_files_are_refused(admin):
    panel = admin.app.state.panel
    for bad in (b"", b"\x89PNG\xff\xfe", b"a" * (512 * 1024 + 1), b"a\0b"):
        assert save(admin, file=bad).status_code == 400
    assert panel.db.setting("default_page_html") is None


def test_old_gateway_is_reported(admin, monkeypatch):
    panel = admin.app.state.panel
    panel.db.insert("gateway", name="vps", role="hub", status="active", public_host="203.0.114.7", api_url="http://gw:2751",
                    secret=panel.sealer.seal(b"g" * 32))  # fmt: skip

    class Gateway:
        version = "4.2.0"

        async def get(self, path, **kw):
            assert path == "/api/update"
            return {"version": self.version}

        async def put(self, path, **kw):
            return {"ok": True, "status": "applied"}

    monkeypatch.setattr(type(panel), "client_for_gateway", lambda self, gw: Gateway())
    assert "4.3.0" in save(admin, file=PAGE).headers["HX-Trigger"]
    monkeypatch.setattr(Gateway, "version", "4.3.0")
    assert "4.3.0" not in save(admin, file=PAGE).headers["HX-Trigger"]
