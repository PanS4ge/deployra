import hashlib
import json
import os
import tarfile

import pytest
from fastapi.testclient import TestClient

from conftest import Signed, pair_panel
from deployra_backend.app import create_app
from deployra_backend.config import Config
from deployra_backend.context import Context
from deployra_backend.fake_docker import FakeDocker
from deployra_backend.services import compose, transfer
from deployra_common.hmac_auth import sign


@pytest.fixture
def second(tmp_path, monkeypatch):
    """Drugi węzeł — cel przenosin."""
    monkeypatch.setenv("DEPLOYRA_DATA", str(tmp_path / "data2"))
    monkeypatch.setenv("DEPLOYRA_SRV", str(tmp_path / "srv2"))
    context = Context(Config(), docker_factory=lambda fake=FakeDocker(): fake)
    context.wait_seconds = 0.2
    with TestClient(create_app(context, start_services=False)) as client:
        yield Signed(client, pair_panel(client, context)), context


def run(api, method, path, json=None):
    response = api.request(method, path, json=json)
    assert response.status_code == 200, response.text
    return api.wait_job(response.json()["job"]["id"])


def move(api, ctx, target, target_ctx, slug, spec):
    """Eksport → pobranie → wysłanie → import, tak jak robi to panel."""
    exported = run(api, "POST", f"/api/apps/{slug}/export", {"spec": spec, "stop": True})
    assert exported["job"]["status"] == "ok", exported["lines"]
    transfer_id = exported["job"]["result"]["transfer"]
    body = api.request("GET", f"/api/transfers/{transfer_id}").content
    headers = sign(target.secret, "POST", "/api/transfers", b"", body_sha256=hashlib.sha256(body).hexdigest())
    uploaded = target.client.post("/api/transfers", content=body, headers={**headers, "Content-Type": "application/octet-stream"})
    assert uploaded.status_code == 200, uploaded.text
    api.request("DELETE", f"/api/transfers/{transfer_id}")
    assert not transfer.bundle_path(ctx.config, transfer_id).exists()
    imported = run(target, "POST", f"/api/apps/{slug}/import", {"transfer": uploaded.json()["transfer"]})
    return exported, imported


def test_move_runtime_app_with_files_data_and_sftp(api, ctx, second):
    target, target_ctx = second
    spec = {"slug": "bot", "source": {"kind": "runtime", "runtime": "python-script"}}
    assert run(api, "POST", "/api/apps/deploy", spec)["job"]["status"] == "ok"
    root = ctx.config.sites_dir / "bot"
    (root / "data").mkdir()
    (root / "data" / "state.json").write_text("{}", encoding="utf-8")
    (root / ".deployra" / "venv").mkdir(parents=True)
    (root / ".deployra" / "venv" / "big.bin").write_bytes(b"x" * 1000)
    api.request("PUT", "/api/sftp/bot-ftp", json={"slug": "bot", "password": "tajne-haslo-1"})

    exported, imported = move(api, ctx, target, target_ctx, "bot", spec)
    assert imported["job"]["status"] == "ok", imported["lines"]
    assert imported["job"]["result"]["sftp"] == ["bot-ftp"]
    moved = target_ctx.config.sites_dir / "bot"
    assert (moved / "main.py").is_file() and (moved / "data" / "state.json").read_text() == "{}"
    assert not (moved / ".deployra").exists()  # pamięć podręczna odbuduje się przy wdrożeniu
    assert target_ctx.state.get("sftp_users")["bot-ftp"]["hash"] == ctx.state.get("sftp_users")["bot-ftp"]["hash"]
    container = next(c for c in ctx.docker.api.containers_.values() if c["name"] == "app-bot")
    assert container["state"] == "exited"  # stara kopia zatrzymana na czas pakowania

    assert run(api, "POST", "/api/apps/bot/power", {"kind": "runtime", "running": True})["job"]["status"] == "ok"
    assert container["state"] == "running"
    assert run(target, "POST", "/api/apps/deploy", spec)["job"]["status"] == "ok"


def test_move_image_app_volumes_and_skips_host_paths(api, ctx, second):
    target, target_ctx = second
    spec = {"slug": "kuma", "source": {"kind": "image", "image": "louislam/uptime-kuma:1"}, "container_port": 3001,
            "volumes": [{"source": "kuma-data", "target": "/app/data"}, {"source": "/mnt/media", "target": "/media"}]}  # fmt: skip
    assert run(api, "POST", "/api/apps/deploy", spec)["job"]["status"] == "ok"
    exported, imported = move(api, ctx, target, target_ctx, "kuma", spec)
    assert exported["job"]["result"]["volumes"] == ["kuma-data"] and exported["job"]["result"]["skipped"] == ["/mnt/media"]
    assert any("/mnt/media" in line for line in exported["lines"])
    packing = [r for r in ctx.docker.api.oneoff_runs if r["image"] == transfer.HELPER_IMAGE]
    assert packing[0]["command"][:2] == ["tar", "czf"] and packing[0]["binds"]["kuma-data"]["mode"] == "ro"
    assert imported["job"]["status"] == "ok", imported["lines"]
    assert any(v["Name"] == "kuma-data" for v in target_ctx.docker.api.volumes_)
    restore = [r for r in target_ctx.docker.api.oneoff_runs if r["image"] == transfer.HELPER_IMAGE]
    assert "tar xzf /in/kuma-data.tar.gz" in restore[0]["command"][-1]


def test_failed_export_restarts_app(api, ctx):
    spec = {"slug": "web", "source": {"kind": "image", "image": "nginx"}, "container_port": 80, "volumes": [{"source": "web-data", "target": "/d"}]}
    assert run(api, "POST", "/api/apps/deploy", spec)["job"]["status"] == "ok"
    ctx.docker.api.crash_images.add(transfer.HELPER_IMAGE)
    result = run(api, "POST", "/api/apps/web/export", {"spec": spec, "stop": True})
    assert result["job"]["status"] == "error"
    container = next(c for c in ctx.docker.api.containers_.values() if c["name"] == "app-web")
    assert container["state"] == "running"
    assert not list(transfer.transfer_dir(ctx.config).glob("*.tar"))


def test_import_rejects_foreign_bundle_and_bad_id(api, ctx, tmp_path):
    work = tmp_path / "evil"
    work.mkdir()
    (work / "manifest.json").write_text('{"slug": "other", "files": false}', encoding="utf-8")
    bundle = transfer.transfer_dir(ctx.config) / "0123456789abcdef.tar"
    bundle.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(bundle, "w") as tar:
        tar.add(work, arcname=".")
    result = run(api, "POST", "/api/apps/mine/import", {"transfer": "0123456789abcdef"})
    assert result["job"]["status"] == "error" and not bundle.exists()
    assert api.request("POST", "/api/apps/mine/import", json={"transfer": "../../etc"}).status_code == 400
    assert api.request("GET", "/api/transfers/nope").status_code == 400


def test_usage_reports_app_containers(api, ctx):
    spec = {"slug": "web", "source": {"kind": "image", "image": "nginx"}, "container_port": 80, "memory_mb": 128}
    assert run(api, "POST", "/api/apps/deploy", spec)["job"]["status"] == "ok"
    first = api.request("GET", "/api/usage").json()
    app = first["apps"]["web"]
    assert app["limit"] == 128 * 1024 * 1024 and app["running"] == 1 and app["mem"] > 0 and app["oom_at"] is None
    assert "ram" in first["host"]
    container = next(c for c in ctx.docker.api.containers_.values() if c["name"] == "app-web")
    container.update(oom=True, restarts=4)
    second = api.request("GET", "/api/usage").json()["apps"]["web"]
    assert second["oom_at"] and second["restarts"] == 4 and second["cpu"] is not None


def test_standby_copy_is_ready_but_stopped(api, ctx):
    """Kopia na zapasowym węźle: strona wstaje na próbę i gaśnie, bot nie rusza nawet na chwilę."""
    web = {"slug": "web", "source": {"kind": "image", "image": "nginx"}, "container_port": 80, "cold": True}
    first = run(api, "POST", "/api/apps/deploy", web)
    assert first["job"]["status"] == "ok" and first["job"]["result"]["host_port"], first["lines"]
    bot = {"slug": "bot", "source": {"kind": "runtime", "runtime": "python-script"}, "cold": True}
    assert run(api, "POST", "/api/apps/deploy", bot)["job"]["status"] == "ok"
    worker = {"slug": "worker", "source": {"kind": "image", "image": "redis"}, "container_port": 6379, "background": True, "cold": True}
    assert run(api, "POST", "/api/apps/deploy", worker)["job"]["status"] == "ok"
    states = {c["name"]: c["state"] for c in ctx.docker.api.containers_.values()}
    assert states["app-web"] == "exited" and states["app-bot"] == states["app-worker"] == "created"
    for slug, kind in (("web", "image"), ("bot", "runtime")):
        assert run(api, "POST", f"/api/apps/{slug}/power", {"kind": kind, "running": True})["job"]["status"] == "ok"
    assert {c["state"] for c in ctx.docker.api.containers_.values() if c["name"] in ("app-web", "app-bot")} == {"running"}
    ctx.docker.api.crash_images.add("nginx:zly")
    broken = run(api, "POST", "/api/apps/deploy", {**web, "slug": "zly", "source": {"kind": "image", "image": "nginx:zly"}})
    assert broken["job"]["status"] == "error"  # kopia, która nie wstaje, nie udaje gotowej


def test_refreshed_copy_replaces_files_without_leaving_backups(ctx, monkeypatch):
    job = type("J", (), {"log": lambda self, text: None})()
    root = ctx.config.sites_dir / "www"

    def bundle(text):
        work = ctx.config.srv_dir / "w"
        work.mkdir(parents=True, exist_ok=True)
        (work / "index.html").write_text(text, encoding="utf-8")
        inner = ctx.config.srv_dir / "bundle"
        inner.mkdir(exist_ok=True)
        transfer._tar_dir(ctx.config, work, inner / "files.tar.gz")
        (inner / "manifest.json").write_text('{"slug": "www", "files": true}', encoding="utf-8")
        tid = transfer.new_id()
        transfer.transfer_dir(ctx.config).mkdir(parents=True, exist_ok=True)
        with tarfile.open(transfer.bundle_path(ctx.config, tid), "w") as tar:
            tar.add(inner, arcname=".")
        return tid

    transfer.import_bundle(ctx, job, "www", bundle("1"), replace=True)
    transfer.import_bundle(ctx, job, "www", bundle("2"), replace=True)
    assert (root / "index.html").read_text() == "2" and not list(root.parent.glob(".bak-www-*"))
    monkeypatch.setattr(transfer, "_import_sftp", lambda *a: (_ for _ in ()).throw(RuntimeError("dysk")))
    with pytest.raises(RuntimeError):
        transfer.import_bundle(ctx, job, "www", bundle("3"), replace=True)
    assert (root / "index.html").read_text() == "2" and not list(root.parent.glob(".bak-www-*"))  # nieudane odświeżenie nic nie psuje
    monkeypatch.undo()
    transfer.import_bundle(ctx, job, "www", bundle("4"))
    assert len(list(root.parent.glob(".bak-www-*"))) == 1  # zwykłe przenosiny dalej odkładają poprzednie pliki


@pytest.mark.parametrize("clone", [False, True])
@pytest.mark.parametrize(("part", "kind"), [("files", "runtime"), ("stack", "compose")])
def test_moved_files_keep_owner_and_permissions(ctx, monkeypatch, part, kind, clone):
    """PostgreSQL (uid 999) w folderze stacka po przenosinach ma swoje pliki, a nie pliki roota."""
    seen = {}

    def chown(self, member, path, numeric_owner):  # prawdziwa zmiana właściciela wymaga roota i Linuksa
        seen[member.name] = (member.uid, member.gid, member.uname, member.mode)

    monkeypatch.setattr(tarfile.TarFile, "chown", chown)
    job = type("J", (), {"log": lambda self, text: None})()
    inner = ctx.config.srv_dir / "bundle"
    inner.mkdir(parents=True)
    with tarfile.open(inner / f"{part}.tar.gz", "w:gz") as tar:
        for name, folder, mode, uid in ((".", True, 0o755, 0), ("./pgdata", True, 0o700, 999), ("./pgdata/PG_VERSION", False, 0o600, 999),
                                        ("./shared", True, 0o2775, 33), ("./shared/a.txt", False, 0o664, 33), ("./run", False, 0o6755, 0)):  # fmt: skip
            info = tarfile.TarInfo(name)
            info.type, info.mode, info.uid, info.gid, info.uname = tarfile.DIRTYPE if folder else tarfile.REGTYPE, mode, uid, uid, "obcy"
            tar.addfile(info)
    (inner / "manifest.json").write_text(json.dumps({"slug": "db", "kind": kind, part: True}), encoding="utf-8")
    tid = transfer.new_id()
    transfer.transfer_dir(ctx.config).mkdir(parents=True, exist_ok=True)
    with tarfile.open(transfer.bundle_path(ctx.config, tid), "w") as tar:
        tar.add(inner, arcname=".")
    slug = "db-2" if clone else "db"
    if clone:
        transfer.import_copy(ctx, job, slug, tid, "db", {})
    else:
        transfer.import_bundle(ctx, job, slug, tid)

    owned = {name.removeprefix("./"): what for name, what in seen.items()}
    assert owned["pgdata"] == (999, 999, None, 0o700) and owned["pgdata/PG_VERSION"] == (999, 999, None, 0o600)
    assert owned["shared"] == (33, 33, None, 0o2775) and owned["shared/a.txt"] == (33, 33, None, 0o664)  # nazwa z innego serwera nic tu nie znaczy
    assert owned["run"] == (0, 0, None, 0o755)  # bez setuid i setgid
    root = ctx.config.sites_dir / slug if part == "files" else compose.stacks_root(ctx.config.stacks_dir, "local") / slug
    assert (root / "pgdata" / "PG_VERSION").is_file()
    if os.name == "posix":
        assert (root / "pgdata").stat().st_mode & 0o7777 == 0o700 and (root / "shared" / "a.txt").stat().st_mode & 0o7777 == 0o664
