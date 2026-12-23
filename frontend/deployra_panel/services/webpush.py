"""Powiadomienia push na telefon i komputer (Web Push) bez żadnej dodatkowej aplikacji ani konta.

Przeglądarka zgłasza adres u swojego dostawcy (Google, Mozilla, Apple, Microsoft), a panel wysyła tam wiadomość zaszyfrowaną kluczem
tego urządzenia (RFC 8291), podpisaną kluczem panelu (VAPID, RFC 8292). Dostawca nie zna treści. `push` to kanał jak każdy inny:
w Ustawienia → Alerty wybiera się, które zdarzenia tam trafiają. Trafiają na urządzenia pełnych kont, które same je włączyły.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import time
from typing import Any
from urllib.parse import urlsplit

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from loguru import logger

from ..db import now
from ..i18n import t

SETTING = "push_vapid"
CONTACT = "https://github.com/PanS4ge/deployra"  # dostawcy wymagają kontaktu; adresu panelu im nie zdradzamy
HOSTS = ("fcm.googleapis.com", "web.push.apple.com")  # panel wysyła tylko do znanych dostawców, nigdy pod adres wymyślony przez kogoś
HOST_SUFFIXES = (".push.services.mozilla.com", ".push.apple.com", ".notify.windows.com")
MAX_DEVICES = 10
MAX_FAILS = 20
TTL = 24 * 3600


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _point(key: ec.EllipticCurvePublicKey) -> bytes:
    return key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


# --- klucz panelu ------------------------------------------------------------------------------------


def _private(panel: Any) -> ec.EllipticCurvePrivateKey:
    stored = panel.sealer.unseal(panel.db.setting(SETTING))
    if not stored:
        stored = _b64(ec.generate_private_key(ec.SECP256R1()).private_numbers().private_value.to_bytes(32, "big"))
        panel.db.set_setting(SETTING, panel.sealer.seal(stored))
    return ec.derive_private_key(int.from_bytes(_unb64(stored), "big"), ec.SECP256R1())


def public_key(panel: Any) -> str:
    return _b64(_point(_private(panel).public_key()))


def _authorization(key: ec.EllipticCurvePrivateKey, endpoint: str, hours: int = 12) -> str:
    parts = urlsplit(endpoint)
    claims = {"aud": f"{parts.scheme}://{parts.netloc}", "exp": int(time.time()) + hours * 3600, "sub": CONTACT}
    head = ".".join(_b64(json.dumps(part, separators=(",", ":")).encode()) for part in ({"typ": "JWT", "alg": "ES256"}, claims))
    r, s = decode_dss_signature(key.sign(head.encode(), ec.ECDSA(hashes.SHA256())))
    return f"vapid t={head}.{_b64(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}, k={_b64(_point(key.public_key()))}"


# --- szyfrowanie (RFC 8291, aes128gcm) -----------------------------------------------------------------


def _hkdf(salt: bytes, secret: bytes, info: bytes, length: int) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=length, salt=salt, info=info).derive(secret)


def encrypt(plain: bytes, p256dh: str, auth: str, sender: ec.EllipticCurvePrivateKey | None = None, salt: bytes | None = None) -> bytes:
    device_point = _unb64(p256dh)
    device = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), device_point)
    sender = sender or ec.generate_private_key(ec.SECP256R1())
    salt = salt or os.urandom(16)
    own_point = _point(sender.public_key())
    ikm = _hkdf(_unb64(auth), sender.exchange(ec.ECDH(), device), b"WebPush: info\x00" + device_point + own_point, 32)
    key = _hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = _hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12)
    body = AESGCM(key).encrypt(nonce, plain + b"\x02", None)
    return salt + (4096).to_bytes(4, "big") + bytes([len(own_point)]) + own_point + body


# --- urządzenia ------------------------------------------------------------------------------------------


def _hash(endpoint: str) -> str:
    return hashlib.sha256(endpoint.encode()).hexdigest()


def known_provider(endpoint: str) -> bool:
    try:
        parts = urlsplit(endpoint)
        host, port = (parts.hostname or "").lower(), parts.port
    except ValueError:
        return False
    return parts.scheme == "https" and port in (None, 443) and "@" not in parts.netloc and (host in HOSTS or host.endswith(HOST_SUFFIXES))


def devices(panel: Any, user_id: int) -> list[dict[str, Any]]:
    return panel.db.fetchall("SELECT id, endpoint_hash, user_agent, created_at, last_ok_at, fails FROM push_subscriptions WHERE user_id = ? ORDER BY id", [user_id])


def subscribe(panel: Any, user: dict[str, Any], data: Any, user_agent: str) -> int:
    data = data if isinstance(data, dict) else {}
    keys = data.get("keys") if isinstance(data.get("keys"), dict) else {}
    endpoint, p256dh, auth = str(data.get("endpoint") or ""), str(keys.get("p256dh") or ""), str(keys.get("auth") or "")
    if len(endpoint) > 1000 or not known_provider(endpoint):
        raise ValueError(t("push.unknown_provider"))
    try:
        if len(_unb64(auth)) != 16:
            raise ValueError
        encrypt(b"x", p256dh, auth)
    except Exception as exc:  # noqa: BLE001 — zły klucz z przeglądarki
        raise ValueError(t("push.bad_keys")) from exc
    first = not panel.db.scalar("SELECT COUNT(*) FROM push_subscriptions")
    # to samo urządzenie po zmianie konta: powiadomienia dostaje ten, kto jest na nim zalogowany teraz
    panel.db.execute("DELETE FROM push_subscriptions WHERE endpoint_hash = ?", [_hash(endpoint)])
    if len(devices(panel, user["id"])) >= MAX_DEVICES:
        raise ValueError(t("push.too_many", count=MAX_DEVICES))
    sub_id = panel.db.insert("push_subscriptions", user_id=user["id"], endpoint=endpoint, endpoint_hash=_hash(endpoint), p256dh=p256dh, auth=auth,
                             user_agent=(user_agent or "")[:500], created_at=now())  # fmt: skip
    if first:
        from . import alerts

        alerts.enable_push(panel)
    return sub_id


def unsubscribe(panel: Any, user_id: int, sub_id: int) -> None:
    panel.db.execute("DELETE FROM push_subscriptions WHERE id = ? AND user_id = ?", [sub_id, user_id])


def unsubscribe_endpoint(panel: Any, user_id: int, endpoint: str) -> None:
    panel.db.execute("DELETE FROM push_subscriptions WHERE endpoint_hash = ? AND user_id = ?", [_hash(endpoint), user_id])


# --- wysyłka ------------------------------------------------------------------------------------------------


def _link(data: dict[str, Any]) -> str:
    for key, path in (("app_id", "/apps/"), ("node_id", "/nodes/")):
        if str(data.get(key) or "").isdigit():
            return f"{path}{data[key]}"
    return "/"


def prepare(panel: Any, row: dict[str, Any], payload: bytes, urgent: bool, hours: int = 12) -> dict[str, Any]:
    """Zaszyfrowane i podpisane żądanie dla jednego urządzenia; podpis jest ważny `hours` godzin (dostawcy przyjmują najwyżej 24)."""
    if not known_provider(row["endpoint"]):
        raise ValueError(t("push.unknown_provider"))
    headers = {"Authorization": _authorization(_private(panel), row["endpoint"], hours), "Content-Encoding": "aes128gcm", "Content-Type": "application/octet-stream",
               "TTL": str(TTL), "Urgency": "high" if urgent else "normal"}  # fmt: skip
    return {"url": row["endpoint"], "headers": headers, "content": encrypt(payload, row["p256dh"], row["auth"])}


def compose(message: Any) -> bytes:
    icon = {"ok": "🟢", "warn": "🟠", "err": "🔴"}.get(message.level, "")
    return json.dumps({"title": f"{icon} {message.title}".strip()[:120], "body": message.text[:600], "url": _link(message.data),
                       "tag": f"{message.event}:{message.title}"[:120]}, ensure_ascii=False).encode()  # fmt: skip


async def _send(panel: Any, client: httpx.AsyncClient, row: dict[str, Any], payload: bytes, urgent: bool) -> str | None:
    try:
        request = prepare(panel, row, payload, urgent)
        response = await client.post(request["url"], content=request["content"], headers=request["headers"])
        if response.status_code in (404, 410):  # powiadomienia wyłączone w telefonie albo przeglądarka usunięta
            panel.db.delete("push_subscriptions", row["id"])
            return t("push.gone")
        if response.status_code >= 300:
            raise RuntimeError(f"HTTP {response.status_code}")
    except Exception as exc:  # noqa: BLE001 — jedno urządzenie nie blokuje pozostałych
        error = f"{type(exc).__name__}: {exc}"[:200]
        logger.warning(f"Push ({urlsplit(row['endpoint']).hostname}): {error}")
        if (row.get("fails") or 0) + 1 >= MAX_FAILS:
            panel.db.delete("push_subscriptions", row["id"])
        else:
            panel.db.execute("UPDATE push_subscriptions SET fails = fails + 1 WHERE id = ?", [row["id"]])
        return error
    panel.db.update("push_subscriptions", row["id"], last_ok_at=time.time(), fails=0)
    return None


async def send(panel: Any, message: Any, sub_id: int | None = None) -> list[str]:
    """Wysyła na jedno urządzenie albo na wszystkie urządzenia pełnych kont; zwraca błędy."""
    sql = "SELECT s.* FROM push_subscriptions s JOIN users u ON u.id = s.user_id WHERE " + ("s.id = ?" if sub_id else "u.scoped = 0")
    rows = panel.db.fetchall(sql, [sub_id] if sub_id else [])
    if not rows:
        return [t("push.gone")] if sub_id else []
    payload = compose(message)
    async with httpx.AsyncClient(timeout=15, follow_redirects=False) as client:
        errors = await asyncio.gather(*(_send(panel, client, row, payload, message.level == "err") for row in rows))
    return [error for error in errors if error]
