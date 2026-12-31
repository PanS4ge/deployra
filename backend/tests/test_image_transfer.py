"""Obraz zbudowany na jednym węźle i uruchomiony na drugim: paczka, wczytanie, sprzątanie i odmowy."""

import gzip
import shutil

import pytest

from deployra_backend.services import git_build, transfer
from deployra_common.schemas import AppSpec

SHA = "a1" * 20
TAG = f"deployra/sklep:{SHA[:12]}"
SPEC = {"slug": "sklep", "source": {"kind": "git", "git_url": "https://github.com/ktos/sklep.git"}, "container_port": 3000}


@pytest.fixture
def builds(ctx, monkeypatch):
    """Git i `docker build` bez sieci: zbudowany obraz pojawia się w atrapie Dockera."""
    made = []

    def checkout(_job, builds_dir, _data, slug, *_):
        (builds_dir / slug / "repo").mkdir(parents=True, exist_ok=True)
        return builds_dir / slug / "repo", SHA

    def build(_job, _repo, _dockerfile, _context, tag, **_):
        made.append(tag)
        ctx.docker_for("local").api.images_.insert(0, {"Id": f"sha256:{len(made)}", "RepoTags": [tag], "Created": len(made)})

    monkeypatch.setattr(git_build, "checkout", checkout)
    monkeypatch.setattr(git_build, "build", build)
    monkeypatch.setattr(git_build, "subject", lambda _repo: "Poprawka koszyka")
    return made


def run(api, method, path, **kwargs):
    started = api.request(method, path, **kwargs)
    assert started.status_code == 200, started.text
    return api.wait_job(started.json()["job"]["id"])["job"]


def test_image_is_built_packed_loaded_and_started(api, ctx, builds):
    result = run(api, "POST", "/api/apps/sklep/image", json=SPEC)["result"]
    assert (result["image"], result["sha"], result["subject"]) == (TAG, SHA, "Poprawka koszyka")
    bundle = transfer.bundle_path(ctx.config, result["transfer"])
    assert len(gzip.decompress(bundle.read_bytes())) == result["size"]
    assert "sklep" not in ctx.state.get("apps", {})  # węzeł budujący niczego nie uruchamia
    assert api.request("DELETE", "/api/apps/sklep/image").json() == {"removed": 1}
    assert not (ctx.config.builds_dir / "sklep").exists() and api.request("GET", f"/api/apps/sklep/image/{SHA}").json() == {"present": False}

    done = run(api, "POST", "/api/apps/deploy", json={**SPEC, "prebuilt": result})
    assert done["status"] == "ok" and (done["result"]["image"], done["result"]["sha"], done["result"]["subject"]) == (TAG, SHA, "Poprawka koszyka")
    assert builds == [TAG] and not bundle.exists()  # drugi raz już się nie buduje
    assert api.request("GET", f"/api/apps/sklep/image/{SHA}").json() == {"present": True}
    assert api.request("DELETE", "/api/apps/sklep/image").json() == {"removed": 0}  # działającej aplikacji nie rusza


def test_broken_or_foreign_package_is_refused(api, ctx, builds):
    lost = {"transfer": "0" * 16, "image": TAG, "sha": SHA}
    assert run(api, "POST", "/api/apps/deploy", json={**SPEC, "prebuilt": lost})["status"] == "error"

    result = run(api, "POST", "/api/apps/sklep/image", json=SPEC)["result"]
    ctx.docker_for("local").api.images_.clear()
    other = {**result, "image": "deployra/sklep:" + "b" * 12}  # w paczce jest co innego, niż zapowiedziano
    job = run(api, "POST", "/api/apps/deploy", json={**SPEC, "prebuilt": other})
    assert job["status"] == "error" and not transfer.bundle_path(ctx.config, result["transfer"]).exists()
    for bad in ({"image": "nginx:latest"}, {"transfer": "../x"}, {"sha": "HEAD"}):
        with pytest.raises(ValueError):
            AppSpec.model_validate({**SPEC, "prebuilt": {**result, **bad}})


def test_only_dockerfile_apps_and_only_with_room(api, ctx, builds, monkeypatch):
    static = {**SPEC, "source": {**SPEC["source"], "git_static_dir": "public"}, "container_port": None}
    assert run(api, "POST", "/api/apps/sklep/image", json=static)["status"] == "error"
    assert api.request("POST", "/api/apps/inna/image", json=SPEC).status_code == 400
    full = shutil.disk_usage(ctx.config.srv_dir)._replace(free=1024**2)
    monkeypatch.setattr(shutil, "disk_usage", lambda _path: full)
    assert run(api, "POST", "/api/apps/sklep/image", json=SPEC)["status"] == "error" and builds == []
