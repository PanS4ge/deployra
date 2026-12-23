"""Ochrona hosta (kraje, limit zapytań) i przerwa techniczna: formularz, zabezpieczenia i stan dla bramki."""

import pytest

from deployra_panel.services import proxy_state

FULL = {"HX-Request": ""}


@pytest.fixture
def host(admin, monkeypatch):
    panel, pushed = admin.app.state.panel, []

    async def push(p):
        pushed.append(proxy_state.build_state(p))
        return {"ok": True, "status": "applied"}

    async def fresh(p, since):
        return []

    monkeypatch.setattr(proxy_state, "push", push)
    monkeypatch.setattr(proxy_state, "gateways_older_than", fresh)
    panel.db.set_setting("panel_domain", "panel.example.com")

    def save(**fields):
        form = {"kind": "proxy", "domains": "shop.example.com", "target_type": "address", "scheme": "http", "host": "10.0.0.9", "port": "80",
                "enabled": "1", "guard_mode": "", "guard_countries": "", "guard_rate": "", "guard_burst": "50", **fields}  # fmt: skip
        return admin.post("/proxy/hosts/save", data=form)

    return admin, panel, save, pushed


def test_countries_and_rate_reach_the_gateway(host):
    client, panel, save, pushed = host
    assert save(guard_mode="allow", guard_countries="pl,de", guard_rate="15").status_code == 204
    guard = pushed[-1].sites[0].guard
    assert (guard.country_mode, guard.countries, guard.rate, guard.burst) == ("allow", ["PL", "DE"], 15, 50)
    site_id = panel.db.all("sites")[0]["id"]
    assert "PL, DE" in client.get("/proxy/hosts", headers=FULL).text
    page = client.get(f"/proxy/hosts/{site_id}", headers=FULL).text
    assert 'name="guard_rate"' in page and 'value="15"' in page
    # wyczyszczenie pól zdejmuje ochronę
    assert save(id=str(site_id)).status_code == 204
    assert panel.db.get("sites", site_id)["guard"] is None and pushed[-1].sites[0].guard is None


@pytest.mark.parametrize("fields", [
    {"guard_mode": "block", "guard_countries": "XX"},
    {"guard_mode": "block", "guard_countries": ""},
    {"guard_rate": "0.5"},
    {"guard_mode": "allow", "guard_countries": "PL", "domains": "panel.example.com"},
    {"guard_mode": "allow", "guard_countries": "PL", "domains": "*.example.com"},
])  # fmt: skip
def test_bad_or_dangerous_rules_are_refused(host, fields):
    _, panel, save, _ = host
    assert save(**fields).status_code == 400
    assert not panel.db.all("sites")


def test_maintenance_on_and_off(host):
    client, panel, save, pushed = host
    save()
    site_id = panel.db.all("sites")[0]["id"]
    assert client.post(f"/proxy/hosts/{site_id}/maintenance", data={"text": "Wracamy o 18"}).status_code == 204
    pause = pushed[-1].sites[0].maintenance
    assert pause.text == "Wracamy o 18" and pause.ip is None
    assert "Wracamy o 18" in client.get(f"/proxy/hosts/{site_id}", headers=FULL).text
    save(id=str(site_id), guard_rate="5")  # zapis formularza hosta nie kończy przerwy
    assert pushed[-1].sites[0].maintenance and pushed[-1].sites[0].guard.rate == 5
    assert client.post(f"/proxy/hosts/{site_id}/maintenance?off=1").status_code == 204
    assert pushed[-1].sites[0].maintenance is None


def test_panel_domain_cannot_be_paused(host):
    client, panel, save, _ = host
    save(domains="panel.example.com")
    site_id = panel.db.all("sites")[0]["id"]
    assert client.post(f"/proxy/hosts/{site_id}/maintenance", data={"text": ""}).status_code == 400
    assert panel.db.get("sites", site_id)["maintenance"] is None


def test_old_gateway_is_named_before_maintenance(host, monkeypatch):
    client, panel, save, _ = host
    save()
    site_id = panel.db.all("sites")[0]["id"]

    async def old(p, since):
        return ["brzeg"]

    monkeypatch.setattr(proxy_state, "gateways_older_than", old)
    response = client.post(f"/proxy/hosts/{site_id}/maintenance", data={})
    assert response.status_code == 400 and panel.db.get("sites", site_id)["maintenance"] is None
