"""Wejście węzła: jeden nginx na jednym porcie rozdziela ruch po domenie do kontenerów aplikacji."""

import pytest

from deployra_backend.services import ingress

SECRET = "s3cr3t-ingress-token-123"


def test_render_routes_by_host_and_requires_secret():
    conf = ingress.render([{"domains": ["whytpy.pl", "www.whytpy.pl"], "upstream": "app-whytpy:80"}], SECRET)
    assert "server_name whytpy.pl www.whytpy.pl;" in conf
    assert f'if ($http_x_deployra_ingress != "{SECRET}") {{ return 403; }}' in conf
    assert 'set $deployra_upstream "app-whytpy:80";' in conf and "resolver 127.0.0.11" in conf
    assert "listen 80 default_server;" in conf  # obce domeny → 404


@pytest.mark.parametrize("route", [
    {"domains": ["ok.pl"], "upstream": "app-x:80; evil"},
    {"domains": ["bad domain.pl"], "upstream": "app-x:80"},
    {"domains": [], "upstream": "app-x:80"},
    {"domains": ["ok.pl"], "upstream": "app-x:99999"},
])
def test_render_rejects_injection(route):
    with pytest.raises(ValueError):
        ingress.render([route], SECRET)


def test_ingress_api_creates_container_and_reloads(api, ctx):
    body = {"port": 20200, "secret": SECRET, "routes": [{"domains": ["whytpy.pl"], "upstream": "app-whytpy:80"}]}
    res = api.request("PUT", "/api/ingress", json=body).json()
    assert res == {"ok": True, "port": 20200, "routes": 1, "container": "deployra-ingress", "created": True}
    box = next(c for c in ctx.docker.api.containers_.values() if c["name"] == "deployra-ingress")
    assert box["ports"] == {"80/tcp": 20200} and box["labels"]["deployra.system"] == "ingress" and box["state"] == "running"
    assert b"server_name whytpy.pl;" in ctx.docker.api._files["/etc/nginx/conf.d/default.conf"]

    again = api.request("PUT", "/api/ingress", json={**body, "routes": []}).json()
    assert again["created"] is False  # ten sam port — tylko przeładowanie
    moved = api.request("PUT", "/api/ingress", json={**body, "port": 20300}).json()
    assert moved["created"] is True and sum(c["name"] == "deployra-ingress" for c in ctx.docker.api.containers_.values()) == 1

    assert api.request("PUT", "/api/ingress", json={**body, "secret": "short"}).status_code == 422
    assert api.request("DELETE", "/api/ingress").json() == {"ok": True, "removed": True}
    assert not any(c["name"] == "deployra-ingress" for c in ctx.docker.api.containers_.values())


def test_system_services_listed_and_refreshed(api, ctx, monkeypatch):
    from deployra_backend.services import system_images

    body = {"port": 20200, "secret": SECRET, "routes": [{"domains": ["whytpy.pl"], "upstream": "app-whytpy:80"}]}
    api.request("PUT", "/api/ingress", json=body)
    services = api.request("GET", "/api/update/system").json()["services"]
    ing = next(s for s in services if s["kind"] == "ingress")
    assert ing["image"] == "nginx:alpine" and ing["port"] == 20200 and ing["state"] == "running" and not ing["newer_local"]

    same = api.request("POST", "/api/update/system/ingress").json()
    assert same["changed"] is False and "nginx:alpine" in ctx.docker.api.pulled  # obraz bez zmian — kontener zostaje

    monkeypatch.setattr(system_images, "_local_image_id", lambda client, image: "sha256:" + "f" * 64)
    fresh = api.request("POST", "/api/update/system/ingress").json()
    assert fresh == {"kind": "ingress", "changed": True, "image": "nginx:alpine", "needs_config": True}
    assert not any(c["name"] == "deployra-ingress" for c in ctx.docker.api.containers_.values())  # panel odtworzy z konfiguracją
    assert api.request("POST", "/api/update/system/ingress").status_code == 409
    assert api.request("POST", "/api/update/system/evil").status_code == 404
