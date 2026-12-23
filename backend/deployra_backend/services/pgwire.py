"""Mały klient PostgreSQL dla przeglądarki baz: protokół v3, zapytania proste, wyniki jako tekst.

Obejmuje tylko to, czego potrzebuje przeglądarka: logowanie (hasło jawne, MD5, SCRAM-SHA-256), SSL i czytanie wyniku
wiersz po wierszu, żeby `SELECT *` z dużej tabeli nie trafiał w całości do pamięci. Kursor ma te same metody co PyMySQL.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import socket
import ssl as ssllib
import struct
import unicodedata
from typing import Any

PROTOCOL, SSL_REQUEST = 196608, 80877103
MAX_MESSAGE = 1 << 30
INTEGERS = {20, 21, 23, 26}  # int8, int2, int4, oid
BOOL, BYTEA = 16, 17
_PLACEHOLDER = re.compile(r"%(s|%)")


class PgError(Exception):
    def __init__(self, message: str, code: str = "") -> None:
        super().__init__(message)
        self.code = code


def quote(value: Any) -> str:
    """Wartość jako literał SQL; zapis E'' działa niezależnie od ustawienia standard_conforming_strings."""
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, (bytes, bytearray)):  # klucz typu bytea
        return f" E'\\\\x{bytes(value).hex()}'"
    text = str(value).replace("\0", "").replace("'", "''")
    return " E'" + text.replace("\\", "\\\\") + "'" if "\\" in text else f"'{text}'"


def scram_client(password: str, first_bare: str, server_first: str, digest: str = "sha256") -> tuple[str, str]:
    """(odpowiedź klienta, oczekiwany podpis serwera) dla SCRAM-SHA-256 (RFC 7677); SHA-1 mają starsze konta MongoDB."""
    fields = dict(part.split("=", 1) for part in server_first.split(",") if "=" in part)
    salt, rounds = base64.b64decode(fields["s"]), int(fields["i"])
    secret = unicodedata.normalize("NFKC", password).encode()
    salted = hashlib.pbkdf2_hmac(digest, secret, salt, rounds)

    def sign(key: bytes, text: str | bytes) -> bytes:
        return hmac.new(key, text.encode() if isinstance(text, str) else text, digest).digest()

    client_key = sign(salted, "Client Key")
    without_proof = f"c=biws,r={fields['r']}"
    message = f"{first_bare},{server_first},{without_proof}"
    signature = sign(hashlib.new(digest, client_key).digest(), message)
    proof = base64.b64encode(bytes(a ^ b for a, b in zip(client_key, signature))).decode()
    return f"{without_proof},p={proof}", base64.b64encode(sign(sign(salted, "Server Key"), message)).decode()


class Connection:
    def __init__(self, host: str, port: int, user: str, password: str, database: str, ssl_context: ssllib.SSLContext | None = None,
                 timeout: float = 30, connect_timeout: float = 5) -> None:  # fmt: skip
        self._buffer = b""
        self._sock: Any = socket.create_connection((host, port), timeout=connect_timeout)
        try:
            if ssl_context:
                self._sock.sendall(struct.pack("!II", 8, SSL_REQUEST))
                if self._sock.recv(1) != b"S":
                    raise PgError("the server does not support SSL")
                self._sock = ssl_context.wrap_socket(self._sock, server_hostname=host.strip("[]"))
            params = {"user": user, "database": database, "client_encoding": "UTF8", "application_name": "deployra"}
            body = b"".join(f"{k}\0{v}\0".encode() for k, v in params.items()) + b"\0"
            self._sock.sendall(struct.pack("!II", len(body) + 8, PROTOCOL) + body)
            self._login(user, password)
            self._sock.settimeout(timeout)
        except BaseException:
            self._force_close()
            raise

    # --- wiadomości ---------------------------------------------------------------------------------

    def _read(self, size: int) -> bytes:
        parts, missing = [self._buffer], size - len(self._buffer)
        while missing > 0:
            chunk = self._sock.recv(max(65536, min(missing, 1 << 20)))
            if not chunk:
                raise PgError("the server closed the connection")
            parts.append(chunk)
            missing -= len(chunk)
        data = b"".join(parts)
        self._buffer = data[size:]
        return data[:size]

    def message(self) -> tuple[bytes, bytes]:
        while True:
            head = self._read(5)
            size = struct.unpack("!I", head[1:])[0]
            if not 4 <= size <= MAX_MESSAGE:  # to nie jest PostgreSQL
                raise PgError("unexpected reply, this is not a PostgreSQL server")
            kind, body = head[:1], self._read(size - 4)
            if kind not in b"NSAK":  # uwagi, parametry, powiadomienia i numer procesu nie są potrzebne
                return kind, body

    def send(self, kind: bytes, body: bytes = b"") -> None:
        self._sock.sendall(kind + struct.pack("!I", len(body) + 4) + body)

    @staticmethod
    def error(body: bytes) -> PgError:
        fields = {part[:1]: part[1:].decode("utf-8", "replace") for part in body.split(b"\0") if part}
        code, text = fields.get(b"C", ""), fields.get(b"M", "?")
        extra = "".join(f" {fields[key]}" for key in (b"D", b"H") if fields.get(key))
        return PgError(f"({code}) {text}{extra and '.'}{extra}", code)

    # --- logowanie -------------------------------------------------------------------------------------

    def _login(self, user: str, password: str) -> None:
        first_bare, signature = "", ""
        while True:
            kind, body = self.message()
            if kind == b"E":
                raise self.error(body)
            if kind == b"Z":
                return
            if kind != b"R":
                raise PgError("unexpected reply, this is not a PostgreSQL server")
            method = struct.unpack("!I", body[:4])[0]
            if method == 0:
                continue
            if method == 3:
                self.send(b"p", password.encode() + b"\0")
            elif method == 5:
                inner = hashlib.md5((password + user).encode()).hexdigest()
                self.send(b"p", b"md5" + hashlib.md5(inner.encode() + body[4:8]).hexdigest().encode() + b"\0")
            elif method == 10:
                if b"SCRAM-SHA-256" not in body[4:].split(b"\0"):
                    raise PgError("unsupported login method")
                first_bare = f"n=,r={secrets.token_urlsafe(18)}"
                first = f"n,,{first_bare}".encode()
                self.send(b"p", b"SCRAM-SHA-256\0" + struct.pack("!I", len(first)) + first)
            elif method == 11:
                answer = body[4:].decode()
                if not answer.startswith("r=" + first_bare.partition("r=")[2]):  # odpowiedź nie na nasze pytanie
                    raise PgError("bad login reply")
                final, signature = scram_client(password, first_bare, answer)
                self.send(b"p", final.encode())
            elif method == 12:
                if not signature or not hmac.compare_digest(body[4:].decode(), f"v={signature}"):
                    raise PgError("bad server signature")
            else:
                raise PgError("unsupported login method")

    # --- jak w PyMySQL ----------------------------------------------------------------------------------

    def cursor(self) -> Cursor:
        return Cursor(self)

    def _force_close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass

    def close(self) -> None:
        try:
            self.send(b"X")
        except OSError:
            pass
        self._force_close()


class Cursor:
    """Wyniki jednego zapytania prostego; tekst może mieć kilka instrukcji (kolejne przez `nextset`)."""

    def __init__(self, conn: Connection) -> None:
        self.conn = conn
        self.description: list[tuple[str, int]] | None = None
        self.rowcount = -1
        self._rows, self._ready = False, True  # trwa czytanie wierszy; serwer czeka na nowe zapytanie

    def execute(self, sql: str, args: tuple | None = None) -> None:
        if args is not None:
            values = iter(args)
            sql = _PLACEHOLDER.sub(lambda m: quote(next(values)) if m.group(1) == "s" else "%", sql)
        self.conn.send(b"Q", sql.replace("\0", "").encode() + b"\0")
        self._ready = False
        self._next()

    def _fail(self, body: bytes) -> None:
        error = self.conn.error(body)
        self._rows = False
        while not self._ready:
            self._ready = self.conn.message()[0] == b"Z"
        raise error

    def _next(self) -> bool:
        """Do początku następnego wyniku; False, gdy to już koniec."""
        self.description, self.rowcount = None, -1
        while not self._ready:
            kind, body = self.conn.message()
            if kind == b"T":
                self.description, self._rows = self._columns(body), True
                return True
            if kind == b"C":
                tail = body.rstrip(b"\0").rsplit(b" ", 1)[-1]
                self.rowcount = int(tail) if tail.isdigit() else 0
                return True
            if kind == b"E":
                self._fail(body)
            if kind == b"G":  # COPY … FROM STDIN: nie mamy czego wysłać
                self.conn.send(b"f", b"COPY FROM STDIN is not supported here\0")
            self._ready = kind == b"Z"
        return False

    @staticmethod
    def _columns(body: bytes) -> list[tuple[str, int]]:
        out, at = [], 2
        for _ in range(struct.unpack("!H", body[:2])[0]):
            end = body.index(b"\0", at)
            out.append((body[at:end].decode("utf-8", "replace"), struct.unpack("!I", body[end + 7 : end + 11])[0]))
            at = end + 19
        return out

    def _row(self, body: bytes) -> tuple:
        out, at = [], 2
        for _, oid in self.description or []:
            size = struct.unpack("!i", body[at : at + 4])[0]
            at += 4
            if size < 0:
                out.append(None)
                continue
            raw = body[at : at + size]
            at += size
            if oid in INTEGERS:
                out.append(int(raw))
            elif oid == BOOL:
                out.append(raw == b"t")
            elif oid == BYTEA and raw.startswith(b"\\x"):
                out.append(bytes.fromhex(raw[2:].decode()))
            else:
                out.append(raw.decode("utf-8", "replace"))
        return tuple(out)

    def fetchmany(self, size: int) -> list[tuple]:
        out: list[tuple] = []
        while self._rows and len(out) < size:
            kind, body = self.conn.message()
            if kind == b"D":
                out.append(self._row(body))
            elif kind == b"E":
                self._fail(body)
            else:  # „C”: koniec wierszy tej instrukcji
                self._rows = False
        return out

    def fetchall(self) -> list[tuple]:
        out: list[tuple] = []
        while chunk := self.fetchmany(1000):
            out += chunk
        return out

    def nextset(self) -> bool:
        while self._rows:
            self.fetchmany(1000)
        return self._next()

    def close(self) -> None:
        while not self._ready:
            self.nextset()
