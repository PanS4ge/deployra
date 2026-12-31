"""Pełna kopia panelu, poprawiony eksport ustawień i hasła magazynów kopii."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from deployra_panel.app import create_app
from deployra_panel.config import Config
from deployra_panel.db import now
from deployra_panel.migrations import MIGRATIONS
from deployra_panel.permissions import Permission
from deployra_panel.services import access_keys, backup_storage, db_move, panel_backup

PASSWORD = "haslo-do-kopii"


@pytest.fixture
def filled(admin):
    panel = admin.app.state.panel
    panel.db.insert("nodes", name="dom", transport="direct", status="paired", api_url="http://n:2750", secret=panel.sealer.seal(b"stary"), created_at=now())
    panel.db.insert("stacks", node_id=1, ep="local", name="sklep", items=[{"image": "a"}], created_at=now())
    panel.db.set_setting("cloudflare_token", panel.sealer.seal("cf-token"))
    folder = panel.config.data_dir / "plugin-data" / "notes"
    folder.mkdir(parents=True)
    (folder / "notatki.json").write_text("[1]", encoding="utf-8")
    return panel


@pytest.fixture
def fresh(filled, tmp_path, monkeypatch):
    """Drugi, świeży panel z własnym kluczem."""
    monkeypatch.setenv("DEPLOYRA_DATA", str(tmp_path / "nowy"))
    monkeypatch.setenv("DEPLOYRA_UPDATE_DIR", str(tmp_path / "nowy-update"))
    with TestClient(create_app(Config()), follow_redirects=False) as client:
        yield client


def contents(raw):
    """Nagłówek, tabele {nazwa: wiersze} i pliki z zaszyfrowanej kopii."""
    head, lines = panel_backup.open_backup(raw, PASSWORD)
    tables, files, rows = {}, {}, []
    for item in lines:
        if isinstance(item, list):
            rows += item
        elif "table" in item:
            rows = tables[item["table"]] = []
        else:
            files[item["file"]] = item["data"]
    return head, tables, files


def send(client, url, raw, password=PASSWORD, **data):
    return client.post(url, data={"password": password, **data}, files={"file": ("k.dpb", raw)}, headers={"HX-Request": "true"})


def test_download_needs_full_access_and_works_once(admin, filled):
    assert admin.post("/settings/backup/full", data={"password": "krotkie"}).status_code == 400
    assert admin.post("/settings/backup/full", data={"password": PASSWORD}).status_code < 400
    got = admin.get("/settings/backup/full")
    assert panel_backup.is_full(got.content) and got.headers["content-disposition"].endswith('.dpb"')
    assert b"cf-token" not in got.content and "hx-redirect" in admin.get("/settings/backup/full").headers
    filled.db.update("users", 1, permissions=Permission.ALLOW_RISKY_SETTINGS.value)
    assert admin.post("/settings/backup/full", data={"password": PASSWORD}).status_code == 403
    assert admin.post("/settings/backup/password", data={"password": PASSWORD}).status_code == 403
    assert send(admin, "/settings/backup/import", got.content).status_code == 403


def test_new_server_rises_from_the_backup(filled, fresh):
    raw = panel_backup.create(filled, PASSWORD)
    panel = fresh.app.state.panel
    assert "/setup/restore" in fresh.get("/setup").text and panel.sealer.key != filled.sealer.key
    assert send(fresh, "/setup/restore", raw, setup_code="ZLY").status_code == 403
    code = panel.setup_code()
    assert send(fresh, "/setup/restore", raw, password="nie-to-haslo", setup_code=code).status_code == 400 and not panel.has_users()
    assert send(fresh, "/setup/restore", raw, setup_code=code).headers["hx-redirect"] == "/login"
    assert panel.sealer.unseal(panel.db.setting("cloudflare_token")) == "cf-token"
    assert panel.sealer.derive("volume-backup") == filled.sealer.derive("volume-backup")  # kopie danych aplikacji dalej się otworzą
    assert panel.db.fetchone("SELECT * FROM stacks")["items"] == [{"image": "a"}]
    assert (panel.config.data_dir / "plugin-data/notes/notatki.json").read_text(encoding="utf-8") == "[1]"
    assert (panel.config.data_dir / "secret.key").read_bytes() == filled.sealer.key and not (panel.config.data_dir / "setup.code").exists()
    login = fresh.post("/login", data={"email": "admin@example.com", "password": "bardzo-tajne"}, headers={"HX-Request": "true"})
    assert login.status_code < 400 and "dpl_session" in login.cookies
    fresh.cookies.clear()
    assert send(fresh, "/setup/restore", raw, setup_code=code).headers["hx-redirect"] == "/"  # działa tylko na pustym panelu


def test_restore_over_a_working_panel(admin, filled):
    raw = panel_backup.create(filled, PASSWORD)
    filled.db.execute("DELETE FROM stacks")
    filled.db.update("nodes", 1, secret=filled.sealer.seal(b"sparowany na nowo"))
    before = filled.db.scalar("SELECT COUNT(*) FROM audit_log")
    assert send(admin, "/settings/backup/import", raw).headers["hx-redirect"] == "/login"
    assert filled.db.scalar("SELECT COUNT(*) FROM stacks") == 1 and filled.db.scalar("SELECT COUNT(*) FROM audit_log") >= before
    assert filled.sealer.unseal_bytes(filled.db.get("nodes", 1)["secret"]) == b"sparowany na nowo"
    saved = list(filled.config.data_dir.glob("before-restore-*.dpb"))
    assert len(saved) == 1 and contents(saved[0].read_bytes())[1]["stacks"] == []
    assert admin.get("/settings").headers["hx-redirect"].startswith("/login")  # wszyscy zalogują się od nowa


def test_failed_restore_changes_nothing(admin, filled, fresh, monkeypatch):
    raw, key = panel_backup.create(fresh.app.state.panel, PASSWORD), filled.sealer.key
    users = filled.db.all("users")
    real = db_move.copy

    def broken(src, dst, skip=frozenset()):
        real(src, dst, skip)
        raise RuntimeError("dysk")

    monkeypatch.setattr(db_move, "copy", broken)
    assert send(admin, "/settings/backup/import", raw).status_code == 400
    assert not list(filled.config.data_dir.glob("restore-*"))
    assert filled.db.all("users") == users and filled.sealer.key == key and filled.sealer.unseal(filled.db.setting("cloudflare_token")) == "cf-token"


def test_older_and_newer_versions(filled, tmp_path, monkeypatch):
    raw = panel_backup.create(filled, PASSWORD)
    head, tables, files = contents(raw)
    assert not panel_backup.SKIP & set(tables) and head["schema"] == MIGRATIONS[-1][0] and "plugin-data/notes/notatki.json" in files
    rows = [{"table": "sites", "columns": ["id", "kind", "domains", "nieznana"]}, [[7, "proxy", '["a.example.com"]', 1]], {"table": "z_innej_wersji", "columns": ["id"]}, [[1]]]
    old = panel_backup._load(tmp_path / "stara.sqlite", 40, iter(rows), tmp_path / "pliki")
    assert old.get("sites", 7)["ingress"] == "public" and old.scalar("SELECT MAX(version) FROM schema_version") == MIGRATIONS[-1][0]
    old.close()
    monkeypatch.setattr("deployra_panel.migrations.MIGRATIONS", MIGRATIONS[:-1])
    with pytest.raises(ValueError, match="aktualizuj|pdate"):
        panel_backup.open_backup(raw, PASSWORD)


def test_plugin_files_stay_in_their_folders(filled, tmp_path):
    staging = tmp_path / "a" / "b"
    for name in ("plugin-data/../../uciekl.txt", "plugin-data/../panel.sqlite", "secret.key", "plugins/../../uciekl.txt", "/uciekl.txt", "plugin-data/x/ok.txt"):
        panel_backup._stage(staging, name, b"x")
    assert [p.name for p in tmp_path.joinpath("a").rglob("*") if p.is_file()] == ["ok.txt"] and not (tmp_path / "uciekl.txt").exists()
    panel_backup._place_files(filled, staging)
    assert (filled.config.data_dir / "plugin-data/x/ok.txt").read_bytes() == b"x"


def test_automatic_backup_is_full_with_a_password(admin, filled, tmp_path):
    conf = {"target": "local", "local_path": str(tmp_path / "store"), "retention": 2}
    filled.db.set_setting("backup_config", conf)
    assert backup_storage.run_backup(filled)["filename"].endswith(".json")
    assert admin.post("/settings/backup/password", data={"password": PASSWORD}).status_code < 400
    for _ in range(3):
        assert backup_storage.run_backup(filled)["ok"]
    files = sorted((tmp_path / "store").glob("*"))
    assert [f.suffix for f in files] == [".dpb", ".dpb"] and contents(files[0].read_bytes())[1]["users"]
    page = admin.get("/settings/backup").text
    assert PASSWORD not in page and "/settings/backup/full" in page
    admin.post("/settings/backup/password", data={"password": ""})
    assert backup_storage.run_backup(filled)["filename"].endswith(".json")


# --- eksport ustawień (JSON) ----------------------------------------------------------------------------


def test_settings_file_carries_accounts_and_keys_of_access_lists(admin, filled):
    acl = filled.db.insert("access_lists", name="Goście", created_at=now())
    account = filled.db.insert("access_accounts", acl_id=acl, username="ala", password_hash="h", totp_secret=filled.sealer.seal("TOTP"), created_at=now())
    raw_key = access_keys.create(filled, acl, "skrypt")
    assert "totp_secret_plain" not in admin.get("/settings/backup/export").text and "access_keys" not in admin.get("/settings/backup/export").json()["tables"]
    data = admin.get("/settings/backup/export?secrets_included=true").json()
    filled.db.execute("DELETE FROM access_accounts")
    access_keys.delete_all(filled, acl)
    filled.db.set_setting("cloudflare_token", None)
    done = admin.post("/settings/backup/import", files={"file": ("k.json", json.dumps(data))})
    assert done.status_code < 400, done.text
    row = filled.db.get("access_accounts", account)
    assert row["username"] == "ala" and filled.sealer.unseal(row["totp_secret"]) == "TOTP" and access_keys.listing(filled, acl) and raw_key
    assert filled.db.setting("base_domain") == "example.com" and filled.sealer.unseal(filled.db.setting("cloudflare_token")) == "cf-token"


def test_old_automatic_file_does_not_break_settings(admin, filled):
    rows = [{"skey": "base_domain", "value": '"stara.example.com"'}, {"skey": "backup_config", "value": '{"target": "local"}'}]
    file = json.dumps({"deployra": 1, "version": 2, "tables": {"settings": rows}})
    assert admin.post("/settings/backup/import", files={"file": ("k.json", file)}).status_code < 400
    assert filled.db.setting("base_domain") == "stara.example.com" and filled.db.setting("backup_config") == {"target": "local"}


# --- magazyny -------------------------------------------------------------------------------------------


def test_storage_gets_the_real_password(admin, filled):
    form = {"target": "s3", "s3_bucket": "b", "s3_access_key": "a", "s3_secret_key": "tajny-s3", "ftp_password": "tajny-ftp", "sftp_password": "tajny-sftp"}
    admin.post("/settings/backup/storage", data=form)
    conf = filled.db.setting("backup_config")
    assert "tajny" not in json.dumps(conf)
    assert backup_storage.get_driver(filled, conf).secret_key == "tajny-s3"
    assert backup_storage.get_driver(filled, {**conf, "target": "ftp"}).password == "tajny-ftp"
    assert backup_storage.get_driver(filled, {**conf, "target": "sftp"}).password == "tajny-sftp"


def test_s3_keeps_only_the_newest(monkeypatch):
    driver = backup_storage.S3Driver("https://s3.example.com", "b", "a", "s", retention=2)
    names = [f"deployra-backup-2026010{i}.{'dpb' if i % 2 else 'json'}" for i in range(1, 6)] + ["moje.json"]
    gone = []
    monkeypatch.setattr(driver, "list_files", lambda folder: [{"name": n, "size": 1} for n in names])
    monkeypatch.setattr(driver, "delete", gone.append)
    driver._prune()
    assert sorted(gone) == names[:3]
