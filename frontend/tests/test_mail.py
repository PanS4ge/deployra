"""Skrzynka panelu: SMTP i IMAP na prawdziwych gniazdach, aktywacja kont, kody 2FA na e-mail, reset hasła, alerty."""

from __future__ import annotations

import asyncio
import re
import smtplib
import socketserver
import threading

import pytest
from fastapi.testclient import TestClient

from deployra_common.passwords import hash_password
from deployra_panel.services import account_mail, mailer


class Smtp(socketserver.StreamRequestHandler):
    def handle(self):
        say = lambda line: self.wfile.write(line.encode() + b"\r\n")  # noqa: E731
        say("220 test")
        while line := self.rfile.readline().decode().strip():
            word = line.split()[0].upper()
            if word == "EHLO":
                say("250-test\r\n250 AUTH PLAIN")
            elif word == "AUTH":
                import base64

                good = base64.b64decode(line.split()[2]).split(b"\0")[1:] == [b"panel@example.com", b"skrzynka"]
                say("235 ok" if good else "535 zly login")
            elif word == "RCPT":
                say("550 nie ma takiego" if "nieznany@" in line else "250 ok")
            elif word == "DATA":
                say("354 dawaj")
                body = b""
                while (row := self.rfile.readline()) != b".\r\n":
                    body += row
                self.server.mails.append(body)
                say("250 ok")
            elif word == "QUIT":
                say("221 pa")
                return
            else:
                say("250 ok")


class Imap(socketserver.StreamRequestHandler):
    def handle(self):
        say = lambda line: self.wfile.write(line.encode() + b"\r\n")  # noqa: E731
        box = self.server.box
        say("* OK IMAP4rev1 test")
        while line := self.rfile.readline().decode().strip():
            tag, word, *rest = line.split(" ", 2)
            args = rest[0] if rest else ""
            word = word.upper()
            if word == "CAPABILITY":
                say("* CAPABILITY IMAP4rev1")
            elif word == "LOGIN" and "skrzynka" not in args:
                say(f"{tag} NO [AUTHENTICATIONFAILED] Authentication failed")
                continue
            elif word == "EXAMINE":
                say(f"* {len(box)} EXISTS\r\n* OK [UIDVALIDITY 7]\r\n* OK [UIDNEXT {len(box) + 1}]")
            elif word == "UID" and args.startswith("SEARCH"):
                first = int(re.search(r"UID (\d+):", args).group(1))
                found = [n for n in range(1, len(box) + 1) if n >= first] or ([len(box)] if box else [])  # „*” zawsze coś zwraca
                say("* SEARCH " + " ".join(map(str, found)))
            elif word == "UID" and args.startswith("FETCH"):
                uid = int(args.split()[1])
                self.server.flags.append(args)
                raw = box[uid - 1]
                self.wfile.write(f"* {uid} FETCH (UID {uid} BODY[]<0> {{{len(raw)}}}\r\n".encode() + raw + b")\r\n")
            elif word == "LOGOUT":
                say(f"* BYE\r\n{tag} OK pa")
                return
            say(f"{tag} OK gotowe")


def _serve(handler):
    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    server.mails, server.box, server.flags = [], [], []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture
def servers(monkeypatch):
    smtp, imap = _serve(Smtp), _serve(Imap)
    monkeypatch.setattr(mailer, "_last", {})
    yield smtp, imap
    smtp.shutdown()
    imap.shutdown()


def _form(smtp, imap=None, **more):
    data = {"smtp_host": "127.0.0.1", "smtp_port": str(smtp.server_address[1]), "smtp_security": "none", "smtp_username": "panel@example.com",
            "smtp_password": "skrzynka", "sender_name": "Panel", "activation": "1", "notices": "1", "reset": "1"}
    if imap:
        data.update(imap_host="127.0.0.1", imap_port=str(imap.server_address[1]), imap_security="none")
    return {**data, **more}


@pytest.fixture
def box(admin, servers):
    assert admin.post("/settings/mail/save", data=_form(*servers)).status_code == 204
    return servers[0].mails


def _text(raw: bytes) -> str:
    import email
    import email.policy

    message = email.message_from_bytes(raw, policy=email.policy.default)
    return f"{message['To']}\n{message['Subject']}\n{message.get_body(('plain',)).get_content()}"


def _link(raw: bytes) -> str:
    return re.search(r"https://deploy\.example\.com(/login/\w+\?token=[\w-]+)", _text(raw)).group(1)


def _wait(mails: list, count: int) -> None:
    import time

    for _ in range(100):
        if len(mails) >= count:
            return
        time.sleep(0.05)
    raise AssertionError(f"przyszło {len(mails)} z {count}")


def _guest(admin) -> TestClient:
    return TestClient(admin.app, follow_redirects=False, headers={"HX-Request": "true"})


# --- skrzynka --------------------------------------------------------------------------------------


def test_connect_checks_server_and_hides_password(admin, servers):
    panel = admin.app.state.panel
    assert admin.post("/settings/mail/save", data=_form(*servers, smtp_password="zle")).status_code == 400
    assert not mailer.configured(panel)  # z niedziałającą skrzynką nikt nie dostałby linku
    assert admin.post("/settings/mail/save", data=_form(*servers)).status_code == 204
    assert panel.db.setting("mail").startswith("v1:")
    page = admin.get("/settings/mail").text
    assert "skrzynka" not in re.sub(r"mail\.\w+", "", page).replace("Odłącz skrzynkę", "").replace("skrzynkę", "").replace("skrzynki", "") or 'value="skrzynka"' not in page
    assert admin.post("/settings/mail/save", data=_form(*servers, smtp_password="")).status_code == 204  # puste = bez zmian
    assert mailer.config(panel)["smtp_password"] == "skrzynka" == mailer.config(panel)["imap_password"]
    # hasło nie pójdzie na inny serwer, gdy ktoś podmieni sam adres
    assert admin.post("/settings/mail/save", data=_form(*servers, smtp_password="", smtp_host="localhost")).status_code == 400
    assert admin.post("/settings/mail/test").status_code == 204
    assert "admin@example.com" in _text(servers[0].mails[-1])


@pytest.mark.parametrize("bad", [{"smtp_host": ""}, {"smtp_host": "a b"}, {"smtp_port": "99999"}, {"smtp_security": "x"}, {"sender": "nie-adres"}])
def test_bad_settings(admin, servers, bad):
    assert admin.post("/settings/mail/save", data=_form(servers[0], **bad)).status_code == 400


def test_headers_cannot_be_injected():
    message = mailer.compose({"sender": "a@example.com", "sender_name": "P"}, "b@example.com", "Temat\r\nBcc: zly@example.com", "<b>x</b>", "https://x.example/?a=1&b=2", "Klik")
    assert message["Bcc"] is None and "&lt;b&gt;x" in message.get_body(("html",)).get_content()


BOUNCE = """From: mailer-daemon@example.com
Subject: Undelivered
Content-Type: multipart/report; report-type=delivery-status; boundary=b

--b
Content-Type: text/plain

Nie ma takiego adresu
--b
Content-Type: message/delivery-status

Reporting-MTA: dns; example.com

Final-Recipient: rfc822; ola@example.com
Action: failed
Status: 5.1.1
Diagnostic-Code: smtp; 550 5.1.1 User unknown

--b
Content-Type: message/rfc822

Message-ID: {id}
Subject: Aktywuj konto

Treść
--b--
"""


def test_bounce_is_noticed_once_and_only_for_our_mail(admin, box, servers):
    panel, imap = admin.app.state.panel, servers[1]
    imap.box.append(b"Subject: stara\r\n\r\nx")
    conf = mailer.config(panel)
    run = lambda: asyncio.run(mailer.check_inbox(panel, conf))  # noqa: E731
    assert run() == 0 and not imap.flags  # pierwsze połączenie nie czyta starych wiadomości
    asyncio.run(mailer.send(panel, "ola@example.com", "Aktywuj konto", "x"))
    row = panel.db.fetchone("SELECT * FROM mail_log ORDER BY id DESC")
    imap.box.append(BOUNCE.format(id="<obcy@example.com>").replace("\n", "\r\n").encode())
    imap.box.append(b"\xff\xfe popsuta")
    imap.box.append(BOUNCE.format(id=row["message_id"]).replace("\n", "\r\n").encode())
    assert run() == 1 and all("PEEK" in f for f in imap.flags)  # nie oznacza jako przeczytane
    row = panel.db.get("mail_log", row["id"])
    assert row["status"] == "bounced" and "User unknown" in row["error"]
    assert "ola@example.com" in admin.get("/settings/mail").text
    assert run() == 0


def test_mail_down_alert_goes_on_and_off(admin, box, servers, monkeypatch):
    panel = admin.app.state.panel
    active = lambda: panel.db.fetchall("SELECT * FROM alerts WHERE rule = 'mail_down' AND status = 'firing'")  # noqa: E731
    real = mailer.deliver
    monkeypatch.setattr(mailer, "deliver", lambda *a: (_ for _ in ()).throw(smtplib.SMTPServerDisconnected("nie ma")))
    for _ in range(2):
        with pytest.raises(mailer.MailError):
            asyncio.run(mailer.send(panel, "a@example.com", "x", "y"))
    assert len(active()) == 1
    monkeypatch.setattr(mailer, "deliver", real)
    asyncio.run(mailer.send(panel, "a@example.com", "x", "y"))
    assert active() == []
    with pytest.raises(mailer.MailError):  # zły adres to nie awaria skrzynki
        asyncio.run(mailer.send(panel, "nieznany@example.com", "x", "y"))
    assert active() == []


def test_tick_watches_both_directions(admin, box, servers):
    panel = admin.app.state.panel
    asyncio.run(mailer.tick(panel))
    assert panel.db.setting("mail_inbox")["validity"] == 7
    mailer.save(panel, {**mailer.config(panel), "imap_password": "zle"})
    asyncio.run(mailer.tick(panel))
    alert = panel.db.fetchone("SELECT * FROM alerts WHERE rule = 'mail_down' AND status = 'firing'")
    assert alert["target_name"] == "IMAP" and "zle" not in alert["message"].replace("złe", "")
    assert admin.post("/settings/mail/delete").status_code == 204
    asyncio.run(mailer.tick(panel))
    assert not panel.db.fetchone("SELECT * FROM alerts WHERE rule = 'mail_down' AND status = 'firing'")


def test_alert_channel_can_use_panel_mailbox(admin, box):
    from deployra_panel.services import notify

    panel = admin.app.state.panel
    channel = notify.save_channel(panel, "Poczta", "email", {"to": "admin@example.com, nieznany@example.com"})
    before = panel.db.scalar("SELECT COUNT(*) AS n FROM alerts")
    assert asyncio.run(notify.send_to_channel(panel, channel, notify.Message("Węzeł padł", "x", "err")))  # drugi adres odrzucony
    assert "Węzeł padł" in _text(box[-1]) and panel.db.scalar("SELECT COUNT(*) AS n FROM alerts") == before  # bez alertu o alercie
    with pytest.raises(ValueError):
        notify.validate("email", {"to": "a@example.com", "host": "smtp.example.com"})


# --- aktywacja konta ---------------------------------------------------------------------------------


def _create(admin, email="ola@example.com", **more):
    return admin.post("/settings/users/save", data={"email": email, "name": "Ola", **more})


def test_new_account_needs_activation(admin, box):
    panel = admin.app.state.panel
    assert _create(admin).status_code == 204  # bez hasła: ustawi je właścicielka
    user = panel.db.fetchone("SELECT * FROM users WHERE email = 'ola@example.com'")
    assert user["activation"] == "pending" and "czeka na aktywację" in admin.get("/settings/users").text
    link, guest = _link(box[-1]), _guest(admin)
    page = guest.get(link)
    assert page.status_code == 200 and 'name="password"' in page.text and page.headers["Referrer-Policy"] == "no-referrer"
    assert panel.db.get("users", user["id"])["activation"] == "pending"  # samo otwarcie linku nic nie robi
    token = link.partition("token=")[2]
    assert guest.post("/login/activate", data={"token": token, "password": "krotkie", "password_repeat": "krotkie"}).status_code == 400
    assert guest.post("/login/activate", data={"token": token, "password": "ola-haslo-1", "password_repeat": "ola-haslo-1"}).status_code == 204
    assert guest.post("/login/activate", data={"token": token, "password": "inne-haslo-1", "password_repeat": "inne-haslo-1"}).status_code == 410
    assert guest.get(link).status_code == 410
    assert guest.post("/login", data={"email": "ola@example.com", "password": "ola-haslo-1"}).headers["HX-Redirect"] == "/"


def test_password_does_not_open_waiting_account(admin, box):
    panel = admin.app.state.panel
    _create(admin, password="ola-haslo-1")
    guest = _guest(admin)
    for _ in range(2):
        refused = guest.post("/login", data={"email": "ola@example.com", "password": "ola-haslo-1"})
        assert refused.status_code == 403 and "dpl_session" not in guest.cookies
    assert len(box) == 1  # link wyszedł przed chwilą, więc nie ma następnego
    user = panel.db.fetchone("SELECT * FROM users WHERE email = 'ola@example.com'")
    page = guest.get(_link(box[-1])).text
    assert 'name="password"' not in page
    assert admin.post(f"/settings/users/{user['id']}/activation/skip").status_code == 204  # mail nie dochodzi
    assert guest.get(_link(box[-1])).status_code == 410
    assert guest.post("/login", data={"email": "ola@example.com", "password": "ola-haslo-1"}).status_code == 204


def test_failed_invitation_keeps_account_and_can_be_resent(admin, box):
    panel = admin.app.state.panel
    made = _create(admin, email="nieznany@example.com")
    assert made.status_code == 204 and "dpl_flash" in made.headers["set-cookie"]
    user = panel.db.fetchone("SELECT * FROM users WHERE email = 'nieznany@example.com'")
    assert user["activation"] == "pending"
    # poprawiony adres od razu dostaje nowy link
    assert _create(admin, email="ola@example.com", id=user["id"]).status_code == 204
    assert "ola@example.com" in _text(box[-1])


def test_without_mailbox_accounts_work_as_before(admin):
    assert _create(admin).status_code == 400  # hasło wymagane
    assert _create(admin, password="ola-haslo-1").status_code == 204
    assert _guest(admin).post("/login", data={"email": "ola@example.com", "password": "ola-haslo-1"}).status_code == 204


# --- 2FA na e-mail -----------------------------------------------------------------------------------


def _code(raw: bytes) -> str:
    return re.search(r"\b(\d{6})\b", _text(raw)).group(1)


def _enable(admin, box) -> list[str]:
    before = len(box)
    assert admin.post("/account/2fa/email/start").status_code == 200
    _wait(box, before + 1)
    assert admin.post("/account/2fa/email/enable", data={"code": "abc"}).status_code == 400
    done = admin.post("/account/2fa/email/enable", data={"code": _code(box[-1])})
    assert done.status_code == 200, done.headers.get("HX-Trigger")
    return sorted(set(re.findall(r"[A-Z2-9]{4}-[A-Z2-9]{4}", done.text)))


def test_email_codes(admin, box, monkeypatch):
    monkeypatch.setattr(account_mail, "CODE_GAP", 0)
    panel = admin.app.state.panel
    backup = _enable(admin, box)
    assert len(backup) == 10
    guest = _guest(admin)
    first = guest.post("/login", data={"email": "admin@example.com", "password": "bardzo-tajne"})
    assert first.headers["HX-Redirect"].startswith("/login/2fa") and "dpl_session" not in guest.cookies
    page = guest.get("/login/2fa").text
    assert "a•••@example.com" in page
    old = _code(box[-1])
    assert guest.post("/login/2fa/resend").status_code == 200
    code = _code(box[-1])
    assert old == code or guest.post("/login/2fa", data={"code": old}).status_code == 401  # nowy kod unieważnia poprzedni
    assert guest.post("/login/2fa", data={"code": code}).status_code == 204
    assert not [m for m in panel.db.fetchall("SELECT subject FROM mail_log") if code in m["subject"]]  # kod nie trafia do dziennika
    other = _guest(admin)
    other.post("/login", data={"email": "admin@example.com", "password": "bardzo-tajne"})
    assert other.post("/login/2fa", data={"code": code}).status_code == 401  # kod działa raz
    assert other.post("/login/2fa", data={"code": backup[0]}).status_code == 204


def test_code_has_few_tries(admin, box, monkeypatch):
    panel = admin.app.state.panel
    user = panel.db.get("users", 1)
    asyncio.run(account_mail.send_code(panel, user))
    code = _code(box[-1])
    for _ in range(account_mail.CODE_TRIES):
        assert not account_mail.check_code(panel, user, "000000" if code != "000000" else "111111")
    assert not account_mail.check_code(panel, user, code)
    assert asyncio.run(account_mail.send_code(panel, user)) is False  # za szybko
    monkeypatch.setattr(account_mail, "CODE_GAP", 0)
    for _ in range(account_mail.CODES_PER_HOUR - 1):
        assert asyncio.run(account_mail.send_code(panel, user))
    with pytest.raises(mailer.MailError):
        asyncio.run(account_mail.send_code(panel, user))


def test_mailbox_stays_while_someone_needs_codes(admin, box, monkeypatch):
    monkeypatch.setattr(account_mail, "CODE_GAP", 0)
    panel = admin.app.state.panel
    _enable(admin, box)
    assert admin.post("/settings/mail/delete").status_code == 400
    assert admin.post("/settings/users/require-2fa").status_code == 204  # kody na e-mail też się liczą
    panel.db.set_setting("require_2fa", False)
    admin.post("/account/2fa/email/send")
    before = len(box)
    assert admin.post("/account/2fa/disable", data={"password": "bardzo-tajne", "code": _code(box[-1])}).status_code == 204
    assert not panel.db.get("users", 1)["email_2fa"]
    _wait(box, before + 1)
    assert "Wyłączono 2FA" in _text(box[-1])


# --- hasło i adres -----------------------------------------------------------------------------------


def test_forgotten_password(admin, box):
    panel, guest = admin.app.state.panel, _guest(admin)
    assert "/login/forgot" in guest.get("/login").text
    assert guest.post("/login/forgot", data={"email": "nikt@example.com"}).headers["HX-Redirect"] == "/login"
    assert guest.post("/login/forgot", data={"email": "admin@example.com"}).headers["HX-Redirect"] == "/login"
    _wait(box, 1)
    assert len(box) == 1 and "admin@example.com" in _text(box[0])
    token = _link(box[0]).partition("token=")[2]
    assert guest.post("/login/reset", data={"token": token, "password": "nowe-haslo-1", "password_repeat": "nowe-haslo-1"}).status_code == 204
    assert panel.sessions.of_user(1) == []  # wszystkie sesje zakończone
    assert guest.post("/login/reset", data={"token": token, "password": "nowe-haslo-2", "password_repeat": "nowe-haslo-2"}).status_code == 410
    assert guest.post("/login", data={"email": "admin@example.com", "password": "nowe-haslo-1"}).status_code == 204


def test_forgotten_password_is_off_by_default(admin, servers):
    admin.post("/settings/mail/save", data={k: v for k, v in _form(*servers).items() if k != "reset"})
    guest = _guest(admin)
    assert "/login/forgot" not in guest.get("/login").text
    assert guest.post("/login/forgot", data={"email": "admin@example.com"}).status_code == 403


def test_link_never_uses_foreign_host(admin, box):
    guest = _guest(admin)
    guest.post("/login/forgot", data={"email": "admin@example.com"}, headers={"host": "zly.example.net"})
    _wait(box, 1)
    assert "https://deploy.example.com/" in _text(box[0]) and "zly.example.net" not in _text(box[0])


def test_new_address_needs_confirmation(admin, box):
    panel = admin.app.state.panel
    saved = admin.post("/settings/users/save", data={"id": 1, "email": "nowy@example.com", "current_password": "bardzo-tajne"})
    assert saved.status_code == 204 and panel.db.get("users", 1)["email"] == "admin@example.com"
    link = _link(box[-1])
    assert "nowy@example.com" in _text(box[-1])
    guest = _guest(admin)
    assert guest.get(link).status_code == 200
    before = len(box)
    assert guest.post("/login/email", data={"token": link.partition("token=")[2]}).status_code == 204
    assert panel.db.get("users", 1)["email"] == "nowy@example.com" and not panel.db.get("users", 1)["email_self"]
    _wait(box, before + 1)
    assert _text(box[-1]).startswith("admin@example.com")  # ostrzeżenie idzie na stary adres


def test_changing_someone_elses_address_warns_them(admin, box):
    panel = admin.app.state.panel
    user = panel.db.insert("users", email="ola@example.com", password_hash=hash_password("ola-haslo-1"), permissions="", created_at="x", undeletable=0)
    assert _create(admin, email="ola2@example.com", id=user).status_code == 204
    assert panel.db.get("users", user)["email"] == "ola2@example.com"
    _wait(box, 1)
    assert _text(box[-1]).startswith("ola@example.com")
