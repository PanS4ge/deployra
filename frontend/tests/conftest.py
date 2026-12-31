import os

os.environ.setdefault("DEPLOYRA_SCRYPT_N", "16384")  # testy: tańszy scrypt (produkcja 2^15, p=3)

import functools
import re

import pytest
from fastapi.dependencies import utils as fastapi_utils
from fastapi.testclient import TestClient

from deployra_panel.app import create_app
from deployra_panel.config import Config

# FastAPI czyta podpisy wszystkich tras przy pierwszym żądaniu, a testy stawiają panel od nowa setki razy (2 s za każdym).
# Podpis funkcji się nie zmienia, więc wystarczy go odczytać raz na proces.
fastapi_utils.get_typed_signature = functools.cache(fastapi_utils.get_typed_signature)


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setenv("DEPLOYRA_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("DEPLOYRA_WG", "off")
    monkeypatch.setenv("DEPLOYRA_MONITORING", "off")
    monkeypatch.setenv("DEPLOYRA_UPDATE_CHECKS", "off")
    monkeypatch.setenv("DEPLOYRA_VULN_CHECKS", "off")
    monkeypatch.setenv("DEPLOYRA_IMAGE_CHECKS", "off")
    monkeypatch.setenv("DEPLOYRA_UPDATE_DIR", str(tmp_path / "update"))
    return Config()


@pytest.fixture
def client(config):
    app = create_app(config)
    with TestClient(app, follow_redirects=False) as c:
        yield c


@pytest.fixture
def panel(client):
    return client.app.state.panel


def csrf_of(client: TestClient) -> str:
    page = client.get("/settings").text
    return re.search(r'name="csrf-token" content="([^"]+)"', page).group(1)


@pytest.fixture
def admin(client):
    """Konfiguruje panel i zwraca klienta zalogowanego jako administrator (z nagłówkiem CSRF)."""
    response = client.post(
        "/setup",
        data={"setup_code": client.app.state.panel.setup_code(), "name": "Ada", "surname": "Lovelace", "email": "admin@example.com", "password": "bardzo-tajne", "password_repeat": "bardzo-tajne",
              "base_domain": "example.com", "panel_domain": "deploy.example.com"},
        headers={"HX-Request": "true"},
    )  # fmt: skip
    assert response.status_code == 204 and response.headers["HX-Redirect"] == "/"
    client.headers.update({"X-CSRF-Token": csrf_of(client), "HX-Request": "true"})
    return client
