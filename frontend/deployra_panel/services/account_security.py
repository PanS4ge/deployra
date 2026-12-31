"""Bezpieczeństwo kont panelu: 2FA (kod z aplikacji albo z e-maila, kody zapasowe), potwierdzanie tożsamości."""

from __future__ import annotations

import hmac
from typing import Any

from deployra_common import totp
from deployra_common.passwords import hash_password, verify_password


def has_2fa(user: dict | None) -> bool:
    return bool(user and (user.get("totp_secret") or user.get("email_2fa")))


def by_email(user: dict | None) -> bool:
    """Drugim składnikiem są kody wysyłane na e-mail. Aplikacja ma pierwszeństwo, więc przy niej kodów nie wysyłamy."""
    return bool(user and user.get("email_2fa") and not user.get("totp_secret"))


def check_code(panel: Any, user: dict, code: str) -> bool:
    """Kod z aplikacji (bez powtórki tego samego kroku), z e-maila albo jednorazowy kod zapasowy."""
    if by_email(user):
        from .account_mail import check_code as check_email_code

        if check_email_code(panel, user, code):
            return True
    elif user.get("totp_secret"):
        step = totp.verify(panel.sealer.unseal(user["totp_secret"]), code, user.get("totp_step"))
        if step is not None:
            panel.db.update("users", user["id"], totp_step=step)
            return True
    return use_backup_code(panel, user, code)


class TooManyCodes(Exception):
    """Za dużo błędnych prób: z tego adresu albo dla tego konta."""


def try_code(panel: Any, user: dict, ip: str, code: str) -> bool:
    """`check_code` z limitem prób. Limit jest też na konto, bo kto zna hasło, mógłby zgadywać kod z wielu adresów."""
    hard = f"2fa:{user['id']}"
    ticket = panel.limiter.attempt(ip, user["email"], hard=hard)
    if ticket is None:
        raise TooManyCodes
    if not check_code(panel, user, code):
        return False
    panel.limiter.success(ticket, user["email"], hard=hard)
    return True


def confirm(panel: Any, user: dict, ip: str, password: str, code: str) -> bool:
    """Potwierdzenie tożsamości zalogowanej osoby: hasło i, gdy konto je ma, 2FA. Rzuca `TooManyCodes` po wyczerpaniu prób."""
    ticket = panel.limiter.attempt(ip, user["email"])
    if ticket is None:
        raise TooManyCodes
    if not verify_password(password, user.get("password_hash")):
        return False
    panel.limiter.release(ticket)
    return try_code(panel, user, ip, code) if has_2fa(user) else True


def use_backup_code(panel: Any, user: dict, code: str) -> bool:
    clean = (code or "").strip().upper().replace(" ", "")
    if len(clean) < 8:
        return False
    if "-" not in clean and len(clean) == 8:
        clean = f"{clean[:4]}-{clean[4:]}"
    stored = list(user.get("backup_codes") or [])
    for index, hashed in enumerate(stored):
        if hashed and verify_password(clean, hashed):
            stored[index] = None  # jednorazowy
            panel.db.update("users", user["id"], backup_codes=stored)
            return True
    return False


def new_backup_codes(panel: Any, user_id: int) -> list[str]:
    codes = totp.backup_codes()
    panel.db.update("users", user_id, backup_codes=[hash_password(c) for c in codes])
    return codes


def same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())
