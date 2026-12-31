"""Klucze dostępu: dodanie i logowanie z udawanym urządzeniem (prawdziwe podpisy ES256), powtórki, obce strony."""

from __future__ import annotations

import hashlib
import json

import cbor2
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient
from webauthn.helpers import bytes_to_base64url as b64

HOST = {"host": "deploy.example.com"}


class Device:
    """Telefon z kluczem: robi to, co przeglądarka i system."""

    def __init__(self, rp: str = "deploy.example.com") -> None:
        self.key, self.id, self.rp, self.count = ec.generate_private_key(ec.SECP256R1()), b"klucz-" + rp.encode(), rp, 0

    def _data(self, flags: int, extra: bytes = b"") -> bytes:
        self.count += 1
        return hashlib.sha256(self.rp.encode()).digest() + bytes([flags]) + self.count.to_bytes(4, "big") + extra

    def _client(self, kind: str, challenge: str, origin: str) -> bytes:
        return json.dumps({"type": f"webauthn.{kind}", "challenge": challenge, "origin": origin, "crossOrigin": False}).encode()

    def create(self, options: dict, origin: str = "https://deploy.example.com", verified: bool = True) -> dict:
        point = self.key.public_key().public_numbers()
        cose = cbor2.dumps({1: 2, 3: -7, -1: 1, -2: point.x.to_bytes(32, "big"), -3: point.y.to_bytes(32, "big")})
        data = self._data(0x45 if verified else 0x41, bytes(16) + len(self.id).to_bytes(2, "big") + self.id + cose)
        attestation = cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": data})
        return {"id": b64(self.id), "rawId": b64(self.id), "type": "public-key", "clientExtensionResults": {},
                "response": {"clientDataJSON": b64(self._client("create", options["challenge"], origin)), "attestationObject": b64(attestation)}}

    def get(self, options: dict, origin: str = "https://deploy.example.com", verified: bool = True) -> dict:
        data, client = self._data(0x05 if verified else 0x01), self._client("get", options["challenge"], origin)
        signature = self.key.sign(data + hashlib.sha256(client).digest(), ec.ECDSA(hashes.SHA256()))
        return {"id": b64(self.id), "rawId": b64(self.id), "type": "public-key", "clientExtensionResults": {},
                "response": {"clientDataJSON": b64(client), "authenticatorData": b64(data), "signature": b64(signature)}}


def _add(admin, device: Device, password: str = "bardzo-tajne", **made):
    options = admin.post("/account/passkeys/options", data={"password": password}, headers=HOST)
    if options.status_code != 200:
        return options
    return admin.post("/account/passkeys", json={"credential": device.create(options.json(), **made), "name": "Telefon"}, headers=HOST)


def _fresh(admin) -> TestClient:
    return TestClient(admin.app, base_url="https://deploy.example.com", follow_redirects=False, headers={"HX-Request": "true"})


@pytest.fixture
def device(admin):
    found = Device()
    assert _add(admin, found).status_code == 204
    return found


def test_add_and_sign_in_without_password(admin, device):
    panel = admin.app.state.panel
    row = panel.db.fetchone("SELECT * FROM passkeys")
    assert row["name"] == "Telefon" and row["rp_id"] == "deploy.example.com"
    page = admin.get("/account", headers=HOST).text
    assert "Telefon" in page
    client = _fresh(admin)
    assert "passkeyLogin(" in client.get("/login").text
    options = client.post("/login/passkey/options").json()
    assert options["userVerification"] == "required" and not options.get("allowCredentials")
    credential = device.get(options)
    done = client.post("/login/passkey", json={"credential": credential, "next": "/apps"})
    assert done.status_code == 204 and done.headers["HX-Redirect"] == "/apps" and "dpl_session=" in done.headers["set-cookie"]
    assert panel.sessions.load(client.cookies["dpl_session"])["reauth_at"]  # urządzenie sprawdziło właściciela
    assert panel.db.fetchone("SELECT * FROM passkeys")["sign_count"] == device.count
    # ta sama odpowiedź drugi raz: wyzwanie jest zużyte, nawet z zachowanym ciasteczkiem
    again = _fresh(admin)
    again.cookies.set("dpl_passkey", client.cookies.get("dpl_passkey") or "x", domain="deploy.example.com")
    assert again.post("/login/passkey", json={"credential": credential}).status_code == 401


def test_challenge_works_once(admin, device):
    client = _fresh(admin)
    options = client.post("/login/passkey/options").json()
    cookie, credential = client.cookies["dpl_passkey"], device.get(options)
    assert client.post("/login/passkey", json={"credential": credential}).status_code == 204
    thief = _fresh(admin)
    thief.cookies.set("dpl_passkey", cookie, domain="deploy.example.com")
    assert thief.post("/login/passkey", json={"credential": credential}).status_code == 401


@pytest.mark.parametrize("forged", [{"origin": "https://deploy.example.com.evil.test"}, {"origin": "http://deploy.example.com"}, {"verified": False}])
def test_foreign_page_or_unverified_owner_is_refused(admin, device, forged):
    client = _fresh(admin)
    options = client.post("/login/passkey/options").json()
    assert client.post("/login/passkey", json={"credential": device.get(options, **forged)}).status_code == 401


def test_stranger_and_garbage(admin, device):
    client = _fresh(admin)
    stranger = Device()
    stranger.id = b"inny"
    options = client.post("/login/passkey/options").json()
    assert client.post("/login/passkey", json={"credential": stranger.get(options)}).status_code == 401
    copied = Device()  # zna identyfikator klucza, ale nie ma klucza prywatnego
    options = client.post("/login/passkey/options").json()
    assert client.post("/login/passkey", json={"credential": copied.get(options)}).status_code == 401
    for bad in ({}, {"credential": "x"}, {"credential": {"id": 5}}):
        client.post("/login/passkey/options")
        assert client.post("/login/passkey", json=bad).status_code == 401
    assert client.post("/login/passkey", content=b"[").status_code == 400


def test_adding_needs_identity_and_domain(admin):
    panel = admin.app.state.panel
    assert _add(admin, Device(), password="zle-haslo").status_code == 403
    assert panel.db.fetchall("SELECT * FROM passkeys") == []
    assert admin.post("/account/passkeys/options", data={"password": "bardzo-tajne"}, headers={"host": "192.0.2.10:8080"}).status_code == 400
    assert _add(admin, Device(), verified=False).status_code == 400  # urządzenie nie sprawdziło właściciela
    device = Device()
    assert _add(admin, device).status_code == 204
    assert _add(admin, device).status_code == 400  # ten sam klucz drugi raz


def test_delete_only_own(admin, device):
    panel = admin.app.state.panel
    key = panel.db.fetchone("SELECT id FROM passkeys")["id"]
    other = panel.db.insert("passkeys", user_id=99, name="cudzy", rp_id="deploy.example.com", cred_hash="x", credential_id="x", public_key="x", sign_count=0)
    assert admin.post(f"/account/passkeys/{other}/delete").status_code == 404
    assert admin.post(f"/account/passkeys/{key}/delete").status_code == 204
    client = _fresh(admin)
    assert client.post("/login/passkey", json={"credential": device.get(client.post("/login/passkey/options").json())}).status_code == 401
