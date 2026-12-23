"""Mały klient MongoDB dla przeglądarki baz: BSON, wiadomości OP_MSG (serwery od 3.6), logowanie SCRAM i SSL.

Łączy się tylko z podanym adresem i nie szuka reszty klastra, więc nie da się go wysłać pod inny serwer. Kursory czyta
porcjami, żeby duża kolekcja nie trafiała w całości do pamięci.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import itertools
import os
import re
import secrets
import socket
import ssl as ssllib
import struct
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from .pgwire import scram_client

OP_MSG = 2013
MAX_MESSAGE = 48_000_000 + 65536  # tyle przyjmuje i wysyła serwer
MAX_DEPTH = 100
UTC = dt.timezone.utc
EPOCH = dt.datetime(1970, 1, 1, tzinfo=UTC)
AUTH_FAILED = 18
NO_COMMAND = 59


class MongoError(Exception):
    def __init__(self, message: str, code: int = 0) -> None:
        super().__init__(message)
        self.code = code


# --- typy, których nie ma w Pythonie ----------------------------------------------------------------


@dataclass(frozen=True)
class ObjectId:
    hex: str

    @classmethod
    def new(cls) -> ObjectId:
        return cls(struct.pack(">I", int(time.time()) & 0xFFFFFFFF).hex() + os.urandom(8).hex())


@dataclass(frozen=True)
class Int64:
    value: int


@dataclass(frozen=True)
class Regex:
    pattern: str
    options: str = ""


@dataclass(frozen=True)
class Timestamp:
    time: int
    inc: int


@dataclass(frozen=True)
class Code:
    code: str


@dataclass(frozen=True)
class Edge:
    """MinKey i MaxKey."""

    name: str


MIN_KEY, MAX_KEY = Edge("MinKey"), Edge("MaxKey")


# --- BSON --------------------------------------------------------------------------------------------


def _cstring(text: str) -> bytes:
    raw = text.encode()
    if b"\0" in raw:
        raise MongoError("a field name cannot contain a null character")
    return raw + b"\0"


def _decimal_bytes(value: Decimal) -> bytes:
    sign, digits, exponent = value.as_tuple()
    if not isinstance(exponent, int):
        high = 0x7800 if exponent == "F" else 0x7C00
        return struct.pack("<QQ", 0, (high | sign << 15) << 48)
    number = int("".join(map(str, digits)) or "0")
    while exponent < -6176 and number and number % 10 == 0:
        number, exponent = number // 10, exponent + 1
    if len(str(number)) > 34 or not -6176 <= exponent <= 6111:
        raise MongoError(f"the number {value} does not fit in Decimal128")
    bits = sign << 127 | (exponent + 6176) << 113 | number
    return struct.pack("<QQ", bits & 0xFFFFFFFFFFFFFFFF, bits >> 64)


def _decimal(raw: bytes) -> Decimal:
    low, high = struct.unpack("<QQ", raw)
    sign, kind = high >> 63, high >> 58 & 0x1F
    if kind >= 0x1E:
        return Decimal("NaN") if kind == 0x1F else Decimal("-Infinity" if sign else "Infinity")
    if kind >= 0x18:  # taki zapis przekracza 34 cyfry, a wtedy wartością jest zero
        return Decimal((sign, (0,), (high >> 47 & 0x3FFF) - 6176))
    number = (high & 0x1FFFFFFFFFFFF) << 64 | low
    return Decimal((sign, tuple(map(int, str(number))), (high >> 49 & 0x3FFF) - 6176))


def _element(name: bytes, value: Any, depth: int) -> bytes:
    if isinstance(value, bool):
        return b"\x08" + name + (b"\1" if value else b"\0")
    if value is None:
        return b"\x0a" + name
    if isinstance(value, int):
        if -(2**31) <= value < 2**31:
            return b"\x10" + name + struct.pack("<i", value)
        value = Int64(value)
    if isinstance(value, Int64):
        if not -(2**63) <= value.value < 2**63:
            raise MongoError(f"the number {value.value} is too large")
        return b"\x12" + name + struct.pack("<q", value.value)
    if isinstance(value, float):
        return b"\x01" + name + struct.pack("<d", value)
    if isinstance(value, str):
        raw = value.encode("utf-8", "replace") + b"\0"
        return b"\x02" + name + struct.pack("<i", len(raw)) + raw
    if isinstance(value, dict):
        return b"\x03" + name + encode(value, depth + 1)
    if isinstance(value, (list, tuple)):
        return b"\x04" + name + encode({str(i): item for i, item in enumerate(value)}, depth + 1)
    if isinstance(value, (bytes, bytearray)):
        return b"\x05" + name + struct.pack("<iB", len(value), 0) + bytes(value)
    if isinstance(value, uuid.UUID):
        return b"\x05" + name + struct.pack("<iB", 16, 4) + value.bytes
    if isinstance(value, ObjectId):
        return b"\x07" + name + bytes.fromhex(value.hex)
    if isinstance(value, dt.datetime):
        moment = value if value.tzinfo else value.replace(tzinfo=UTC)
        return b"\x09" + name + struct.pack("<q", (moment - EPOCH) // dt.timedelta(milliseconds=1))
    if isinstance(value, Regex):
        return b"\x0b" + name + _cstring(value.pattern) + _cstring("".join(sorted(value.options)))
    if isinstance(value, Code):
        return b"\x0d" + name + _element(b"", value.code, depth)[1:]
    if isinstance(value, Timestamp):
        return b"\x11" + name + struct.pack("<II", value.inc, value.time)
    if isinstance(value, Decimal):
        return b"\x13" + name + _decimal_bytes(value)
    if isinstance(value, Edge):
        return (b"\xff" if value is MIN_KEY else b"\x7f") + name
    raise MongoError(f"unsupported value: {type(value).__name__}")


def encode(document: dict[str, Any], depth: int = 0) -> bytes:
    if depth > MAX_DEPTH:
        raise MongoError("the document is nested too deeply")
    body = b"".join(_element(_cstring(str(key)), value, depth) for key, value in document.items())
    return struct.pack("<i", len(body) + 5) + body + b"\0"


def _date(raw: bytes) -> Any:
    millis = struct.unpack("<q", raw)[0]
    try:
        return EPOCH + dt.timedelta(milliseconds=millis)
    except OverflowError:  # data spoza lat 1–9999
        return Int64(millis)


def _text(data: bytes, at: int) -> tuple[str, int]:
    size = struct.unpack_from("<i", data, at)[0]
    return data[at + 4 : at + 3 + size].decode("utf-8", "replace"), at + 4 + size


def decode(data: bytes, at: int = 0) -> dict[str, Any]:
    end = at + struct.unpack_from("<i", data, at)[0] - 1
    if end >= len(data) or end < at + 4:
        raise MongoError("damaged reply")
    out: dict[str, Any] = {}
    at += 4
    while at < end:
        kind, stop = data[at], data.index(b"\0", at + 1)
        name, at = data[at + 1 : stop].decode("utf-8", "replace"), stop + 1
        if kind == 0x01:
            value, at = struct.unpack_from("<d", data, at)[0], at + 8
        elif kind in (0x02, 0x0E):
            value, at = _text(data, at)
        elif kind in (0x03, 0x04):
            size = struct.unpack_from("<i", data, at)[0]
            value = decode(data, at)
            value, at = list(value.values()) if kind == 0x04 else value, at + size
        elif kind == 0x05:
            size, subtype = struct.unpack_from("<iB", data, at)
            raw, at = data[at + 5 : at + 5 + size], at + 5 + size
            value = uuid.UUID(bytes=raw) if subtype == 4 and size == 16 else raw
        elif kind in (0x06, 0x0A):
            value = None
        elif kind == 0x07:
            value, at = ObjectId(data[at : at + 12].hex()), at + 12
        elif kind == 0x08:
            value, at = data[at] == 1, at + 1
        elif kind == 0x09:
            value, at = _date(data[at : at + 8]), at + 8
        elif kind == 0x0B:
            middle = data.index(b"\0", at)
            stop = data.index(b"\0", middle + 1)
            value, at = Regex(data[at:middle].decode("utf-8", "replace"), data[middle + 1 : stop].decode("utf-8", "replace")), stop + 1
        elif kind == 0x0C:  # dawny DBPointer: zostaje sam identyfikator
            _, at = _text(data, at)
            value, at = ObjectId(data[at : at + 12].hex()), at + 12
        elif kind == 0x0D:
            text, at = _text(data, at)
            value = Code(text)
        elif kind == 0x0F:  # kod ze zmiennymi
            size = struct.unpack_from("<i", data, at)[0]
            value, at = Code(_text(data, at + 4)[0]), at + size
        elif kind == 0x10:
            value, at = struct.unpack_from("<i", data, at)[0], at + 4
        elif kind == 0x11:
            inc, seconds = struct.unpack_from("<II", data, at)
            value, at = Timestamp(seconds, inc), at + 8
        elif kind == 0x12:
            value, at = struct.unpack_from("<q", data, at)[0], at + 8
        elif kind == 0x13:
            value, at = _decimal(data[at : at + 16]), at + 16
        elif kind in (0x7F, 0xFF):
            value = MAX_KEY if kind == 0x7F else MIN_KEY
        else:
            raise MongoError(f"unknown value type 0x{kind:02x}")
        out[name] = value
    return out


# --- połączenie ----------------------------------------------------------------------------------------


class Connection:
    def __init__(self, host: str, port: int, user: str = "", password: str = "", sources: tuple[str, ...] = ("admin",),
                 ssl_context: ssllib.SSLContext | None = None, timeout: float = 30, connect_timeout: float = 5) -> None:  # fmt: skip
        """`sources`: bazy, w których może być zapisane konto, w kolejności prób."""
        self._ids, self._size = itertools.count(1), 0
        self._extra: dict[str, Any] = {}
        self.timeout = timeout
        self._sock: Any = socket.create_connection((host, port), timeout=connect_timeout)
        try:
            if ssl_context:
                self._sock = ssl_context.wrap_socket(self._sock, server_hostname=host.strip("[]"))
            for index, source in enumerate(sources):
                try:
                    self._login(user, password, source)
                    break
                except MongoError as exc:
                    if exc.code != AUTH_FAILED or index == len(sources) - 1:
                        raise
            self._sock.settimeout(timeout)
        except BaseException:
            self.close()
            raise

    def _read(self, size: int) -> bytes:
        parts, missing = [], size
        while missing > 0:
            chunk = self._sock.recv(min(missing, 1 << 20))
            if not chunk:
                raise MongoError("the server closed the connection")
            parts.append(chunk)
            missing -= len(chunk)
        return b"".join(parts)

    def _exchange(self, document: dict[str, Any]) -> dict[str, Any]:
        body = struct.pack("<IB", 0, 0) + encode(document)
        if len(body) > MAX_MESSAGE - 16:
            raise MongoError("the command is too large")
        self._sock.sendall(struct.pack("<iiii", len(body) + 16, next(self._ids), 0, OP_MSG) + body)
        size, _, _, opcode = struct.unpack("<iiii", self._read(16))
        if opcode != OP_MSG or not 26 <= size <= MAX_MESSAGE:
            raise MongoError("unexpected reply, this is not a MongoDB 3.6 or newer server")
        reply, self._size = self._read(size - 16), size
        if reply[4] != 0:
            raise MongoError("damaged reply")
        try:
            return decode(reply, 5)
        except (struct.error, ValueError, IndexError) as exc:
            raise MongoError("damaged reply") from exc

    def command(self, db: str, document: dict[str, Any]) -> dict[str, Any]:
        """Polecenie bazy; błąd serwera albo zapisu jako MongoError."""
        reply = self._exchange({**document, **self._extra, "$db": db})
        if not reply.get("ok"):
            raise _error(reply)
        for problem in [*(reply.get("writeErrors") or []), *([reply["writeConcernError"]] if reply.get("writeConcernError") else [])]:
            raise _error(problem)
        return reply

    def documents(self, db: str, document: dict[str, Any], limit: int, max_bytes: int = 32 * 1024**2) -> Iterator[dict[str, Any]]:
        """Najwyżej `limit` dokumentów z polecenia zwracającego kursor; niedoczytany kursor jest zamykany."""
        cursor = self.command(db, document).get("cursor") or {}
        batch, number, namespace = cursor.get("firstBatch") or [], cursor.get("id") or 0, str(cursor.get("ns") or "")
        name, used = namespace.partition(".")[2], 0
        try:
            while True:
                used += self._size
                for item in batch:
                    if limit <= 0:
                        return
                    limit -= 1
                    yield item
                if not number or used > max_bytes:
                    return
                reply = self.command(db, {"getMore": Int64(number), "collection": name, "batchSize": min(max(limit, 1), 1000)}).get("cursor") or {}
                batch, number = reply.get("nextBatch") or [], reply.get("id") or 0
        finally:
            if number:
                try:
                    self.command(db, {"killCursors": name, "cursors": [Int64(number)]})
                except (MongoError, OSError):
                    pass

    # --- logowanie (SCRAM-SHA-256, a na starszych kontach SCRAM-SHA-1) ---------------------------------

    def _login(self, user: str, password: str, source: str) -> None:
        hello: dict[str, Any] = {"saslSupportedMechs": f"{source}.{user}"} if user else {}
        try:
            known = self.command("admin", {"hello": 1, **hello})
        except MongoError as exc:
            if exc.code != NO_COMMAND:
                raise
            known = self.command("admin", {"isMaster": 1, **hello})  # przed 4.4.2
        if known.get("setName"):  # replika: zapasowy serwer odpowiada na odczyty dopiero z taką zgodą
            self._extra = {"$readPreference": {"mode": "primaryPreferred"}}
        if not user:
            return
        mechanisms = known.get("saslSupportedMechs")  # brak pola: serwer sprzed 4.0 albo nie ma takiego konta
        modern = "SCRAM-SHA-256" in mechanisms if mechanisms else known.get("maxWireVersion", 0) >= 7
        if not modern:
            password = hashlib.md5(f"{user}:mongo:{password}".encode()).hexdigest()
        first_bare = f"n={user.replace('=', '=3D').replace(',', '=2C')},r={secrets.token_urlsafe(24)}"
        reply = self.command(source, {"saslStart": 1, "mechanism": "SCRAM-SHA-256" if modern else "SCRAM-SHA-1", "payload": f"n,,{first_bare}".encode(),
                                      "autoAuthorize": 1, "options": {"skipEmptyExchange": True}})  # fmt: skip
        answer = bytes(reply.get("payload") or b"").decode("utf-8", "replace")
        if not answer.startswith("r=" + first_bare.partition(",r=")[2]):  # odpowiedź nie na nasze pytanie
            raise MongoError("bad login reply")
        final, signature = scram_client(password, first_bare, answer, "sha256" if modern else "sha1")
        reply = self.command(source, {"saslContinue": 1, "conversationId": reply.get("conversationId"), "payload": final.encode()})
        fields = dict(re.findall(r"(\w)=([^,]*)", bytes(reply.get("payload") or b"").decode("utf-8", "replace")))
        if not hmac.compare_digest(fields.get("v", ""), signature):
            raise MongoError("bad server signature")
        if not reply.get("done"):
            self.command(source, {"saslContinue": 1, "conversationId": reply.get("conversationId"), "payload": b""})

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass


def _error(reply: dict[str, Any]) -> MongoError:
    code = reply.get("code")
    code = int(code) if isinstance(code, (int, float)) else 0
    text = reply.get("errmsg") or reply.get("codeName") or "?"
    return MongoError(f"({code}) {text}" if code else str(text), code)
