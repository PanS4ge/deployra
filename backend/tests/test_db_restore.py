import gzip

import pytest
from deployra_backend.services import docker_svc


def test_restore_dump_uploads_sql_and_runs_restore_command(ctx):
    fake = ctx.docker_for("local")
    cid = fake.api.create_container("postgres:16", name="pg-restore", environment={"POSTGRES_USER": "app", "POSTGRES_DB": "shop"})["Id"]
    fake.api.start(cid)

    res = docker_svc.restore_dump(fake, cid, gzip.compress(b"CREATE TABLE t();"))

    assert res["exit_code"] == 0
    uploaded = [path for path in fake.api._files if path.startswith("/tmp/deployra-restore-")]
    assert len(uploaded) == 1
    assert fake.api._files[uploaded[0]] == b"CREATE TABLE t();"  # w kontenerze leży rozpakowany zrzut


def test_restore_dump_refuses_stopped_container(ctx):
    fake = ctx.docker_for("local")
    cid = fake.api.create_container("postgres:16", name="pg-stopped", environment={"POSTGRES_USER": "app"})["Id"]

    with pytest.raises(ValueError, match="działającego kontenera"):
        docker_svc.restore_dump(fake, cid, gzip.compress(b"SELECT 1;"))


def test_restore_dump_rejects_bad_gzip(ctx):
    fake = ctx.docker_for("local")
    cid = fake.api.create_container("postgres:16", name="pg-bad", environment={"POSTGRES_USER": "app"})["Id"]
    fake.api.start(cid)

    with pytest.raises(ValueError, match="gzip"):
        docker_svc.restore_dump(fake, cid, b"to nie jest gzip")


def test_restore_dump_refuses_non_database(ctx):
    fake = ctx.docker_for("local")
    cid = fake.api.create_container("nginx:alpine", name="web-restore")["Id"]
    fake.api.start(cid)

    with pytest.raises(ValueError, match="nie jest obsługiwane"):
        docker_svc.restore_dump(fake, cid, gzip.compress(b"x"))


# --- zrzut i test kopii --------------------------------------------------------------------------------


def _exec_result(monkeypatch, fake, code, output):
    monkeypatch.setattr(fake.api, "exec_start", lambda *_, **__: output)
    monkeypatch.setattr(fake.api, "exec_inspect", lambda *_: {"ExitCode": code})


def test_failed_dump_is_an_error_not_a_file(ctx, monkeypatch):
    fake = ctx.docker_for("local")
    cid = fake.api.create_container("mariadb:11", name="db-dump", environment={"MARIADB_ROOT_PASSWORD": "x"})["Id"]
    fake.api.start(cid)
    _exec_result(monkeypatch, fake, 127, (None, b"mysqldump: not found"))
    with pytest.raises(ValueError, match="mysqldump: not found"):
        docker_svc.run_quick_action(fake, cid, "dump_sql")
    _exec_result(monkeypatch, fake, 0, (b"-- dump\n", b"[Warning] Using a password on the command line"))
    code, content, is_dump, _ = docker_svc.run_quick_action(fake, cid, "dump_sql")
    assert is_dump and code == 0 and gzip.decompress(content) == b"-- dump\n"  # ostrzeżenie nie psuje pliku


@pytest.fixture
def roomy(monkeypatch):
    import psutil

    monkeypatch.setattr(psutil, "virtual_memory", lambda: type("M", (), {"available": 4 * 1024**3})())


def _database(fake, image="postgres:16", **env):
    return fake.api.create_container(image, name="prawdziwa", environment={"POSTGRES_USER": "app", "POSTGRES_PASSWORD": "x", **env})["Id"]


def test_backup_is_restored_next_to_the_real_database(ctx, monkeypatch, roomy):
    fake = ctx.docker_for("local")
    cid, boxes = _database(fake), []  # zatrzymana: test jej nie potrzebuje
    real = docker_svc.restore_dump

    def restore(client, box, payload):
        boxes.append(fake.api._find(box))
        return real(client, box, payload)

    monkeypatch.setattr(docker_svc, "restore_dump", restore)
    monkeypatch.setattr(fake.api, "_exec_start_plain", lambda exec_id: b"12\n")
    result = docker_svc.restore_test(fake, cid, gzip.compress(b"CREATE TABLE t();"))
    assert result["exit_code"] == 0 and result["tables"] == 12
    box = boxes[0]
    assert box["id"] != cid and box["image"] == "postgres:16" and box["env"]["POSTGRES_USER"] == "app"
    assert box["host_config"]["network_mode"] == "none" and not box["host_config"].get("binds") and not box["ports"]
    assert [c["name"] for c in fake.api.containers_.values() if c["name"].startswith("deployra-dbtest")] == []  # sprzątnięty


def test_mongodb_backup_test_counts_collections(ctx, monkeypatch, roomy):
    fake = ctx.docker_for("local")
    cid = fake.api.create_container("mongo:8", command=["mongod", "--replSet", "rs0"], name="mongo", environment={"MONGO_INITDB_ROOT_USERNAME": "u"})["Id"]
    boxes, real = [], docker_svc.restore_dump
    monkeypatch.setattr(docker_svc, "restore_dump", lambda client, box, payload: (boxes.append(dict(fake.api._find(box))), real(client, box, payload))[1])
    monkeypatch.setattr(fake.api, "_exec_start_plain", lambda exec_id: b"3\n")
    assert docker_svc.restore_test(fake, cid, gzip.compress(b"archiwum"))["tables"] == 3
    assert boxes[0]["image"] == "mongo:8" and "--replSet" not in str(boxes[0].get("command")), boxes[0]


def test_backup_test_cleans_up_after_a_failure(ctx, monkeypatch, roomy):
    fake = ctx.docker_for("local")
    cid = _database(fake)
    with pytest.raises(ValueError, match="gzip"):
        docker_svc.restore_test(fake, cid, b"to nie jest kopia")
    fake.api.crash_images.add("postgres:16")
    with pytest.raises(ValueError, match="nie wystartowała"):
        docker_svc.restore_test(fake, cid, gzip.compress(b"x"))
    assert len(fake.api.containers_) == len([c for c in fake.api.containers_.values() if not c["name"].startswith("deployra-dbtest")])
    assert docker_svc._TEST_LOCK.acquire(blocking=False)
    docker_svc._TEST_LOCK.release()


def test_backup_test_needs_free_memory(ctx, monkeypatch):
    import psutil

    monkeypatch.setattr(psutil, "virtual_memory", lambda: type("M", (), {"available": 200 * 1024**2})())
    fake = ctx.docker_for("local")
    before = len(fake.api.containers_)
    result = docker_svc.restore_test(fake, _database(fake), gzip.compress(b"x"))
    assert result["skipped"] and len(fake.api.containers_) == before + 1


def test_backup_test_counts_memory_of_the_lxc_not_the_machine(ctx, monkeypatch, roomy):
    """Kontener LXC z 1 GB na maszynie, która ma 4 GB wolne: liczy się to, co zostało w kontenerze."""
    fake = ctx.docker_for("local")
    cid = _database(fake)
    neighbour = fake.api.create_container("nginx:alpine", name="sasiad")["Id"]
    fake.api.start(neighbour)
    monkeypatch.setattr(fake, "details", {**fake.details, "MemTotal": 1024**3})
    used = {"mb": 700}
    monkeypatch.setattr(fake.api, "stats", lambda box, **_: {"memory_stats": {"usage": used["mb"] * 1024**2 if box == neighbour else 1024}})
    before = len(fake.api.containers_)
    result = docker_svc.restore_test(fake, cid, gzip.compress(b"x"))
    assert result["skipped"] and "wolne 323 MB" in result["output"] and len(fake.api.containers_) == before
    used["mb"] = 100  # od razu po zwolnieniu pamięci, bez czekania na następny odczyt
    assert docker_svc.restore_test(fake, cid, gzip.compress(b"SELECT 1;"))["exit_code"] == 0
    monkeypatch.setattr(fake, "details", {**fake.details, "MemTotal": 64 * 1024**3})  # zwykły serwer: dalej decyduje jądro
    assert docker_svc._free_memory(fake) == 4096


@pytest.mark.parametrize("image, env", [("nginx:alpine", {}), ("postgres:16", {"POSTGRES_PASSWORD_FILE": "/run/secrets/x"})])
def test_backup_test_refuses_what_it_cannot_start(ctx, roomy, image, env):
    fake = ctx.docker_for("local")
    cid = fake.api.create_container(image, name="inna", environment=env)["Id"]
    with pytest.raises(ValueError):
        docker_svc.restore_test(fake, cid, gzip.compress(b"x"))


def test_backup_test_endpoint(api, ctx, roomy, monkeypatch):
    fake = ctx.docker_for("local")
    _database(fake)
    response = api.request("POST", "/api/containers/prawdziwa/action/restore-test", content=gzip.compress(b"SELECT 1;"))
    assert response.status_code == 200, response.text
    assert response.json()["exit_code"] == 0
    fake.api.start("prawdziwa")
    response = api.request("POST", "/api/containers/prawdziwa/action/restore", content=gzip.compress(b"SELECT 1;"))
    assert response.status_code == 200 and response.json()["exit_code"] == 0, response.text  # nie trafia do action/{action}
    assert api.request("POST", "/api/containers/prawdziwa/action/restart").status_code == 200
    assert api.request("POST", "/api/containers/prawdziwa/action/wymyslona").status_code == 400
