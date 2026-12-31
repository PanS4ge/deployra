"""Klucze dostępu (passkeys, WebAuthn): logowanie odciskiem palca, twarzą, telefonem albo kluczem sprzętowym.

Klucz prywatny nie opuszcza urządzenia, w bazie leży tylko publiczny. Podpis obejmuje adres strony, więc podrobiona strona
nie wyłudzi logowania. Urządzenie zawsze samo sprawdza właściciela (odcisk, twarz, PIN), dlatego klucz zastępuje hasło i kod 2FA.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import threading
import time
from typing import Any
from urllib.parse import urlsplit

import webauthn
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
from webauthn.helpers.exceptions import WebAuthnException
from webauthn.helpers.structs import (AuthenticatorSelectionCriteria, PublicKeyCredentialDescriptor, ResidentKeyRequirement,
                                      UserVerificationRequirement)  # fmt: skip

from ..db import now
from ..i18n import t
from . import forward_auth

TTL = 300
MAX_KEYS = 20
MAX_BODY = 64 * 1024

_used: dict[str, float] = {}  # zużyte wyzwania → wygaśnięcie
_lock = threading.Lock()


def _bad() -> ValueError:
    return ValueError(t("passkey.failed"))


def rp_id(host: str | None) -> str:
    """Klucz jest przypisany do nazwy hosta panelu. Adres IP nie może mieć kluczy (tak działa WebAuthn)."""
    name = forward_auth.hostname(host)
    if not name or ":" in name or name.replace(".", "").isdigit():
        raise ValueError(t("passkey.needs_domain"))
    return name


def _challenge(panel: Any, kind: str, challenge: bytes, user_id: int = 0) -> str:
    return forward_auth._pack(panel, f"passkey-{kind}", {"c": bytes_to_base64url(challenge), "u": user_id, "e": time.time() + TTL})


def _take(panel: Any, kind: str, value: str | None, user_id: int = 0) -> bytes:
    """Wyzwanie z podpisanego ciasteczka; każde działa raz."""
    data = forward_auth._unpack(panel, f"passkey-{kind}", value)
    if not data or data.get("u") != user_id:
        raise ValueError(t("passkey.expired"))
    with _lock:
        for old in [c for c, exp in _used.items() if exp < time.time()]:
            del _used[old]
        if data["c"] in _used:
            raise ValueError(t("passkey.expired"))
        _used[data["c"]] = float(data["e"])
    return base64url_to_bytes(data["c"])


def _origin(credential: dict[str, Any], rp: str) -> str:
    """Adres strony z podpisanych danych. Port może być inny niż w nagłówku Host (proxy), ale nazwa i HTTPS muszą się zgadzać."""
    try:
        origin = json.loads(base64url_to_bytes(credential["response"]["clientDataJSON"]))["origin"]
        parts = urlsplit(origin)
        good = parts.hostname == rp and (parts.scheme == "https" or (parts.scheme == "http" and rp == "localhost"))
    except (KeyError, TypeError, ValueError):
        raise _bad() from None
    if not good:
        raise _bad()
    return origin


def of_user(panel: Any, user_id: int) -> list[dict[str, Any]]:
    return panel.db.fetchall("SELECT * FROM passkeys WHERE user_id = ? ORDER BY id", [user_id])


def any_for(panel: Any, host: str | None) -> bool:
    """Czy pokazać przycisk na stronie logowania: ktoś ma klucz dla tej nazwy panelu."""
    return bool(panel.db.fetchone("SELECT id FROM passkeys WHERE rp_id = ?", [forward_auth.hostname(host)]))


def _hash(credential_id: str) -> str:
    return hashlib.sha256(credential_id.encode()).hexdigest()


def _handle(panel: Any, user_id: int) -> bytes:
    """Stały identyfikator konta dla urządzenia; nie zdradza numeru konta."""
    return hmac.new(panel.sealer.derive("passkey-user"), str(user_id).encode(), hashlib.sha256).digest()


# --- dodawanie --------------------------------------------------------------------------------


def start_add(panel: Any, user: dict, host: str) -> tuple[dict[str, Any], str]:
    """(opcje dla przeglądarki, wartość ciasteczka)."""
    known = of_user(panel, user["id"])
    if len(known) >= MAX_KEYS:
        raise ValueError(t("passkey.too_many", count=MAX_KEYS))
    options = webauthn.generate_registration_options(
        rp_id=rp_id(host), rp_name="Deployra", user_id=_handle(panel, user["id"]), user_name=user["email"],
        user_display_name=" ".join(x for x in (user.get("name"), user.get("surname")) if x) or user["email"],
        exclude_credentials=[PublicKeyCredentialDescriptor(id=base64url_to_bytes(k["credential_id"])) for k in known],
        authenticator_selection=AuthenticatorSelectionCriteria(resident_key=ResidentKeyRequirement.REQUIRED,
                                                               user_verification=UserVerificationRequirement.REQUIRED),
    )  # fmt: skip
    return json.loads(webauthn.options_to_json(options)), _challenge(panel, "add", options.challenge, user["id"])


def finish_add(panel: Any, user: dict, host: str, cookie: str | None, credential: Any, name: str) -> int:
    rp, challenge = rp_id(host), _take(panel, "add", cookie, user["id"])
    if not isinstance(credential, dict):
        raise _bad()
    try:
        done = webauthn.verify_registration_response(credential=credential, expected_challenge=challenge, expected_rp_id=rp,
                                                     expected_origin=_origin(credential, rp), require_user_verification=True)  # fmt: skip
    except (WebAuthnException, KeyError, TypeError, ValueError):
        raise _bad() from None
    credential_id = bytes_to_base64url(done.credential_id)
    if panel.db.fetchone("SELECT id FROM passkeys WHERE cred_hash = ?", [_hash(credential_id)]):
        raise ValueError(t("passkey.known"))
    return panel.db.insert("passkeys", user_id=user["id"], name=name.strip()[:60] or t("passkey.default_name"), rp_id=rp, credential_id=credential_id,
                           cred_hash=_hash(credential_id), public_key=bytes_to_base64url(done.credential_public_key), sign_count=done.sign_count,
                           created_at=now())  # fmt: skip


def delete(panel: Any, user_id: int, key_id: int) -> bool:
    row = panel.db.get("passkeys", key_id)
    if not row or row["user_id"] != user_id:
        return False
    panel.db.delete("passkeys", key_id)
    return True


# --- logowanie --------------------------------------------------------------------------------


def start_login(panel: Any, host: str) -> tuple[dict[str, Any], str]:
    options = webauthn.generate_authentication_options(rp_id=rp_id(host), user_verification=UserVerificationRequirement.REQUIRED)
    return json.loads(webauthn.options_to_json(options)), _challenge(panel, "login", options.challenge)


def finish_login(panel: Any, host: str, cookie: str | None, credential: Any) -> dict[str, Any]:
    """Konto, do którego należy klucz. ValueError, gdy cokolwiek się nie zgadza."""
    rp, challenge = rp_id(host), _take(panel, "login", cookie)
    if not isinstance(credential, dict):
        raise _bad()
    row = panel.db.fetchone("SELECT * FROM passkeys WHERE cred_hash = ?", [_hash(str(credential.get("id") or "").rstrip("="))])
    if not row or row["rp_id"] != rp:
        raise ValueError(t("passkey.unknown"))
    try:
        done = webauthn.verify_authentication_response(
            credential=credential, expected_challenge=challenge, expected_rp_id=rp, expected_origin=_origin(credential, rp),
            credential_public_key=base64url_to_bytes(row["public_key"]), credential_current_sign_count=int(row["sign_count"] or 0),
            require_user_verification=True)  # fmt: skip
    except (WebAuthnException, KeyError, TypeError, ValueError):
        raise _bad() from None
    user = panel.db.get("users", row["user_id"])
    if not user or user.get("activation"):
        raise ValueError(t("passkey.unknown"))
    panel.db.update("passkeys", row["id"], sign_count=done.new_sign_count, last_used_at=time.time())
    return user
