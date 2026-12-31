"""Wiadomości o kontach panelu: aktywacja nowego konta, potwierdzenie nowego adresu, reset hasła, kody 2FA i ostrzeżenia dla właściciela.

W bazie leżą tylko skróty linków i kodów. Link działa raz i dopiero po kliknięciu przycisku na stronie, bo skanery poczty same
otwierają adresy z wiadomości. Kod 2FA ma 6 cyfr, więc ma mało prób i krótko żyje.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import secrets
import time
from contextlib import contextmanager
from typing import Any, Iterator

from loguru import logger

from deployra_common.i18n import current

from ..i18n import catalog, t
from . import mailer

TTL = {"activate": 72 * 3600, "email": 24 * 3600, "reset": 3600, "2fa": 600}
PATHS = {"activate": "/login/activate", "email": "/login/email", "reset": "/login/reset"}
CODE_TRIES = 5
CODE_GAP, CODES_PER_HOUR = 30, 6
LINK_GAP = 120

_background: set[asyncio.Task] = set()


@contextmanager
def language(user: dict[str, Any]) -> Iterator[None]:
    """Wiadomość w języku adresata, a nie osoby, która ją wywołała."""
    token = current.set(catalog.supported(user.get("lang")) or current.get())
    try:
        yield
    finally:
        current.reset(token)


def _hash(panel: Any, kind: str, value: str) -> str:
    """HMAC, nie zwykły skrót: sześciocyfrowy kod dałoby się odgadnąć z wykradzionej bazy."""
    return hmac.new(panel.sealer.derive("email-codes"), f"{kind}:{value}".encode(), hashlib.sha256).hexdigest()


def _clean(panel: Any) -> None:
    panel.db.execute("DELETE FROM email_codes WHERE expires_at < ?", [time.time() - 3600])


def forget(panel: Any, user_id: int, *kinds: str) -> None:
    for kind in kinds or tuple(TTL):
        panel.db.execute("DELETE FROM email_codes WHERE user_id = ? AND kind = ?", [user_id, kind])


# --- linki ----------------------------------------------------------------------------------------


def _new_link(panel: Any, user: dict[str, Any], kind: str, email: str) -> str:
    base = mailer.base_url(panel)
    if not base:
        raise mailer.MailError(t("mail.no_base"))
    raw = secrets.token_urlsafe(32)
    _clean(panel)
    forget(panel, user["id"], kind)  # nowy link unieważnia poprzedni
    panel.db.insert("email_codes", user_id=user["id"], kind=kind, code_hash=_hash(panel, kind, raw), email=email, created_at=time.time(),
                    expires_at=time.time() + TTL[kind])  # fmt: skip
    return f"{base}{PATHS[kind]}?token={raw}"


def look(panel: Any, kind: str, raw: str) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """(wpis, konto) ważnego linku; samo otwarcie strony niczego nie zmienia."""
    if not raw or len(raw) > 200:
        return None
    row = panel.db.fetchone("SELECT * FROM email_codes WHERE kind = ? AND code_hash = ? AND expires_at > ?", [kind, _hash(panel, kind, raw), time.time()])
    user = panel.db.get("users", row["user_id"]) if row else None
    return (row, user) if row and user else None


def use(panel: Any, row: dict[str, Any]) -> bool:
    """Zużywa link. Przy dwóch żądaniach naraz uda się tylko jedno."""
    return panel.db.execute("DELETE FROM email_codes WHERE id = ?", [row["id"]]) == 1


def too_soon(panel: Any, user_id: int, kind: str, gap: int) -> bool:
    return bool(panel.db.fetchone("SELECT id FROM email_codes WHERE user_id = ? AND kind = ? AND created_at > ?", [user_id, kind, time.time() - gap]))


async def send_activation(panel: Any, user: dict[str, Any]) -> None:
    link = _new_link(panel, user, "activate", user["email"])
    with language(user):
        subject, text, button = t("mail.activate_subject"), t("mail.activate_text", email=user["email"]), t("mail.activate_button")
    await mailer.send(panel, user["email"], subject, text, link, button)


async def send_email_change(panel: Any, user: dict[str, Any], new_email: str) -> None:
    link = _new_link(panel, user, "email", new_email)
    with language(user):
        subject, text, button = t("mail.change_subject"), t("mail.change_text", old=user["email"], new=new_email), t("mail.change_button")
    await mailer.send(panel, new_email, subject, text, link, button)


async def send_reset(panel: Any, user: dict[str, Any]) -> None:
    link = _new_link(panel, user, "reset", user["email"])
    with language(user):
        subject, text, button = t("mail.reset_subject"), t("mail.reset_text", email=user["email"]), t("mail.reset_button")
    await mailer.send(panel, user["email"], subject, text, link, button)


# --- kody 2FA --------------------------------------------------------------------------------------


def masked(email: str) -> str:
    """j•••@example.com: osoba przed ekranem wie, gdzie szukać, a obcy nie pozna całego adresu."""
    name, _, domain = email.partition("@")
    return f"{name[:1]}•••@{domain}"


async def send_code(panel: Any, user: dict[str, Any]) -> bool:
    """Nowy kod na e-mail konta. False, gdy poprzedni wyszedł przed chwilą (nadal działa). `MailError`, gdy poczta zawiodła."""
    if too_soon(panel, user["id"], "2fa", CODE_GAP):
        return False
    count = panel.db.scalar("SELECT COUNT(*) AS n FROM email_codes WHERE user_id = ? AND kind = '2fa' AND created_at > ?", [user["id"], time.time() - 3600])
    if (count or 0) >= CODES_PER_HOUR:
        raise mailer.MailError(t("mail.too_many_codes"))
    _clean(panel)
    # stary kod gaśnie, ale wpis zostaje do licznika godzinowego
    stamp = time.time()
    panel.db.execute("UPDATE email_codes SET expires_at = ? WHERE user_id = ? AND kind = '2fa' AND expires_at > ?", [stamp, user["id"], stamp])
    code = f"{secrets.randbelow(1_000_000):06d}"
    row_id = panel.db.insert("email_codes", user_id=user["id"], kind="2fa", code_hash=_hash(panel, f"2fa:{user['id']}", code), email=user["email"],
                             created_at=time.time(), expires_at=time.time() + TTL["2fa"])  # fmt: skip
    with language(user):
        subject, text = t("mail.code_subject", code=code), t("mail.code_text", code=code, minutes=TTL["2fa"] // 60)
    try:
        await mailer.send(panel, user["email"], subject, text, logged=t("mail.code_log"))
    except mailer.MailError:
        panel.db.delete("email_codes", row_id)
        raise
    return True


def check_code(panel: Any, user: dict[str, Any], code: str) -> bool:
    clean = (code or "").replace(" ", "").strip()
    if len(clean) != 6 or not clean.isdigit():
        return False
    row = panel.db.fetchone("SELECT * FROM email_codes WHERE user_id = ? AND kind = '2fa' AND expires_at > ? ORDER BY id DESC", [user["id"], time.time()])
    # próba liczy się przed porównaniem, więc równoległe zgadywanie nie dostanie dodatkowych szans
    if not row or panel.db.execute("UPDATE email_codes SET tries = tries + 1 WHERE id = ? AND tries < ?", [row["id"], CODE_TRIES]) != 1:
        return False
    if row["email"] != user["email"] or not hmac.compare_digest(row["code_hash"], _hash(panel, f"2fa:{user['id']}", clean)):
        return False
    stamp = time.time()
    return panel.db.execute("UPDATE email_codes SET expires_at = ? WHERE id = ? AND expires_at > ?", [stamp, row["id"], stamp]) == 1


# --- ostrzeżenia dla właściciela konta ----------------------------------------------------------------


def notice(panel: Any, user: dict[str, Any], key: str, to: str | None = None, **params: Any) -> None:
    """„Zmieniono hasło”, „wyłączono 2FA”… na e-mail konta, w tle. Bez skrzynki panelu albo przy wyłączonej opcji nic nie robi."""
    conf = mailer.config(panel)
    if not conf.get("smtp_host") or not conf.get("notices", True) or user.get("activation"):
        return
    with language(user):
        subject, text = t(f"mail.notice.{key}"), t(f"mail.notice.{key}_text", email=user["email"], **params) + "\n\n" + t("mail.notice.not_you")

    async def work() -> None:
        try:
            await mailer.send(panel, to or user["email"], subject, text)
        except mailer.MailError:
            pass  # powód jest już w dzienniku poczty i w alercie

    run(panel, work())


def run(panel: Any, coro: Any) -> None:
    """Praca w tle, także z tras wykonywanych w wątku roboczym (bez pętli zdarzeń)."""
    try:
        task = asyncio.get_running_loop().create_task(coro)
    except RuntimeError:
        loop = getattr(panel, "loop", None)
        if not loop or loop.is_closed():
            coro.close()
            logger.warning("poczta: brak pętli zdarzeń, wiadomość pominięta")
            return
        asyncio.run_coroutine_threadsafe(coro, loop)
        return
    _background.add(task)
    task.add_done_callback(_background.discard)


async def account_alert(panel: Any, rule: str, user: dict[str, Any], text: str) -> None:
    from . import alerts
    from .notify import Message

    await alerts.event(panel, rule, Message(t(f"alerts.title.{rule}", name=user["email"]), text, alerts.RULES[rule].level))
