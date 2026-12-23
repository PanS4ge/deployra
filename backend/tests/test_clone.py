"""Klon aplikacji na węźle: dane pod nową nazwą, oryginał rusza zaraz po spakowaniu i nic nie jest nadpisywane."""

from test_transfer import run

from deployra_backend.services import transfer

IMAGE = {"slug": "kuma", "source": {"kind": "image", "image": "louislam/uptime-kuma:1"}, "container_port": 3001,
         "volumes": [{"source": "kuma-data", "target": "/app/data"}]}  # fmt: skip


def container(ctx, name):
    return next(c for c in ctx.docker.api.containers_.values() if c["name"] == name)


def pack(api, slug, spec, **extra):
    done = run(api, "POST", f"/api/apps/{slug}/export", {"spec": spec, "stop": True, "resume": True, **extra})
    assert done["job"]["status"] == "ok", done["lines"]
    return done["job"]["result"]["transfer"], done


def test_image_copy_gets_its_own_volume_and_original_keeps_running(api, ctx):
    assert run(api, "POST", "/api/apps/deploy", IMAGE)["job"]["status"] == "ok"
    api.request("PUT", "/api/sftp/kuma-ftp", json={"slug": "kuma", "password": "tajne-haslo-1"})
    tid, _ = pack(api, "kuma", IMAGE)
    assert container(ctx, "app-kuma")["state"] == "running"  # przerwa trwała tylko tyle, co pakowanie
    done = run(api, "POST", "/api/apps/kuma-2/import", {"transfer": tid, "source": "kuma", "volumes": {"kuma-data": "kuma-2-data"}})
    assert done["job"]["status"] == "ok", done["lines"]
    assert done["job"]["result"] == {"files": False, "volumes": ["kuma-2-data"], "sftp": []}
    assert [v["Name"] for v in ctx.docker.api.volumes_].count("kuma-2-data") == 1
    restore = [r for r in ctx.docker.api.oneoff_runs if r["image"] == transfer.HELPER_IMAGE][-1]
    assert "kuma-data" not in restore["binds"] and restore["binds"]["kuma-2-data"]["mode"] == "rw"  # oryginał nietknięty
    assert "tar xzf /in/kuma-data.tar.gz -C /v" in restore["command"][-1]
    assert "rm -f /v/plugins/DeployraBridge/config.yml" in restore["command"][-1]  # sekret parowania Minecrafta zostaje u oryginału
    assert all(user["slug"] == "kuma" for user in ctx.state.get("sftp_users").values())
    assert not transfer.bundle_path(ctx.config, tid).exists()


def test_copy_never_overwrites_an_existing_volume(api, ctx):
    assert run(api, "POST", "/api/apps/deploy", IMAGE)["job"]["status"] == "ok"
    spec = {**IMAGE, "volumes": [*IMAGE["volumes"], {"source": "kuma-logs", "target": "/logs"}]}
    ctx.docker.api.create_volume("zajety")
    tid, _ = pack(api, "kuma", spec)
    done = run(api, "POST", "/api/apps/kuma-2/import", {"transfer": tid, "source": "kuma", "volumes": {"kuma-data": "kuma-2-data", "kuma-logs": "zajety"}})
    names = [v["Name"] for v in ctx.docker.api.volumes_]
    assert done["job"]["status"] == "error" and "zajety" in done["job"]["error"]
    assert "zajety" in names and "kuma-2-data" not in names  # to, co zdążyło powstać, znika
    tid, _ = pack(api, "kuma", IMAGE)  # ten sam wolumen to nie kopia
    same = run(api, "POST", "/api/apps/kuma-2/import", {"transfer": tid, "source": "kuma", "volumes": {"kuma-data": "kuma-data"}})
    assert same["job"]["status"] == "error"


def test_runtime_copy_with_and_without_data(api, ctx):
    spec = {"slug": "bot", "source": {"kind": "runtime", "runtime": "python-script"}}
    assert run(api, "POST", "/api/apps/deploy", spec)["job"]["status"] == "ok"
    root = ctx.config.sites_dir / "bot"
    (root / "data").mkdir(exist_ok=True)
    (root / "data" / "state.json").write_text("{}", encoding="utf-8")
    for slug, data in (("bot-z", True), ("bot-bez", False)):
        tid, _ = pack(api, "bot", spec, data=data)
        done = run(api, "POST", f"/api/apps/{slug}/import", {"transfer": tid, "source": "bot"})
        assert done["job"]["status"] == "ok", done["lines"]
        copy = ctx.config.sites_dir / slug
        assert (copy / "main.py").is_file() and (copy / "data" / "state.json").exists() is data
        assert run(api, "POST", "/api/apps/deploy", {**spec, "slug": slug})["job"]["status"] == "ok"
    assert (root / "data" / "state.json").is_file() and container(ctx, "app-bot")["state"] == "running"


def test_compose_copy_names_volumes_after_the_new_project(api, ctx):
    compose = "services:\n  web:\n    image: nginx\n    volumes: [dane:/d, wspolny:/w]\nvolumes:\n  dane:\n  wspolny:\n    name: wspolny-stary\n"
    spec = {"slug": "stos", "source": {"kind": "compose", "compose": compose, "expose_service": "web"}, "container_port": 80}
    folder = ctx.config.stacks_dir / "stos"
    folder.mkdir(parents=True)
    (folder / "nginx.conf").write_text("ok", encoding="utf-8")
    (folder / "plugins" / "DeployraBridge").mkdir(parents=True)
    (folder / "plugins" / "DeployraBridge" / "config.yml").write_text("secret: abc", encoding="utf-8")
    project = {"com.docker.compose.project": "stos"}
    ctx.docker.api.create_volume("stos_dane", labels={**project, "com.docker.compose.volume": "dane", "com.docker.compose.config-hash": "abc"})
    ctx.docker.api.create_volume("wspolny-stary", labels={**project, "com.docker.compose.volume": "wspolny"})
    ctx.docker.api.create_volume("f" * 64, labels=project)  # anonimowy
    exported = run(api, "POST", "/api/apps/stos/export", {"spec": spec, "stop": False, "resume": True})
    assert exported["job"]["status"] == "ok", exported["lines"]
    done = run(api, "POST", "/api/apps/stos-2/import",
               {"transfer": exported["job"]["result"]["transfer"], "source": "stos", "volumes": {"wspolny-stary": "stos-2_wspolny"}})  # fmt: skip
    assert done["job"]["status"] == "ok", done["lines"]
    assert sorted(done["job"]["result"]["volumes"]) == ["stos-2_dane", "stos-2_wspolny"]
    labels = {v["Name"]: v.get("Labels") for v in ctx.docker.api.volumes_}
    assert labels["stos-2_dane"] == {"com.docker.compose.project": "stos-2", "com.docker.compose.volume": "dane"}
    assert (ctx.config.stacks_dir / "stos-2" / "nginx.conf").read_text(encoding="utf-8") == "ok"
    assert not (ctx.config.stacks_dir / "stos-2" / "plugins" / "DeployraBridge" / "config.yml").exists()
    assert (ctx.config.stacks_dir / "stos-2" / "deployra.override.yml").exists()
    assert any("f" * 64 in line for line in done["lines"])  # powiedziane, że pominięty


def test_stopped_app_is_not_started_by_copying(api, ctx):
    assert run(api, "POST", "/api/apps/deploy", IMAGE)["job"]["status"] == "ok"
    assert run(api, "POST", "/api/apps/kuma/power", {"kind": "image", "running": False})["job"]["status"] == "ok"
    pack(api, "kuma", IMAGE)
    assert container(ctx, "app-kuma")["state"] == "exited"


def test_wrong_source_leaves_nothing_behind(api, ctx):
    spec = {"slug": "bot", "source": {"kind": "runtime", "runtime": "python-script"}}
    assert run(api, "POST", "/api/apps/deploy", spec)["job"]["status"] == "ok"
    tid, _ = pack(api, "bot", spec)
    done = run(api, "POST", "/api/apps/inny/import", {"transfer": tid, "source": "cudzy"})
    assert done["job"]["status"] == "error" and not (ctx.config.sites_dir / "inny").exists()
    assert not transfer.bundle_path(ctx.config, tid).exists()
