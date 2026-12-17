"""Przełącznik „Internet przez WireGuard”: plik .conf, klient na serwerze Deployry, wyłączenie, stary węzeł."""

import pytest

from deployra_common import wg
from deployra_common.schemas import AppSpec
from deployra_panel.services import app_vpn, deploy, wireguard
from test_resources import job_of, nodes, wait_job  # noqa: F401 — fixture `nodes`

PRIVATE, _ = wg.genkey()
_, SERVER = wg.genkey()
CONF = f"""[Interface]
PrivateKey = {PRIVATE}
Address = 10.2.0.2/32, fd00::2/128
DNS = 10.2.0.1, dom.lan
PostUp = touch /tmp/zle

[Peer]
PublicKey = {SERVER}
AllowedIPs = 0.0.0.0/0, ::/0
Endpoint = vpn.example.com:51820
"""


@pytest.fixture
def world(admin, nodes):  # noqa: F811
    panel = admin.app.state.panel
    for node_id in nodes:
        panel.db.update("nodes", node_id, info={"version": "4.2.0"})
    spec = AppSpec.model_validate({"slug": "bot", "source": {"kind": "image", "image": "nginx:1.27"}, "container_port": 80})
    app_id = deploy.create_app_row(panel, "Bot", next(iter(nodes)), spec, {"https": True})
    return admin, panel, app_id, nodes[next(iter(nodes))]


@pytest.fixture
def server(world, monkeypatch):
    _, panel, _, _ = world
    sent = []

    class Gateway:
        async def put(self, path, json=None, **_):
            sent.append([p["comment"] for p in json["peers"]])
            return {"up": True, "error": None}

    monkeypatch.setattr(wireguard, "_gateway_client", lambda p, s: Gateway())
    private, public = wg.genkey()
    sid = panel.db.insert("wg_servers", name="vpn", gateway_id=1, iface="wgsrv0", private_key=panel.sealer.seal(private), public_key=public,
                          port=51820, host="203.0.113.9", ipv4_cidr="10.9.0.0/24", default_dns=["10.9.0.1", "9.9.9.9"], mtu=1420, nat=1,
                          status="active", origin={"kind": "new"}, created_at="x")  # fmt: skip
    return sid, public, sent


def sent_vpn(panel, node, response):
    job = wait_job(panel, job_of(response))
    assert job.status == "ok", job.lines
    return [c for c in node.calls if c[1] == "/api/apps/deploy"][-1][2]["vpn"]


def options(panel, app_id):
    return deploy.load(panel, panel.db.get("apps", app_id))[1]


def test_conf_file_goes_to_node(world):
    admin, panel, app_id, node = world
    vpn = sent_vpn(panel, node, admin.post(f"/apps/{app_id}/vpn", data={"on": "1", "mode": "file"}, files={"file": ("wg0.conf", CONF)}))
    assert (vpn["private_key"], vpn["address"], vpn["endpoint"], vpn["dns"]) == (PRIVATE, "10.2.0.2", "vpn.example.com:51820", ["10.2.0.1"])
    assert vpn["internet_only"] is False
    assert PRIVATE not in panel.db.get("apps", app_id)["spec"]  # w bazie zaszyfrowane
    assert PRIVATE not in admin.get(f"/apps/{app_id}/vpn").text and PRIVATE not in admin.get(f"/apps/{app_id}/edit").text

    # zapis ustawień aplikacji nie gubi przełącznika
    response = admin.post(f"/apps/{app_id}/edit", data={"kind": "image", "image": "nginx:1.28", "container_port": "80", "decision": "deploy"})
    assert sent_vpn(panel, node, response)["endpoint"] == "vpn.example.com:51820"

    assert sent_vpn(panel, node, admin.post(f"/apps/{app_id}/vpn", data={"mode": "file"})) is None
    # ponowne włączenie bez pliku używa zapisanego
    assert sent_vpn(panel, node, admin.post(f"/apps/{app_id}/vpn", data={"on": "1", "mode": "file"}))["private_key"] == PRIVATE
    deploys = len(node.jobs())
    assert admin.post(f"/apps/{app_id}/vpn", data={"on": "1", "mode": "file"}).status_code == 200 and len(node.jobs()) == deploys  # bez zmian


def test_generated_client(world, server):
    admin, panel, app_id, node = world
    sid, public, sent = server
    vpn = sent_vpn(panel, node, admin.post(f"/apps/{app_id}/vpn", data={"on": "1", "mode": "server", "server_id": str(sid)}))
    client = panel.db.fetchone("SELECT * FROM wg_clients")
    assert "Bot" in client["name"] and sent[-1] == [client["name"]]  # bramka zna klienta, zanim aplikacja zacznie się łączyć
    assert (vpn["public_key"], vpn["address"], vpn["endpoint"]) == (public, client["ipv4"], "203.0.113.9:51820")
    assert wg.pubkey(vpn["private_key"]) == client["public_key"] and vpn["preshared_key"]
    assert vpn["internet_only"] is True and vpn["dns"] == ["9.9.9.9"]  # bez wejścia do sieci VPN, więc DNS tylko publiczny

    panel.db.update("wg_servers", sid, host="203.0.113.77")  # zmiana adresu serwera wchodzi przy zwykłym wdrożeniu
    assert sent_vpn(panel, node, admin.post(f"/apps/{app_id}/deploy"))["endpoint"] == "203.0.113.77:51820"

    assert sent_vpn(panel, node, admin.post(f"/apps/{app_id}/vpn", data={})) is None
    assert panel.db.fetchall("SELECT * FROM wg_clients") == [] and sent[-1] == []


def test_removed_client_stops_deploy(world, server):
    admin, panel, app_id, node = world
    sent_vpn(panel, node, admin.post(f"/apps/{app_id}/vpn", data={"on": "1", "mode": "server", "server_id": str(server[0])}))
    panel.db.execute("DELETE FROM wg_clients")
    deploys = len(node.jobs())
    assert wait_job(panel, job_of(admin.post(f"/apps/{app_id}/deploy"))).status == "error"
    assert len(node.jobs()) == deploys  # nie wypuszczamy aplikacji zwykłym łączem
    assert admin.post(f"/apps/{app_id}/rollback").status_code == 400


def test_removing_app_removes_client(world, server):
    admin, panel, app_id, node = world
    sent_vpn(panel, node, admin.post(f"/apps/{app_id}/vpn", data={"on": "1", "mode": "server", "server_id": str(server[0])}))
    job_id = admin.post(f"/apps/{app_id}/remove", data={}).headers["HX-Redirect"].rsplit("/", 1)[1]
    assert wait_job(panel, job_id).status == "ok"
    assert panel.db.fetchall("SELECT * FROM wg_clients") == []


def test_old_node_is_refused(world):
    admin, panel, app_id, node = world
    panel.db.update("nodes", panel.db.get("apps", app_id)["node_id"], info={"version": "4.1.0"})
    job = wait_job(panel, job_of(admin.post(f"/apps/{app_id}/vpn", data={"on": "1", "mode": "file", "conf": CONF})))
    assert job.status == "error" and "4.2.0" in job.error and node.jobs() == []


@pytest.mark.parametrize("data", [{"mode": "file"}, {"mode": "file", "conf": "[Interface]"}, {"mode": "server", "server_id": "9"},
                                  {"mode": "file", "conf": CONF.replace("10.2.0.2/32, ", "")},
                                  {"mode": "file", "conf": CONF.replace("vpn.example.com", "[2001:db8::1]")}])  # fmt: skip
def test_bad_input(world, data):
    admin, panel, app_id, node = world
    assert admin.post(f"/apps/{app_id}/vpn", data={"on": "1", **data}).status_code == 400
    assert not app_vpn.enabled(options(panel, app_id)) and node.jobs() == []


def test_gateway_error_leaves_no_client(world, server, monkeypatch):
    admin, panel, app_id, _ = world

    async def broken(panel, srv):
        return "bramka nie odpowiada"

    monkeypatch.setattr(wireguard, "sync_if_active", broken)
    assert admin.post(f"/apps/{app_id}/vpn", data={"on": "1", "mode": "server", "server_id": str(server[0])}).status_code == 400
    assert panel.db.fetchall("SELECT * FROM wg_clients") == [] and not app_vpn.enabled(options(panel, app_id))


def test_card_for_compose(world, nodes):  # noqa: F811
    admin, panel, _, _ = world
    spec = AppSpec.model_validate({"slug": "stack", "source": {"kind": "compose", "compose": "services:\n  web:\n    image: nginx\n"}, "container_port": 80})
    app_id = deploy.create_app_row(panel, "Stack", next(iter(nodes)), spec, {})
    assert 'name="on"' not in admin.get(f"/apps/{app_id}/vpn").text
    assert admin.post(f"/apps/{app_id}/vpn", data={"on": "1", "mode": "file", "conf": CONF}).status_code == 400
