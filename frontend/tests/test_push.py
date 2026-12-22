"""Powiadomienia push: szyfrowanie zgodne z RFC 8291, tylko znani dostawcy, urządzenia przypisane do konta."""

import json

import httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from test_guest import friend  # noqa: F401
from test_resources import host, nodes  # noqa: F401

from deployra_panel.services import alerts, notify, webpush

FCM = "https://fcm.googleapis.com/fcm/send/abc"


class Device:
    """Przeglądarka: klucz urządzenia i odszyfrowanie tego, co przyszło."""

    def __init__(self, endpoint=FCM):
        self.key, self.auth, self.endpoint = ec.generate_private_key(ec.SECP256R1()), b"0123456789abcdef", endpoint
        self.point = webpush._point(self.key.public_key())

    def json(self):
        return {"endpoint": self.endpoint, "expirationTime": None, "keys": {"p256dh": webpush._b64(self.point), "auth": webpush._b64(self.auth)}}

    def read(self, body):
        salt, size, sender, data = body[:16], body[20], body[21:86], body[86:]
        assert size == 65
        shared = self.key.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), sender))
        ikm = webpush._hkdf(self.auth, shared, b"WebPush: info\x00" + self.point + sender, 32)
        plain = AESGCM(webpush._hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)).decrypt(webpush._hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12), data, None)
        return json.loads(plain.rstrip(b"\x02"))


@pytest.fixture
def provider(monkeypatch):
    sent, state = [], {"status": 201}

    def answer(request):
        sent.append(request)
        return httpx.Response(state["status"])

    real = httpx.AsyncClient
    monkeypatch.setattr(webpush.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(answer), **kw))
    return sent, state


def test_rfc_8291_example():
    sender = ec.derive_private_key(int.from_bytes(webpush._unb64("yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw"), "big"), ec.SECP256R1())
    body = webpush.encrypt(b"When I grow up, I want to be a watermelon", "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4",
                           "BTBZMqHH6r4Tts7J_aSIgg", sender, webpush._unb64("DGv6ra1nlYgDCS1FRnbzlw"))  # fmt: skip
    assert webpush._b64(body) == ("DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A_"
                                  "yl95bQpu6cVPTpK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN")  # fmt: skip


def test_only_known_providers():
    for good in (FCM, "https://updates.push.services.mozilla.com/wpush/v2/x", "https://web.push.apple.com/x", "https://wns2-par02p.notify.windows.com/w/?token=x"):
        assert webpush.known_provider(good), good
    for bad in ("http://fcm.googleapis.com/x", "https://fcm.googleapis.com.evil.example/x", "https://evil.example/fcm.googleapis.com", "https://fcm.googleapis.com:8443/x",
                "https://a@fcm.googleapis.com/x", "https://127.0.0.1/x", "https://xpush.apple.com/x", "https://[::1", ""):  # fmt: skip
        assert not webpush.known_provider(bad), bad


def test_device_gets_encrypted_and_signed_alerts(admin, panel, provider):
    sent, state = provider
    device = Device()
    page = admin.get("/account", headers={"HX-Request": ""}).text
    assert webpush.public_key(panel) in page and "private" not in str(panel.db.setting(webpush.SETTING))
    assert admin.post("/account/push/subscribe", json=device.json()).status_code == 200
    assert device.read(sent[-1].content)["body"]
    token, key = sent[-1].headers["authorization"].removeprefix("vapid t=").split(", k=")
    head, _, signature = token.rpartition(".")
    raw = webpush._unb64(signature)
    public = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), webpush._unb64(key))
    public.verify(encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big")), head.encode(), ec.ECDSA(hashes.SHA256()))
    assert json.loads(webpush._unb64(head.split(".")[1]))["aud"] == "https://fcm.googleapis.com" and key == webpush.public_key(panel)

    config = alerts.settings(panel)  # pierwsze urządzenie: ważne alerty od razu, informacje o wersjach nie
    assert notify.PUSH in config["node_offline"]["channels"] and notify.PUSH not in config["app_update"]["channels"]
    admin.portal.call(alerts.event, panel, "node_offline", notify.Message("Węzeł padł", "x" * 5000, "err", data={"node_id": 7}))
    got = device.read(sent[-1].content)
    assert "Węzeł padł" in got["title"] and got["url"] == "/nodes/7" and len(sent[-1].content) < 4096 and sent[-1].headers["urgency"] == "high"

    count = len(sent)
    config["node_offline"]["channels"] = ["panel", "push"]
    admin.post("/settings/alerts/rules", data={"node_offline.enabled": "1", "node_offline.channels": ["panel"], "node_offline.minutes": "3"})
    admin.portal.call(alerts.event, panel, "node_offline", notify.Message("Węzeł padł", "x", "err"))
    assert len(sent) == count  # wyłączone w Ustawienia → Alerty
    state["status"] = 410
    sub_id = panel.db.scalar("SELECT id FROM push_subscriptions")
    assert admin.post(f"/account/push/{sub_id}/test").status_code == 502 and not webpush.devices(panel, 1)


def test_bad_subscriptions_are_refused(admin, panel, provider):
    good = Device().json()
    for bad in ({**good, "endpoint": "https://evil.example/x"}, {**good, "keys": {"p256dh": "AAAA", "auth": good["keys"]["auth"]}},
                {**good, "keys": {**good["keys"], "auth": "AA"}}, {}, [], {"endpoint": 5, "keys": 7}):  # fmt: skip
        assert admin.post("/account/push/subscribe", json=bad).status_code == 400, bad
    assert admin.post("/account/push/subscribe", content=b"{").status_code == 400
    assert not provider[0] and not panel.db.fetchall("SELECT id FROM push_subscriptions")


def test_devices_belong_to_accounts(friend, admin, provider):  # noqa: F811
    client, user = friend
    panel = admin.app.state.panel
    assert client.post("/account/push/subscribe", json=Device().json()).status_code == 403 and 'id="push"' not in client.get("/account").text
    admin.post("/account/push/subscribe", json=Device().json())
    sub_id = panel.db.scalar("SELECT id FROM push_subscriptions")
    assert client.post(f"/account/push/{sub_id}/test").status_code == 404
    client.post(f"/account/push/{sub_id}/delete")
    client.post("/account/push/off", data={"endpoint": FCM})
    assert panel.db.get("push_subscriptions", sub_id)
    admin.post("/account/push/off", data={"endpoint": FCM})
    assert not panel.db.get("push_subscriptions", sub_id)


def test_service_worker_is_public_and_covers_the_panel(client):
    response = client.get("/sw.js")
    assert response.status_code == 200 and "javascript" in response.headers["content-type"] and "showNotification" in response.text
