import hashlib
import itertools
import time
from types import SimpleNamespace

import pytest

from deployra_backend import __version__
from deployra_backend.config import Config
from deployra_backend.services import self_update
from deployra_backend.services.native_update import update_agent
from deployra_common.updates import read_kv

REPO = "ghcr.io/pans4ge/deployra-backend"
IMAGE_ENV = ["PATH=/usr/local/bin:/usr/bin", "PYTHONUNBUFFERED=1", "DEPLOYRA_DATA=/var/lib/deployra"]


class Engine:
    """Atrapa demona Dockera na potrzeby podmiany kontenera (inspect / pull / tag / create / rename…)."""

    def __init__(self, data_dir, crash=False, pull_error=None):
        self.data_dir, self.crash, self.pull_error = data_dir, crash, pull_error
        self.ids = itertools.count(1)
        self.images = {f"{REPO}:latest": "sha256:old"}
        self.image_config = {"sha256:old": self._image_cfg("1.1.3"), "sha256:new": self._image_cfg("9.9.9")}
        self.box = {}
        self.created = []
        old = self._add("deployra-backend", "sha256:old", {
            "Image": f"{REPO}:latest", "Hostname": "dom", "Env": IMAGE_ENV + ["DEPLOYRA_NAME=dom"], "Cmd": ["python", "-m", "deployra_backend"],
            "WorkingDir": "/app", "Labels": {"deployra.component": "backend", "org.opencontainers.image.version": "1.1.3",
                                             "com.docker.compose.project": "dom-stack", "deployra.system": "backend"}},
            {"NetworkMode": "host", "CapAdd": ["NET_ADMIN"], "Memory": 192 << 20, "RestartPolicy": {"Name": "unless-stopped"}})  # fmt: skip
        self.box[old]["Mounts"] = [
            {"Type": "bind", "Source": "/var/lib/deployra", "Destination": str(data_dir).replace("\\", "/"), "RW": True},
            {"Type": "bind", "Source": "/var/run/docker.sock", "Destination": "/var/run/docker.sock", "RW": True},
        ]
        self.old = old

    @staticmethod
    def _image_cfg(version):
        return {"Env": IMAGE_ENV, "Cmd": ["python", "-m", "deployra_backend"], "WorkingDir": "/app",
                "Labels": {"deployra.component": "backend", "org.opencontainers.image.version": version}}  # fmt: skip

    def _add(self, name, image, config, host, state="running"):
        cid = hashlib.sha256(f"{next(self.ids)}".encode()).hexdigest()
        self.box[cid] = {"Id": cid, "Name": "/" + name, "Image": image, "Config": config, "HostConfig": host, "RestartCount": 0,
                         "State": {"Status": state, "Running": state == "running", "ExitCode": 0},
                         "NetworkSettings": {"Networks": {"host": {}}}, "Mounts": []}  # fmt: skip
        return cid

    def _find(self, ref):
        for c in self.box.values():
            if ref in (c["Id"], c["Name"].lstrip("/")):
                return c
        raise LookupError(ref)

    # --- API ------------------------------------------------------------------------------
    def inspect_container(self, ref):
        return self._find(ref)

    def containers(self, all=False, filters=None):
        if "label" in (filters or {}):
            key = filters["label"]
            return [{"Id": c["Id"], "Names": [c["Name"]], "Image": c["Config"].get("Image"), "Labels": c["Config"].get("Labels") or {},
                     "State": c["State"]["Status"]} for c in self.box.values() if key in (c["Config"].get("Labels") or {})]  # fmt: skip
        name = (filters or {}).get("name", "")[2:-1]
        return [{"Id": c["Id"], "State": c["State"]["Status"]} for c in self.box.values() if c["Name"].lstrip("/") == name]

    def images(self, filters=None):
        return []

    def inspect_image(self, ref):
        image_id = self.images.get(ref, ref)
        return {"Id": image_id, "Config": self.image_config[image_id]}

    def pull(self, repo, tag=None, stream=False, decode=False):
        if self.pull_error:
            return iter([{"status": "Pulling"}, {"error": self.pull_error}])
        self.images[f"{repo}:{tag}"] = "sha256:new"
        return iter([{"status": f"Pulling from {repo}"}, {"status": "Digest: sha256:abc"}, {"status": "Status: Downloaded newer image"}])

    def tag(self, image, repository, tag=None, force=False):
        self.images[f"{repository}:{tag}"] = self.images[image]

    def stop(self, cid, timeout=None):
        self._find(cid)["State"].update(Status="exited", Running=False)

    def rename(self, cid, name):
        if any(c["Name"] == "/" + name for c in self.box.values()):
            raise RuntimeError(f"Conflict: name {name} in use")
        self._find(cid)["Name"] = "/" + name

    def remove_container(self, cid, force=False):
        self.box.pop(self._find(cid)["Id"])

    def remove_image(self, image):
        if any(c["Image"] == image for c in self.box.values()):
            raise RuntimeError("image in use")

    def create_container_from_config(self, config, name=None):
        body = dict(config)
        host = body.pop("HostConfig")
        body.pop("NetworkingConfig", None)
        self.created.append(config)
        cid = self._add(name, self.images.get(config["Image"], config["Image"]), body, host, state="created")
        return {"Id": cid}

    def connect_container_to_network(self, *a, **kw):
        pass

    def start(self, cid):
        c = self._find(cid)
        if c["Image"] == "sha256:new" and self.crash:
            c["State"].update(Status="exited", Running=False, ExitCode=1)
            return
        c["State"].update(Status="running", Running=True)
        status = read_kv(self.data_dir / "update" / "status")
        if c["Image"] == "sha256:new" and status.get("version"):  # nowy backend po starcie zgłasza wersję
            (self.data_dir / "update" / "booted").write_text(f"version={status['version']}\nupdated={int(time.time())}\n", encoding="utf-8")

    def logs(self, cid, tail=None):
        return b"Traceback: boom\n"

    def create_host_config(self, **kw):
        return kw

    def create_container(self, image, command=None, name=None, environment=None, labels=None, host_config=None):
        cid = self._add(name, image, {"Cmd": command, "Env": environment, "Labels": labels}, host_config, state="created")
        return {"Id": cid}


def test_clone_keeps_user_settings_only(tmp_path):
    engine = Engine(tmp_path)
    info = engine.inspect_container("deployra-backend")
    body = self_update.clone(info, engine.image_config["sha256:old"], f"{REPO}:latest")
    assert body["Env"] == ["DEPLOYRA_NAME=dom"]  # zmienne obrazu daje nowy obraz
    assert "Cmd" not in body and "WorkingDir" not in body
    assert body["Labels"] == {"com.docker.compose.project": "dom-stack", "deployra.system": "backend"}  # stack Portainera zostaje
    assert body["HostConfig"]["NetworkMode"] == "host" and body["HostConfig"]["Memory"] == 192 << 20
    assert "NetworkingConfig" not in body and body["Hostname"] == "dom"


def test_apply_replaces_container(tmp_path):
    engine = Engine(tmp_path)
    assert self_update.apply(engine, tmp_path, engine.old, "9.9.9", poll=0.01)
    new = engine.inspect_container("deployra-backend")
    assert new["Id"] != engine.old and new["Image"] == "sha256:new" and new["State"]["Running"]
    assert new["Config"]["Image"] == f"{REPO}:latest" and engine.images[f"{REPO}:latest"] == "sha256:new"
    assert "DEPLOYRA_NAME=dom" in new["Config"]["Env"]
    assert list(engine.box) == [new["Id"]]  # stary kontener usunięty
    status = read_kv(tmp_path / "update" / "status")
    assert status["state"] == "done" and status["version"] == "9.9.9"
    assert "Updated to 9.9.9" in (tmp_path / "update" / "log").read_text(encoding="utf-8")


def test_apply_rolls_back_when_new_version_dies(tmp_path):
    engine = Engine(tmp_path, crash=True)
    assert not self_update.apply(engine, tmp_path, engine.old, "9.9.9", poll=0.01)
    back = engine.inspect_container("deployra-backend")
    assert back["Id"] == engine.old and back["State"]["Running"] and len(engine.box) == 1
    status = read_kv(tmp_path / "update" / "status")
    assert status["state"] == "error" and status["step"] == "rolled_back" and "exit code 1" in status["message"]
    assert "Traceback: boom" in (tmp_path / "update" / "log").read_text(encoding="utf-8")


def test_apply_pull_failure_leaves_container(tmp_path):
    engine = Engine(tmp_path, pull_error="unauthorized")
    assert not self_update.apply(engine, tmp_path, engine.old, "9.9.9")
    assert engine.inspect_container("deployra-backend")["State"]["Running"] and len(engine.box) == 1
    status = read_kv(tmp_path / "update" / "status")
    assert status["step"] == "pull_failed" and "unauthorized" in status["message"]


def test_backend_launches_helper(tmp_path, monkeypatch):
    monkeypatch.setenv("DEPLOYRA_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("DEPLOYRA_UPDATE_DIR", str(tmp_path / "sidecar"))
    config = Config()
    engine = Engine(config.data_dir)
    monkeypatch.setenv("DEPLOYRA_CONTAINER", "deployra-backend")
    config = Config()
    agent = update_agent(config, lambda: SimpleNamespace(api=engine))
    assert agent.info()["mode"] == "image"
    info = agent.request("v9.9.9")
    assert info["state"] == "running" and info["step"] == "launching" and info["target"] == "9.9.9"
    helper = engine.inspect_container("deployra-backend-update")
    assert helper["Config"]["Cmd"] == ["python", "-m", "deployra_backend.services.self_update", engine.old, "9.9.9"]
    assert helper["Image"] == "sha256:old" and helper["HostConfig"]["auto_remove"] and helper["HostConfig"]["network_mode"] == "none"
    assert set(helper["HostConfig"]["binds"]) == {"/var/lib/deployra", "/var/run/docker.sock"}

    # pomocnik w toku → druga prośba odbita; nowy backend po starcie zgłasza wersję
    engine.start(helper["Id"])
    with pytest.raises(LookupError):
        agent.request("9.9.9")
    status = {"state": "running", "version": __version__}
    (config.data_dir / "update" / "status").write_text("".join(f"{k}={v}\n" for k, v in status.items()), encoding="utf-8")
    self_update.mark_booted(config)
    assert read_kv(config.data_dir / "update" / "booted")["version"] == __version__


def test_without_container_falls_back_to_sidecar(tmp_path, monkeypatch):
    monkeypatch.setenv("DEPLOYRA_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("DEPLOYRA_UPDATE_DIR", str(tmp_path / "sidecar"))
    agent = update_agent(Config(), lambda: SimpleNamespace(api=Engine(tmp_path)))  # nie wiadomo, który kontener jest nasz
    assert agent.info()["available"] is False
    (tmp_path / "sidecar").mkdir()
    (tmp_path / "sidecar" / "agent").write_text(f"mode=source\nupdated={int(time.time())}\n", encoding="utf-8")
    assert agent.info()["mode"] == "source"


PANEL_REPO = "ghcr.io/pans4ge/deployra-panel"


def add_panel(engine, health=None):
    cid = engine._add("deployra-panel", "sha256:oldpanel", {"Image": f"{PANEL_REPO}:latest", "Env": ["DEPLOYRA_LANG=pl"],
                                                             "Labels": {"deployra.component": "panel"}},
                      {"NetworkMode": "bridge", "RestartPolicy": {"Name": "unless-stopped"}})  # fmt: skip
    engine.images[f"{PANEL_REPO}:latest"] = "sha256:oldpanel"
    engine.image_config["sha256:oldpanel"] = {"Env": [], "Labels": {"deployra.component": "panel"}}
    engine.health = health
    return cid


def test_backend_lists_and_updates_panel_on_same_host(tmp_path, monkeypatch):
    monkeypatch.setenv("DEPLOYRA_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("DEPLOYRA_UPDATE_DIR", str(tmp_path / "sidecar"))
    monkeypatch.setenv("DEPLOYRA_CONTAINER", "deployra-backend")
    config = Config()
    engine = Engine(config.data_dir)
    panel_id = add_panel(engine)
    agent = update_agent(config, lambda: SimpleNamespace(api=engine))
    assert [(p["name"], p["component"]) for p in agent.peers()] == [("deployra-panel", "panel")]
    started = agent.request_peer(panel_id, "v9.9.9")
    assert started == {"name": "deployra-panel", "component": "panel", "target": "9.9.9"}
    helper = engine.inspect_container("deployra-panel-update")
    assert helper["Config"]["Cmd"] == ["python", "-m", "deployra_backend.services.self_update", panel_id, "9.9.9", "panel"]
    assert helper["Image"] == "sha256:old"  # pomocnik z obrazu backendu — panel nie potrzebuje docker.sock
    assert agent.peers()[0]["state"] == "running" and agent.peers()[0]["target"] == "9.9.9"
    with pytest.raises(LookupError):  # backend nie podmieni dowolnego kontenera, tylko panel/bramkę
        agent.request_peer(engine.old, "9.9.9")


def test_apply_replaces_panel_and_records_peer_status(tmp_path):
    engine = Engine(tmp_path)
    panel_id = add_panel(engine)
    assert self_update.apply(engine, tmp_path, panel_id, "9.9.9", poll=0.01, component="panel", settle=0)
    new = engine.inspect_container("deployra-panel")
    assert new["Id"] != panel_id and new["Image"] == "sha256:new" and new["State"]["Running"]
    assert new["Config"]["Env"] == ["DEPLOYRA_LANG=pl"]
    assert read_kv(tmp_path / "update" / "peers" / "deployra-panel" / "status")["state"] == "done"
    assert not (tmp_path / "update" / "status").exists()  # stan backendu nietknięty


def test_unavailable_updater_reports_reason(tmp_path, monkeypatch):
    monkeypatch.setenv("DEPLOYRA_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("DEPLOYRA_UPDATE_DIR", str(tmp_path / "sidecar"))
    agent = update_agent(Config(), lambda: SimpleNamespace(api=Engine(tmp_path)))
    assert agent.info()["reason"] == "no_container"


def test_recreate_peer_adds_net_admin_even_when_image_unchanged(tmp_path, monkeypatch):
    monkeypatch.setenv("DEPLOYRA_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("DEPLOYRA_UPDATE_DIR", str(tmp_path / "sidecar"))
    monkeypatch.setenv("DEPLOYRA_CONTAINER", "deployra-backend")
    config = Config()
    engine = Engine(config.data_dir)
    gw_repo = "ghcr.io/pans4ge/deployra-wg"
    gw_id = engine._add("deployra-gateway", "sha256:samegw", {"Image": f"{gw_repo}:3.2.9", "Env": ["DEPLOYRA_LANG=pl"],
                                                                "Labels": {"deployra.component": "gateway"}},
                        {"NetworkMode": "host", "RestartPolicy": {"Name": "unless-stopped"}})  # fmt: skip
    engine.images[f"{gw_repo}:3.2.9"] = "sha256:samegw"
    engine.image_config["sha256:samegw"] = {"Env": [], "Labels": {"deployra.component": "gateway"}}
    monkeypatch.setattr(engine, "pull", lambda repo, tag="latest", **kw: iter([{"status": "Status: Image is up to date"}]))

    agent = update_agent(config, lambda: SimpleNamespace(api=engine))
    started = agent.request_peer(gw_id, "3.2.9", add_caps=["NET_ADMIN"])
    assert started == {"name": "deployra-gateway", "component": "gateway", "target": "3.2.9"}
    helper = engine.inspect_container("deployra-gateway-update")
    assert helper["Config"]["Cmd"] == ["python", "-m", "deployra_backend.services.self_update", gw_id, "3.2.9", "gateway", "--add-cap", "NET_ADMIN"]

    assert self_update.apply(engine, config.data_dir, gw_id, "3.2.9", poll=0.01, component="gateway", settle=0, add_caps=["NET_ADMIN"])
    new = engine.inspect_container("deployra-gateway")
    assert new["Id"] != gw_id and new["Image"] == "sha256:samegw"
    assert new["HostConfig"]["CapAdd"] == ["NET_ADMIN"]
    assert new["Config"]["Env"] == ["DEPLOYRA_LANG=pl"]
    assert f"{gw_repo}:3.2.9" in engine.images  # tego samego obrazu nie usuwamy
    assert read_kv(config.data_dir / "update" / "peers" / "deployra-gateway" / "status")["state"] == "done"


def _running(config, step="pulling", version="9.9.9", age=0):
    directory = config.data_dir / "update"
    directory.mkdir(parents=True, exist_ok=True)
    text = f"state=running\nversion={version}\nstep={step}\nmessage=\nupdated={int(time.time()) - age}\n"
    (directory / "status").write_text(text, encoding="utf-8")


def test_interrupted_update_is_reported_and_can_be_retried(tmp_path, monkeypatch):
    monkeypatch.setenv("DEPLOYRA_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("DEPLOYRA_UPDATE_DIR", str(tmp_path / "sidecar"))
    monkeypatch.setenv("DEPLOYRA_CONTAINER", "deployra-backend")
    config = Config()
    engine = Engine(config.data_dir)
    agent = update_agent(config, lambda: SimpleNamespace(api=engine))

    helper = engine._add("deployra-backend-update", "sha256:old", {"Image": "x"}, {})
    _running(config)
    assert agent.info()["state"] == "running"  # pomocnik pracuje
    engine.remove_container(helper)
    _running(config, step="launching")
    assert agent.info()["state"] == "running"  # pomocnik dopiero powstaje
    _running(config, step="launching", age=self_update.LAUNCH_SECONDS + 5)
    assert agent.info()["step"] == "interrupted"

    _running(config)  # serwer się zrestartował, pomocnika nie ma
    info = agent.info()
    assert info["state"] == "error" and info["step"] == "interrupted" and info["target"] == "9.9.9"
    _running(config)
    assert agent.request("9.9.9")["step"] == "launching"  # ponowienie od razu, bez czekania pół godziny

    engine.remove_container("deployra-backend-update")
    _running(config, step="verifying", version=__version__)
    assert agent.info()["state"] == "done"  # nowa wersja już działa


def test_interrupted_check_needs_docker(tmp_path, monkeypatch):
    monkeypatch.setenv("DEPLOYRA_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("DEPLOYRA_UPDATE_DIR", str(tmp_path / "sidecar"))
    monkeypatch.setenv("DEPLOYRA_CONTAINER", "deployra-backend")
    config = Config()
    engine = Engine(config.data_dir)
    agent = update_agent(config, lambda: SimpleNamespace(api=engine))
    _running(config)

    def broken(**_):
        raise RuntimeError("docker is starting")

    monkeypatch.setattr(engine, "containers", broken)
    assert agent.info()["state"] == "running"
