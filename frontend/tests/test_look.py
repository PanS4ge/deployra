"""Motyw i język zapisane przy koncie oraz kod QR do aplikacji z kodami 2FA."""

import re

from deployra_panel import themes


def test_theme_is_kept_with_the_account(admin, panel):
    assert admin.post("/theme", data={"theme": "forest"}).status_code == 204
    assert panel.db.scalar("SELECT theme FROM users WHERE id = 1") == "forest"
    admin.cookies.delete(themes.COOKIE)
    assert 'data-theme="forest"' in admin.get("/account", headers={"HX-Request": ""}).text  # inne urządzenie, to samo konto
    admin.post("/theme", data={"theme": "\"><script>"})
    page = admin.get("/account", headers={"HX-Request": ""}).text
    assert re.search(r'data-theme="[a-z]+"', page) and all(f'"{name}"' in page or f"'{name}'" in page for name in themes.THEMES)


def test_default_theme_for_guests(admin, client, panel):
    panel.db.set_setting("theme", "ocean")
    client.cookies.clear()
    assert 'data-theme="ocean"' in client.get("/login").text


def test_language_per_account(admin, panel):
    assert admin.post("/language", data={"lang": "en"}).status_code < 400
    assert panel.db.scalar("SELECT lang FROM users WHERE id = 1") == "en"


def test_2fa_setup_has_a_qr_code(admin):
    page = admin.post("/account/2fa/start", data={"password": "bardzo-tajne"}).text
    assert "<svg" in page and "otpauth://totp/" in page
