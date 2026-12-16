"""Bramka w sieci kontenera wg-easy → sieć hosta. Atrapa Dockera pilnuje tych samych zasad co prawdziwy:
unikalne nazwy, zajęty port, zakaz opcji sieciowych przy `container:`, sieć właściciela musi istnieć."""

import itertools
import time
from copy import deepcopy
from types import SimpleNamespace

import pytest

from deployra_backend.services import host_network
from deployra_common.jobs import JobFailed

PHONE, LAPTOP = "telefon=", "laptop="


class Api:
    def __init__(self, returns=(PHONE,), wg_up=True, broken=()):
        self.c, self.ids, self.execs = {}, itertools.count(1), {}
        self.returns, self.wg_up, self.broken = returns, wg_up, set(broken)

    def add(self, name, image, mode="bridge", running=True, **host):
        cid = f"{next(self.ids):064x}"
        self.c[cid] = {
            "Id": cid, "Name": "/" + name, "Image": f"sha256:{image}",
            "Config": {"Image": image, "Env": ["A=1"], "Labels": {"com.docker.compose.project": "deployra-gateway"}, "Hostname": "cudza",
                       "ExposedPorts": {"80/tcp": {}}},
            "HostConfig": {"NetworkMode": mode, "RestartPolicy": {"Name": "unless-stopped"}, **host},
            "State": {"Running": running}, "Mounts": [], "NetworkSettings": {"Networks": {}},
        }  # fmt: skip
        return cid

    def by_name(self):
        return {c["Name"].lstrip("/"): c for c in self.c.values()}

    def _get(self, ref):
        return self.c.get(ref) or next(c for c in self.c.values() if c["Name"] == "/" + ref)

    def containers(self, all=False, filters=None):
        rows = [c for c in self.c.values() if all or c["State"]["Running"]]
        if filters:
            rows = [c for c in rows if f"^{c['Name']}$" == filters["name"]]
        return [{"Id": c["Id"], "Names": [c["Name"]]} for c in rows]

    def inspect_container(self, ref):
        return deepcopy(self._get(ref))

    def inspect_image(self, ref):
        return {"Id": ref if ref.startswith("sha256:") else f"sha256:{ref}", "Config": {"Env": []}}

    def rename(self, cid, name):
        assert name not in self.by_name(), f"nazwa {name} zajęta"
        self._get(cid)["Name"] = "/" + name

    def update_container(self, cid, restart_policy=None):
        self._get(cid)["HostConfig"]["RestartPolicy"] = restart_policy

    def create_container_from_config(self, config, name=None):
        mode = config["HostConfig"]["NetworkMode"]
        assert mode == "host" and not config.get("Hostname") and not config.get("ExposedPorts")
        assert not config["HostConfig"].get("PortBindings")
        assert name not in self.by_name()
        cid = self.add(name, config["Image"], mode, running=False)
        self.c[cid]["HostConfig"] = deepcopy(config["HostConfig"])
        return {"Id": cid}

    def stop(self, cid):
        self._get(cid)["State"]["Running"] = False

    def start(self, cid):
        c = self._get(cid)
        mode = c["HostConfig"]["NetworkMode"]
        if mode.startswith("container:"):
            assert self._get(mode.split(":", 1)[1])["State"]["Running"], "cannot join network of a non running container"
        c["State"]["Running"] = c["Name"].lstrip("/") not in self.broken or mode != "host"

    def remove_container(self, cid, force=False):
        self.c.pop(self._get(cid)["Id"])

    def logs(self, cid, tail=None):
        return b"log"

    def exec_create(self, cid, cmd):
        key = f"e{next(self.ids)}"
        self.execs[key] = (self._get(cid), cmd)
        return {"Id": key}

    def exec_start(self, key):
        container, cmd = self.execs[key]
        now = int(time.time())
        if cmd[2] == "all":
            return f"wg0\t{PHONE}\t{now - 20}\nwg0\t{LAPTOP}\t0\n".encode()
        return "".join(f"{k}\t{now + 1}\n" for k in self.returns).encode() if self.wg_up else b"No such device"

    def exec_inspect(self, key):
        return {"ExitCode": 0 if self.execs[key][1][2] == "all" or self.wg_up else 1}


class Job:
    def __init__(self):
        self.lines = []

    def log(self, line):
        self.lines.append(str(line))


def world(**kw):
    api = Api(**kw)
    owner = api.add("wg-easy", "ghcr.io/wg-easy/wg-easy:15", "headscale_wgnet",
                    PortBindings={"30178/udp": [{"HostIp": "", "HostPort": "30178"}]})  # fmt: skip
    api.add("gw", "ghcr.io/pans4ge/deployra-wg:3.3.0", f"container:{owner}", CapAdd=["CAP_NET_RAW"])
    api.add("gw-nginx", "nginx:stable-alpine", f"container:{owner}")
    api.add("bot", "python:3.9-slim")
    return api, SimpleNamespace(docker=SimpleNamespace(api=api))


def test_moves_everything_to_host_network():
    api, ctx = world()
    job = Job()
    result = host_network.switch(ctx, job, "gw", 30178, wait=0.2)
    now = api.by_name()
    assert set(now) == {"wg-easy", "gw", "gw-nginx", "bot"} and result["moved"] == ["gw", "gw-nginx"]
    assert now["gw"]["State"]["Running"] and now["gw"]["HostConfig"]["NetworkMode"] == "host"
    assert now["gw"]["HostConfig"]["CapAdd"] == ["CAP_NET_RAW", "NET_ADMIN"] and "CapAdd" not in now["gw-nginx"]["HostConfig"]
    assert now["gw"]["HostConfig"]["RestartPolicy"] == {"Name": "unless-stopped"}
    assert not now["wg-easy"]["State"]["Running"] and now["wg-easy"]["HostConfig"]["RestartPolicy"] == {"Name": "no"}
    assert now["bot"]["State"]["Running"]


@pytest.mark.parametrize("kw", [{"returns": ()}, {"wg_up": False}, {"broken": ["gw"]}, {"broken": ["gw-nginx"]}])
def test_rolls_back_to_the_previous_state(kw):
    api, ctx = world(**kw)
    before = deepcopy(api.by_name())
    job = Job()
    with pytest.raises(JobFailed):
        host_network.switch(ctx, job, "gw", 30178, wait=0.2)
    assert api.by_name() == before  # te same kontenery, nazwy, restart i stan


def test_refuses_before_touching_anything():
    api, ctx = world()
    before = deepcopy(api.c)
    with pytest.raises(JobFailed):
        host_network.switch(ctx, Job(), "bot", 30178)  # nie bramka
    api2, ctx2 = world()
    own = api2.add("gw2", "ghcr.io/pans4ge/deployra-wg:3.3.0", "host")
    with pytest.raises(JobFailed):
        host_network.switch(ctx2, Job(), own, 30178)  # ma już swoją sieć
    owner = api.by_name()["wg-easy"]["Id"]
    api.c[owner]["HostConfig"]["PortBindings"] = {"51820/udp": [{"HostPort": "30178"}]}
    with pytest.raises(JobFailed):
        host_network.switch(ctx, Job(), "gw", 51820)  # inny port na hoście niż w kontenerze
    api.c[owner]["HostConfig"]["PortBindings"] = before[owner]["HostConfig"]["PortBindings"]
    node = api.add("deployra-backend", "ghcr.io/pans4ge/deployra-backend:3.3.0", f"container:{owner}")
    with pytest.raises(JobFailed):
        host_network.switch(ctx, Job(), "gw", 30178)  # węzeł nie przestawi sam siebie
    api.c.pop(node)
    assert api.c == before


def test_route_reports_job(api):
    response = api.request("POST", "/api/gateway/host-network", json={"container": "nie-ma", "port": 30178})
    assert response.status_code == 200, response.text
    assert api.wait_job(response.json()["job"]["id"])["job"]["status"] == "error"
