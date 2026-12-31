"""Kopia zwykłego stacka, jej odtworzenie i próba odtworzenia bez dotykania danych."""

import hashlib
import tarfile

import pytest

from deployra_backend.services import compose, stacks, transfer
from deployra_common.hmac_auth import sign
from test_stacks import Cli

TEXT = "services:\n  web:\n    image: nginx:1.27\n"


@pytest.fixture
def cli(ctx, monkeypatch):
    fake = Cli(ctx)
    monkeypatch.setattr(compose, "run_streaming", fake)
    for key, value in (("CALM", 0.0), ("LIMIT", 0.05), ("POLL", 0.01)):
        monkeypatch.setattr(stacks, key, value)
    return fake


def run(api, method, path, json=None):
    response = api.request(method, path, json=json)
    assert response.status_code == 200, response.text
    return api.wait_job(response.json()["job"]["id"])


@pytest.fixture
def stack(api, ctx, cli, monkeypatch):
    assert run(api, "PUT", "/api/stacks/moj_sklep", {"compose": TEXT, "env": {"HASLO": "a"}})["job"]["status"] == "ok"
    root = ctx.config.stacks_dir / "moj_sklep"
    (root / "dane").mkdir()
    (root / "dane" / "x.txt").write_text("stare", encoding="utf-8")
    docker = ctx.docker.api
    docker.create_volume("moj_sklep_baza", labels={"com.docker.compose.project": "moj_sklep", "com.docker.compose.volume": "baza"})
    real = docker.containers
    binds = [{"Type": "bind", "Source": s} for s in ("/mnt/zdjecia", f"{root}/dane", "/var/run/docker.sock", "/etc/localtime", "/")]
    monkeypatch.setattr(docker, "containers", lambda **kw: [{**c, "Mounts": binds} for c in real(**kw)])
    return root


def upload(api, content):
    headers = sign(api.secret, "POST", "/api/transfers", b"", body_sha256=hashlib.sha256(content).hexdigest())
    return api.client.post("/api/transfers", content=content, headers={**headers, "Content-Type": "application/octet-stream"}).json()["transfer"]


def export(api, **body):
    done = run(api, "POST", "/api/stacks/moj_sklep/export", body)
    assert done["job"]["status"] == "ok", done["lines"]
    return done, api.request("GET", f"/api/transfers/{done['job']['result']['transfer']}").content


def test_backup_and_restore(api, ctx, cli, stack):
    assert api.request("GET", "/api/stacks/moj_sklep/data").json() == {"volumes": ["moj_sklep_baza"], "folders": ["/mnt/zdjecia"]}
    done, content = export(api, stop=True, folders=["/mnt/zdjecia", "/var/run/docker.sock"])
    assert [c[0] for c in cli.calls[-2:]] == ["stop", "start"]
    assert done["job"]["result"]["volumes"] == ["moj_sklep_baza"]
    packed = [r["binds"] for r in ctx.docker.api.oneoff_runs]
    assert "/mnt/zdjecia" in packed[1] and not any("/var/run/docker.sock" in b for b in packed)

    (stack / "dane" / "x.txt").write_text("nowe", encoding="utf-8")
    compose.write_stack(ctx.config.stacks_dir, "moj_sklep", TEXT + "# zmiana\n", {})
    done = run(api, "POST", "/api/stacks/moj_sklep/import", {"transfer": upload(api, content)})
    assert done["job"]["status"] == "ok", done["lines"]
    assert (stack / "dane" / "x.txt").read_text(encoding="utf-8") == "stare"
    assert compose.read_stack(ctx.config.stacks_dir, "moj_sklep")["env"] == {"HASLO": "a"} and cli.calls[-1][0] == "up"
    assert [p.name for p in ctx.config.stacks_dir.iterdir() if p.name.startswith(".bak-moj_sklep")]


def test_skipped_folder_is_named_in_the_log(api, cli, stack):
    done, _ = export(api)
    assert any("/mnt/zdjecia" in line for line in done["lines"]) and not any(c[0] == "stop" for c in cli.calls)


def test_unknown_stack(api, cli):
    assert api.request("POST", "/api/stacks/obcy/export", json={}).status_code == 404


def test_verify_reads_everything_and_changes_nothing(api, ctx, cli, stack):
    _, content = export(api)
    before = (stack / "dane" / "x.txt").stat().st_mtime_ns
    done = run(api, "POST", f"/api/transfers/{upload(api, content)}/verify")
    assert done["job"]["status"] == "ok" and done["job"]["result"]["parts"] == 2 and done["job"]["result"]["files"] >= 4
    assert (stack / "dane" / "x.txt").stat().st_mtime_ns == before
    assert not [p for p in transfer.transfer_dir(ctx.config).iterdir() if p.name.startswith(".in-")]


def damaged(content, tmp_path, change):
    (tmp_path / "a.tar").write_bytes(content)
    with tarfile.open(tmp_path / "a.tar") as tar:
        tar.extractall(tmp_path / "x", filter="data")
    change(tmp_path / "x")
    with tarfile.open(tmp_path / "b.tar", "w") as tar:
        tar.add(tmp_path / "x", arcname=".")
    return (tmp_path / "b.tar").read_bytes()


def cut(root):
    path = root / "stack.tar.gz"
    path.write_bytes(path.read_bytes()[:-30])


@pytest.mark.parametrize("change", [cut, lambda root: (root / "volumes/moj_sklep_baza.tar.gz").unlink()], ids=["obcięte", "brak wolumenu"])
def test_damaged_backup_is_found_and_never_replaces_data(api, ctx, cli, stack, tmp_path, change):
    _, content = export(api)
    bad = damaged(content, tmp_path, change)
    assert run(api, "POST", f"/api/transfers/{upload(api, bad)}/verify")["job"]["status"] == "error"
    (stack / "dane" / "x.txt").write_text("nowe", encoding="utf-8")
    assert run(api, "POST", "/api/stacks/moj_sklep/import", {"transfer": upload(api, bad)})["job"]["status"] == "error"
    assert (stack / "dane" / "x.txt").read_text(encoding="utf-8") == "nowe" and cli.calls[-1][0] == "up"


def test_deployment_reports_what_it_ran(api, ctx):
    spec = {"slug": "web", "source": {"kind": "image", "image": "nginx:1.27"}, "container_port": 80}
    result = run(api, "POST", "/api/apps/deploy", spec)["job"]["result"]
    digest = ctx.docker.api.image_digest("nginx:1.27")
    assert result["digest"] == digest and result["repo"] == "nginx"
    pulled = len(ctx.docker.api.pulled)
    spec["source"]["image"] = f"nginx@{digest}"
    assert run(api, "POST", "/api/apps/deploy", spec)["job"]["status"] == "ok"
    assert len(ctx.docker.api.pulled) == pulled  # ten sam obraz jest już na serwerze


# --- mały serwer --------------------------------------------------------------------------------------


@pytest.fixture
def disk(monkeypatch):
    """Dysk 10 GB; ile jest wolne, ustawia test."""
    state = {"free": 5 << 30}
    monkeypatch.setattr(transfer.shutil, "disk_usage", lambda path: type("D", (), {"total": 10 << 30, "used": 0, "free": state["free"]})())
    return state


def leftovers(ctx):
    return [p.name for p in transfer.transfer_dir(ctx.config).iterdir()]


def test_packing_stops_before_the_disk_is_full(api, ctx, cli, stack, disk):
    disk["free"] = 400 << 20  # zapas to 5% z 10 GB
    done = run(api, "POST", "/api/stacks/moj_sklep/export", {"stop": True, "folders": []})
    assert done["job"]["status"] == "error" and "400" in done["job"]["error"]
    assert not leftovers(ctx) and [c[0] for c in cli.calls[-2:]] == ["stop", "start"]  # stack działa dalej


def test_running_helper_is_stopped_when_space_runs_out(ctx, disk, monkeypatch):
    docker, killed = ctx.docker.api, []
    monkeypatch.setattr(transfer, "WATCH", 0.01)

    def wait(cid, timeout=None):
        disk["free"] = 0  # coś innego zapełnia dysk w trakcie pakowania
        while not killed:
            transfer.time.sleep(0.01)
        return {"StatusCode": 137}

    monkeypatch.setattr(docker, "wait", wait)
    monkeypatch.setattr(docker, "kill", killed.append, raising=False)
    seen = {}
    real = docker.create_host_config
    monkeypatch.setattr(docker, "create_host_config", lambda **kw: seen.update(kw) or real(**kw))
    with pytest.raises(transfer.JobFailed, match="miejsca"):
        transfer._helper(ctx, transfer.Job("x", "x"), {}, ["true"])
    assert len(killed) == 1 and seen["cpu_shares"] < 1024


def test_no_room_to_test_or_restore(api, ctx, cli, stack, disk):
    _, content = export(api)
    first, second = upload(api, content), upload(api, content)
    disk["free"] = 100 << 20
    done = run(api, "POST", f"/api/transfers/{first}/verify")
    assert done["job"]["status"] == "ok" and "100" in done["job"]["result"]["skipped"]
    assert run(api, "POST", "/api/stacks/moj_sklep/import", {"transfer": second})["job"]["status"] == "error"
    assert (stack / "dane" / "x.txt").read_text(encoding="utf-8") == "stare"
    headers = sign(api.secret, "POST", "/api/transfers", b"", body_sha256=hashlib.sha256(content).hexdigest())
    refused = api.client.post("/api/transfers", content=content, headers={**headers, "Content-Type": "application/octet-stream"})
    assert refused.status_code == 507


def test_restore_counts_what_will_really_be_added(ctx):
    ctx.docker.api.create_volume("jest")
    manifest = {"volumes": [{"name": "jest"}, {"name": "nowy"}]}
    found = {"stack.tar.gz": {"size": 5}, "volumes/jest.tar.gz": {"size": 100}, "volumes/nowy.tar.gz": {"size": 30}}
    assert transfer._unpacked(ctx, manifest, found) == 35
