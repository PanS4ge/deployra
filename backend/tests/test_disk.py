"""Sprzątanie dysku usuwa tylko to, co da się odzyskać, a zużycie liczy się osobno dla każdej aplikacji."""

import time

import pytest
from deployra_backend.services import disk


@pytest.fixture
def docker(ctx, monkeypatch):
    fake = ctx.docker_for("local").api
    ages, digests, calls = {}, {}, []
    original = fake.inspect_image

    def add(name, age_days, tags=None, pulled=True, **more):
        ident = f"sha256:{name}"
        fake.images_.append({"Id": ident, "RepoTags": tags if tags is not None else [name], "Size": 1000, **more})
        ages[ident], digests[ident] = age_days, [f"{name}@sha256:x"] if pulled else []

    def inspect(image):
        if image not in ages:
            return original(image)
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S.123Z", time.gmtime(time.time() - ages[image] * 86400))
        return {"Id": image, "RepoDigests": digests[image], "Metadata": {"LastTagTime": stamp}}

    def remove(tag, force=False):
        assert not force
        calls.append(tag)

    fake.images_.clear()
    monkeypatch.setattr(fake, "inspect_image", inspect)
    monkeypatch.setattr(fake, "remove_image", remove)
    ctx.state.update(apps={"sklep": {"image": "deployra/sklep:b2", "previous_image": "deployra/sklep:b1"}})
    return type("D", (), {"api": fake, "add": staticmethod(add), "removed": calls})


def test_deep_cleanup_keeps_everything_that_is_needed(ctx, docker):
    docker.add("stary:1", 30)
    docker.add("swiezy:1", 2)
    docker.add("wlasny:dev", 90, pulled=False)  # zbudowany ręcznie na serwerze, nie do odzyskania
    docker.add("deployra/sklep:b1", 60, pulled=False)  # do „Cofnij”
    docker.add("deployra/sklep:b0", 60, pulled=False)  # tych pilnuje samo wdrożenie
    docker.add("deployra/usunieta:b1", 60, pulled=False)
    docker.add("nginx:alpine", 300)  # wejście węzła
    docker.add("ghcr.io/x/panel:5", 300, Labels={"deployra.component": "panel"})
    docker.add("bez-nazwy", 300, tags=[])
    box = docker.api.create_container("uzywany:1", name="stoi")["Id"]
    docker.api.images_.append({"Id": docker.api._image_id("uzywany:1"), "RepoTags": ["uzywany:1"], "Size": 5})
    assert docker.api.containers_[box]["state"] != "running"
    result = disk.cleanup(ctx, deep=True, days=7)
    assert sorted(docker.removed) == ["deployra/usunieta:b1", "stary:1"] == sorted(result["images"]) and result["freed"] > 0 and not result["errors"]


def test_light_cleanup_only_prunes_cache_and_unnamed(ctx, docker, monkeypatch):
    filters = {}

    def prune_images(filters=None, _seen=filters):
        _seen["images"] = filters
        return {"SpaceReclaimed": 5}

    monkeypatch.setattr(docker.api, "prune_images", prune_images)
    monkeypatch.setattr(docker.api, "prune_builds", lambda filters=None: (_ for _ in ()).throw(RuntimeError("API 1.24")))
    docker.add("stary:1", 300)
    result = disk.cleanup(ctx)
    assert not docker.removed and filters["images"] == {"dangling": True, "until": "24h"}
    assert "API 1.24" in result["errors"][0]  # stary Docker bez cache nie psuje reszty


def test_cleanup_waits_for_running_jobs(ctx, docker, monkeypatch):
    docker.add("stary:1", 300)
    monkeypatch.setattr(ctx.jobs, "list", lambda: [type("J", (), {"done": False})()])
    assert disk.cleanup(ctx, deep=True)["busy"] and not docker.removed


def test_usage_counts_volumes_files_and_the_site_folder(ctx, docker, monkeypatch):
    ctx.state.update(apps={"sklep": {}, "stos": {}, "pusta": {}})
    data = {
        "Volumes": [{"Name": "sklep-dane", "UsageData": {"Size": 100}}, {"Name": "stos_db", "Labels": {"com.docker.compose.project": "stos"}, "UsageData": {"Size": 30}},
                    {"Name": "obcy", "UsageData": {"Size": 9999}}, {"Name": "nieznany", "UsageData": {"Size": -1}}],
        "Containers": [{"Labels": {"deployra.app": "sklep"}, "SizeRw": 7, "Mounts": [{"Type": "volume", "Name": "sklep-dane"}, {"Type": "volume", "Name": "nieznany"}]},
                       {"Labels": {"com.docker.compose.project": "stos"}, "SizeRw": 1, "Mounts": [{"Type": "volume", "Name": "stos_db"}]},
                       {"Labels": {}, "SizeRw": 500, "Mounts": [{"Type": "volume", "Name": "obcy"}]}],
    }  # fmt: skip
    monkeypatch.setattr(docker.api, "df", lambda: data)
    folder = ctx.config.sites_dir / "sklep" / "img"
    folder.mkdir(parents=True)
    (folder / "a.bin").write_bytes(b"x" * 5000)
    apps = disk.usage(ctx, fresh=True)["apps"]
    assert apps["stos"] == 31 and apps["sklep"] >= 107 + 4096 and "pusta" not in apps
    data["Containers"].clear()
    assert disk.usage(ctx)["apps"] == apps  # drogie liczenie z pamięci
    assert disk.usage(ctx, fresh=True)["apps"]["stos"] == 30


def test_endpoints(api):
    assert api.request("GET", "/api/disk/apps?fresh=true").status_code == 200
    assert api.request("POST", "/api/disk/cleanup", {"deep": True, "days": 3}).json()["busy"] is False
    assert api.request("POST", "/api/disk/cleanup", {"days": 0}).status_code == 422
