"""Skrzynka panelu: podłączenie do istniejącego konta e-mail.

SMTP wysyła (linki aktywacyjne, kody 2FA, powiadomienia o koncie, alerty), IMAP czyta zwroty, czyli wiadomości „nie udało się
doręczyć”. Deployra nie jest serwerem poczty. Dane skrzynki leżą w bazie zaszyfrowane, treści wysłanych wiadomości nie zapisujemy.
"""

from __future__ import annotations

import asyncio
import email
import email.policy
import html
import imaplib
import json
import re
import smtplib
import ssl
import time
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from typing import Any

from loguru import logger

from ..i18n import t

SETTING, INBOX_STATE = "mail", "mail_inbox"
SECURITY = ("starttls", "ssl", "none")
EMAIL = re.compile(r"^[^@\s<>\"]+@[^@\s<>\"]+\.[^@\s<>\"]+$")
HOST = re.compile(r"^[A-Za-z0-9.:_-]{1,253}$")
TIMEOUT = 20
KEEP_LOG = 30 * 86400
INBOX_EVERY, SMTP_EVERY = 300, 3600
MAX_MAILS, MAX_BYTES = 50, 256 * 1024
SMTP_TARGET, IMAP_TARGET = 1, 2  # „numer” celu alertu mail_down

# Popularne skrzynki: użytkownik wybiera nazwę zamiast szukać adresów serwerów
PRESETS: dict[str, dict[str, Any]] = {
    "gmail": {"name": "Gmail", "smtp_host": "smtp.gmail.com", "smtp_port": 465, "smtp_security": "ssl", "imap_host": "imap.gmail.com"},
    "icloud": {"name": "iCloud", "smtp_host": "smtp.mail.me.com", "smtp_port": 587, "smtp_security": "starttls", "imap_host": "imap.mail.me.com"},
    "zoho": {"name": "Zoho", "smtp_host": "smtp.zoho.eu", "smtp_port": 465, "smtp_security": "ssl", "imap_host": "imap.zoho.eu"},
    "onet": {"name": "Onet", "smtp_host": "smtp.poczta.onet.pl", "smtp_port": 465, "smtp_security": "ssl", "imap_host": "imap.poczta.onet.pl"},
    "wp": {"name": "WP", "smtp_host": "smtp.wp.pl", "smtp_port": 465, "smtp_security": "ssl", "imap_host": "imap.wp.pl"},
    "o2": {"name": "o2", "smtp_host": "poczta.o2.pl", "smtp_port": 465, "smtp_security": "ssl", "imap_host": "poczta.o2.pl"},
    "interia": {"name": "Interia", "smtp_host": "poczta.interia.pl", "smtp_port": 465, "smtp_security": "ssl", "imap_host": "poczta.interia.pl"},
    "ovh": {"name": "OVH", "smtp_host": "ssl0.ovh.net", "smtp_port": 465, "smtp_security": "ssl", "imap_host": "ssl0.ovh.net"},
}  # fmt: skip

_last: dict[str, float] = {}  # ostatnie sprawdzenie skrzynki i SMTP


class MailError(ValueError):
    """Powód do pokazania użytkownikowi."""


# --- ustawienia ---------------------------------------------------------------------------------


def config(panel: Any) -> dict[str, Any]:
    raw = panel.sealer.unseal(panel.db.setting(SETTING))
    return json.loads(raw) if raw else {}


def configured(panel: Any) -> bool:
    return bool(config(panel).get("smtp_host"))


def activation_on(panel: Any) -> bool:
    conf = config(panel)
    return bool(conf.get("smtp_host") and conf.get("activation", True))


def reset_on(panel: Any) -> bool:
    conf = config(panel)
    return bool(conf.get("smtp_host") and conf.get("reset"))


def base_url(panel: Any) -> str:
    """Adres panelu do linków. Nigdy z nagłówka Host żądania: obcy mógłby wtedy wysłać komuś link na swoją stronę."""
    domain = str(panel.db.setting("panel_domain") or "").strip().lower()
    return f"https://{domain}" if domain else str(config(panel).get("base") or "")


def _port(value: str, default: int) -> int:
    if not value:
        return default
    if not value.isdigit() or not 1 <= int(value) <= 65535:
        raise ValueError(t("mail.bad_port"))
    return int(value)


def parse(panel: Any, form: dict[str, str], base: str) -> dict[str, Any]:
    """Formularz → ustawienia. Puste hasło zostawia poprzednie, ale tylko dla tego samego serwera i loginu."""
    old = config(panel)
    get = lambda key: str(form.get(key) or "").strip()  # noqa: E731
    out: dict[str, Any] = {"base": base, "activation": bool(get("activation")), "reset": bool(get("reset")), "notices": bool(get("notices"))}
    for kind, default in (("smtp", {"ssl": 465, "starttls": 587, "none": 25}), ("imap", {"ssl": 993, "starttls": 143, "none": 143})):
        host, security = get(f"{kind}_host"), get(f"{kind}_security") or ("starttls" if kind == "smtp" else "ssl")
        if not host:
            if kind == "smtp":
                raise ValueError(t("mail.need_smtp"))
            continue
        if not HOST.match(host) or security not in SECURITY:
            raise ValueError(t("mail.bad_host"))
        username, password = get(f"{kind}_username"), str(form.get(f"{kind}_password") or "")
        if kind == "imap":  # zwykle to ta sama skrzynka, więc wystarczy wpisać dane raz
            username = username or out["smtp_username"]
        if not password and old.get(f"{kind}_host") == host and old.get(f"{kind}_username") == username:
            password = old.get(f"{kind}_password", "")
        if kind == "imap" and not password and username == out["smtp_username"]:
            password = out["smtp_password"]
        out.update({f"{kind}_host": host, f"{kind}_port": _port(get(f"{kind}_port"), default[security]), f"{kind}_security": security,
                    f"{kind}_username": username[:200], f"{kind}_password": password[:500]})  # fmt: skip
        if username and not password:
            raise ValueError(t("mail.need_password"))
    sender = get("sender").lower() or (out["smtp_username"] if EMAIL.match(out["smtp_username"]) else "")
    if not EMAIL.match(sender):
        raise ValueError(t("mail.bad_sender"))
    out.update(sender=sender, sender_name=re.sub(r"[\r\n\"<>]", "", get("sender_name"))[:60] or "Deployra", folder=get("folder")[:100] or "INBOX")
    return out


def save(panel: Any, conf: dict[str, Any]) -> None:
    old = config(panel)
    panel.db.set_setting(SETTING, panel.sealer.seal(json.dumps(conf)))
    if (old.get("imap_host"), old.get("imap_username"), old.get("folder")) != (conf.get("imap_host"), conf.get("imap_username"), conf.get("folder")):
        panel.db.set_setting(INBOX_STATE, None)
    _last.clear()


def remove(panel: Any) -> None:
    """Odłączenie skrzynki. Konta z kodami na e-mail nie mogłyby się potem zalogować, więc najpierw muszą zmienić sposób."""
    stuck = panel.db.fetchall("SELECT email FROM users WHERE email_2fa = 1 ORDER BY email")
    if stuck:
        raise ValueError(t("mail.used_for_2fa", accounts=", ".join(u["email"] for u in stuck[:5])))
    panel.db.set_setting(SETTING, None)
    panel.db.set_setting(INBOX_STATE, None)


# --- wysyłanie ----------------------------------------------------------------------------------


def _smtp(conf: dict[str, Any]) -> smtplib.SMTP:
    context = ssl.create_default_context()
    if conf["smtp_security"] == "ssl":
        server: smtplib.SMTP = smtplib.SMTP_SSL(conf["smtp_host"], conf["smtp_port"], timeout=TIMEOUT, context=context)
    else:
        server = smtplib.SMTP(conf["smtp_host"], conf["smtp_port"], timeout=TIMEOUT)
    try:
        if conf["smtp_security"] == "starttls":
            server.starttls(context=context)
        if conf.get("smtp_username"):
            server.login(conf["smtp_username"], conf.get("smtp_password") or "")
    except BaseException:
        server.close()
        raise
    return server


def explain(exc: BaseException) -> str:
    """Błąd poczty po ludzku; bez loginu i hasła (serwery potrafią powtórzyć login w odpowiedzi)."""
    if isinstance(exc, smtplib.SMTPAuthenticationError) or (isinstance(exc, imaplib.IMAP4.error) and "auth" in str(exc).lower()):
        return t("mail.err_auth")
    if isinstance(exc, smtplib.SMTPNotSupportedError):
        return t("mail.err_unsupported")
    if isinstance(exc, ssl.SSLError):
        return t("mail.err_tls")
    if isinstance(exc, (TimeoutError, ConnectionError, OSError)) and not isinstance(exc, smtplib.SMTPException):
        return t("mail.err_connect", error=type(exc).__name__)
    if isinstance(exc, smtplib.SMTPResponseException):
        detail = exc.smtp_error.decode("utf-8", "replace") if isinstance(exc.smtp_error, bytes) else str(exc.smtp_error)
        return f"SMTP {exc.smtp_code}: {detail}"[:300]
    return f"{type(exc).__name__}: {exc}"[:300]


def compose(conf: dict[str, Any], to: str, subject: str, text: str, link: str = "", button: str = "") -> EmailMessage:
    message = EmailMessage()
    message["Subject"] = " ".join(subject.split())[:200]
    message["From"] = formataddr((conf["sender_name"], conf["sender"]))
    message["To"] = to
    message["Date"] = formatdate(localtime=False)
    message["Message-ID"] = make_msgid(domain=conf["sender"].rpartition("@")[2])
    message["Auto-Submitted"] = "auto-generated"  # autoresponder nie odpisze
    message.set_content(f"{text}\n\n{link}\n" if link else f"{text}\n")
    paragraphs = "".join(f'<p style="margin:0 0 14px;line-height:1.5">{html.escape(p).replace(chr(10), "<br>")}</p>' for p in text.split("\n\n"))
    action = (f'<p style="margin:22px 0"><a href="{html.escape(link, quote=True)}" style="background:#6d28d9;color:#fff;padding:12px 20px;border-radius:9px;'
              f'text-decoration:none;font-weight:700;display:inline-block">{html.escape(button)}</a></p>'
              f'<p style="margin:0;color:#667085;font-size:12px;word-break:break-all">{html.escape(link)}</p>') if link else ""  # fmt: skip
    message.add_alternative(
        f'<!DOCTYPE html><html><body style="margin:0;padding:24px;background:#f4f4f7;font-family:system-ui,-apple-system,Segoe UI,sans-serif;color:#1f2333">'
        f'<div style="max-width:520px;margin:0 auto;background:#fff;border-radius:14px;padding:28px"><h2 style="margin:0 0 16px;font-size:20px">'
        f'{html.escape(subject)}</h2>{paragraphs}{action}</div></body></html>', subtype="html")  # fmt: skip
    return message


def deliver(conf: dict[str, Any], message: EmailMessage) -> None:
    """Jedno połączenie, jedna wiadomość. Wywołuj w wątku."""
    server = _smtp(conf)
    try:
        server.send_message(message)
    finally:
        try:
            server.quit()
        except (smtplib.SMTPException, OSError):
            server.close()


def _send(panel: Any, to: str, subject: str, text: str, link: str = "", button: str = "", logged: str = "", kind: str = "account") -> BaseException | None:
    conf = config(panel)
    if not conf.get("smtp_host"):
        raise MailError(t("mail.not_configured"))
    message, error = compose(conf, to, subject, text, link, button), None
    try:
        deliver(conf, message)
    except Exception as exc:  # noqa: BLE001 — każdy błąd trafia do dziennika poczty
        error = exc
    panel.db.insert("mail_log", message_id=str(message["Message-ID"])[:190], kind=kind, recipient=to[:190],
                    subject=(logged or subject)[:200],
                    status="failed" if error else "sent", error=explain(error) if error else None, created_at=time.time())  # fmt: skip
    return error


async def send(panel: Any, to: str, subject: str, text: str, link: str = "", button: str = "", logged: str = "") -> None:
    """Wysyła wiadomość albo rzuca `MailError`. Odrzucony adres to kłopot tej wiadomości, każdy inny błąd to awaria poczty.
    `logged`: temat do dziennika, gdy w prawdziwym jest kod."""
    logged = logged or subject
    error = await asyncio.to_thread(_send, panel, to, subject, text, link, button, logged)
    refused = isinstance(error, smtplib.SMTPRecipientsRefused)
    if refused:
        await _bounced(panel, to, logged, t("mail.err_refused"))
    else:
        await _state(panel, SMTP_TARGET, "SMTP", explain(error) if error else None)
    if error:
        logger.warning(f"poczta: „{logged}” do {to} nie wyszła: {explain(error)}")
        raise MailError(t("mail.err_refused") if refused else explain(error))


async def send_alert(panel: Any, to: str, subject: str, text: str) -> None:
    """Wiadomość z kanału alertów. Jej błąd widać przy kanale, a kolejnego alertu nie robi, bo kręciłby się w kółko."""
    for address in [a.strip() for a in to.split(",") if a.strip()]:
        if error := await asyncio.to_thread(_send, panel, address, subject, text, kind="alert"):
            raise MailError(explain(error))


def recent(panel: Any, limit: int = 30) -> list[dict[str, Any]]:
    return panel.db.fetchall("SELECT * FROM mail_log ORDER BY id DESC LIMIT ?", [limit])


# --- alerty ---------------------------------------------------------------------------------------


async def _state(panel: Any, target: int, name: str, error: str | None) -> None:
    """Alert „poczta nie działa” włącza się raz i gaśnie po pierwszej udanej próbie."""
    from . import watch

    await watch._set(panel, "mail_down", "mail", target, name, bool(error), error or "", t("mail.works_again"))


async def _bounced(panel: Any, to: str, subject: str, reason: str) -> None:
    from . import alerts
    from .notify import Message

    await alerts.event(panel, "mail_bounced", Message(t("alerts.title.mail_bounced", name=to), t("mail.bounced_text", subject=subject, reason=reason), "warn"))


# --- odbieranie (IMAP) -----------------------------------------------------------------------------


def _imap(conf: dict[str, Any]) -> imaplib.IMAP4:
    context = ssl.create_default_context()
    if conf["imap_security"] == "ssl":
        box: imaplib.IMAP4 = imaplib.IMAP4_SSL(conf["imap_host"], conf["imap_port"], ssl_context=context, timeout=TIMEOUT)
    else:
        box = imaplib.IMAP4(conf["imap_host"], conf["imap_port"], timeout=TIMEOUT)
    try:
        if conf["imap_security"] == "starttls":
            box.starttls(context)
        box.login(conf["imap_username"], conf.get("imap_password") or "")
        name = '"' + conf["folder"].replace("\\", "\\\\").replace('"', '\\"') + '"'
        if box.select(name, readonly=True)[0] != "OK":  # tylko do odczytu: nie oznaczamy cudzych wiadomości jako przeczytane
            raise MailError(t("mail.no_folder", name=conf["folder"]))
    except BaseException:
        try:
            box.shutdown()
        except OSError:
            pass
        raise
    return box


def _number(box: imaplib.IMAP4, name: str) -> int:
    value = (box.response(name)[1] or [None])[0]
    return int(value) if value and value.isdigit() else 0


def parse_bounce(raw: bytes) -> dict[str, str] | None:
    """Raport „nie doręczono” (RFC 3464) → {message_id, recipient, reason}; None dla każdej innej wiadomości."""
    message = email.message_from_bytes(raw, policy=email.policy.default)
    if message.get_content_type() != "multipart/report":
        return None
    failed, original = None, ""
    for part in message.walk():
        kind = part.get_content_type()
        if kind == "message/delivery-status":
            for block in part.get_payload() if isinstance(part.get_payload(), list) else []:
                if str(block.get("Action") or "").strip().lower() == "failed":
                    address = str(block.get("Final-Recipient") or block.get("Original-Recipient") or "").rpartition(";")[2].strip()
                    failed = {"recipient": address.lower()[:190], "reason": " ".join(str(block.get("Diagnostic-Code") or block.get("Status") or "").split())[:300]}
        elif kind == "message/rfc822" and isinstance(part.get_payload(), list) and part.get_payload():
            original = original or str(part.get_payload()[0].get("Message-ID") or "")
        elif kind == "text/rfc822-headers":
            original = original or str(email.message_from_string(str(part.get_payload(decode=True) or b"", "utf-8", "replace")).get("Message-ID") or "")
    return {**failed, "message_id": original.strip()[:190]} if failed and original.strip() else None


def _read_inbox(conf: dict[str, Any], state: dict[str, Any]) -> tuple[list[dict[str, str]], dict[str, Any]]:
    box = _imap(conf)
    try:
        validity, following = _number(box, "UIDVALIDITY"), _number(box, "UIDNEXT")
        if state.get("validity") != validity or not state.get("last"):  # pierwsze połączenie: starych wiadomości nie przeglądamy
            return [], {"validity": validity, "last": max(following - 1, 1)}
        last, found = int(state["last"]), []
        uids = [int(u) for u in (box.uid("search", None, f"UID {last + 1}:*")[1][0] or b"").split() if int(u) > last]
        for uid in uids[:MAX_MAILS]:
            for item in box.uid("fetch", str(uid), f"(BODY.PEEK[]<0.{MAX_BYTES}>)")[1] or []:
                if isinstance(item, tuple):
                    try:
                        bounce = parse_bounce(item[1])
                    except Exception:  # noqa: BLE001 — obca, popsuta wiadomość nie może zatrzymać skrzynki
                        bounce = None
                    if bounce:
                        found.append(bounce)
            last = uid
        return found, {"validity": validity, "last": last}
    finally:
        try:
            box.logout()
        except (imaplib.IMAP4.error, OSError):
            pass


async def check_inbox(panel: Any, conf: dict[str, Any]) -> int:
    """Nowe zwroty → wpisy w dzienniku i alerty. Liczy się tylko raport o wiadomości, którą naprawdę wysłaliśmy."""
    bounces, state = await asyncio.to_thread(_read_inbox, conf, panel.db.setting(INBOX_STATE) or {})
    count = 0
    for bounce in bounces:
        row = panel.db.fetchone("SELECT * FROM mail_log WHERE message_id = ? AND status = 'sent'", [bounce["message_id"]])
        if row:
            panel.db.update("mail_log", row["id"], status="bounced", error=bounce["reason"] or "?")
            if row["kind"] == "alert":  # alert o niedoręczonym alercie wracałby bez końca, więc tylko dzwonek w panelu
                panel.notify(t("alerts.title.mail_bounced", name=row["recipient"]), "warn")
            else:
                await _bounced(panel, row["recipient"], row["subject"] or "", bounce["reason"] or "?")
            count += 1
    panel.db.set_setting(INBOX_STATE, state)
    return count


def _probe(conf: dict[str, Any]) -> None:
    server = _smtp(conf)
    try:
        server.noop()
    finally:
        server.close()


async def test(conf: dict[str, Any]) -> dict[str, str | None]:
    """Połączenie z oboma serwerami bez wysyłania: {smtp: błąd albo None, imap: …}."""

    async def attempt(work: Any) -> str | None:
        try:
            await asyncio.to_thread(work, conf)
        except Exception as exc:  # noqa: BLE001 — powód pokazujemy w ustawieniach
            return explain(exc)
        return None

    out = {"smtp": await attempt(_probe)}
    if conf.get("imap_host"):
        out["imap"] = await attempt(lambda c: _imap(c).logout())
    return out


async def tick(panel: Any) -> None:
    """Co minutę z `watch.tick`: skrzynka co 5 minut, próba SMTP co godzinę."""
    conf, stamp = config(panel), time.time()
    if not conf.get("smtp_host"):
        for target in (SMTP_TARGET, IMAP_TARGET):  # po odłączeniu skrzynki stary alert nie może wisieć
            await _state(panel, target, "", None)
        return
    if stamp - _last.get("smtp", 0) >= SMTP_EVERY:
        _last["smtp"] = stamp
        await _state(panel, SMTP_TARGET, "SMTP", (await test({**conf, "imap_host": ""}))["smtp"])
        panel.db.execute("DELETE FROM mail_log WHERE created_at < ?", [stamp - KEEP_LOG])
    if not conf.get("imap_host"):
        await _state(panel, IMAP_TARGET, "IMAP", None)
    elif stamp - _last.get("imap", 0) >= INBOX_EVERY:
        _last["imap"] = stamp
        try:
            await check_inbox(panel, conf)
            await _state(panel, IMAP_TARGET, "IMAP", None)
        except Exception as exc:  # noqa: BLE001
            await _state(panel, IMAP_TARGET, "IMAP", explain(exc))
