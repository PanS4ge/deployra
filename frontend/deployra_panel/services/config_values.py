"""Pojedyncze wartości w plikach konfiguracji (JSON, YAML, TOML, .env, INI) — odczyt i podmiana w miejscu.

Podmieniamy tylko fragment tekstu z daną wartością, więc komentarze, kolejność i wcięcia zostają nietknięte. Każda zmiana
jest sprawdzana: plik po zmianie musi się wczytać, a zmienić może się wyłącznie ta jedna wartość.
"""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
import tomllib
from dataclasses import dataclass
from typing import Any

import yaml

from ..i18n import t

MAX_FIELDS = 2000
SECRET = re.compile(r"pass(word|wd|phrase)?|secret|token|api[_-]?key|private|credential", re.I)
NUMBER = re.compile(r"-?(0|[1-9]\d*)(\.\d+)?([eE][+-]?\d+)?")


@dataclass(frozen=True)
class Field:
    path: tuple[str | int, ...]
    value: str  # tak, jak pokazujemy w formularzu
    kind: str  # text | number | bool | null
    start: int
    end: int
    style: str = ""  # zapis w pliku: cudzysłów, plain…

    @property
    def id(self) -> str:
        return field_id(self.path)

    @property
    def label(self) -> str:
        return label(self.path)

    @property
    def secret(self) -> bool:
        return self.kind == "text" and bool(SECRET.search(str(next((p for p in reversed(self.path) if isinstance(p, str)), ""))))


def field_id(path: Any) -> str:
    return hashlib.sha256(json.dumps(list(path), ensure_ascii=False).encode()).hexdigest()[:16]


def label(path: Any) -> str:
    out = ""
    for part in path:
        out += f"[{part}]" if isinstance(part, int) else (f".{part}" if out else str(part))
    return out


def format_of(path: str) -> str | None:
    name = posixpath.basename(path).lower()
    ext = name.rpartition(".")[2] if "." in name else ""
    if ext in ("json", "jsonc", "json5", "webmanifest"):
        return "json"
    if ext in ("yml", "yaml"):
        return "yaml"
    if ext == "toml":
        return "toml"
    if name == ".env" or name.startswith(".env.") or ext == "env":
        return "env"
    if ext in ("ini", "cfg", "conf", "cnf", "cf", "properties"):
        return "ini"
    return None


def fields(text: str, fmt: str) -> list[Field]:
    """Wartości z pliku (bez list i obiektów jako całości). ValueError — pliku nie da się wczytać."""
    reader = {"json": _json, "yaml": _yaml, "toml": _toml, "env": _env, "ini": _ini}[fmt]
    return _unique(reader(text))[:MAX_FIELDS]


def replace(text: str, fmt: str, fid: str, value: str) -> str:
    """Tekst pliku ze zmienioną jedną wartością."""
    before = fields(text, fmt)
    field = next((f for f in before if f.id == fid), None)
    if not field:
        raise ValueError(t("cfg.err_gone"))
    value = value.replace("\r\n", "\n")
    if "\n" in value:
        raise ValueError(t("cfg.err_multiline"))
    if field.kind == "number" and not NUMBER.fullmatch(value.strip()):
        raise ValueError(t("cfg.err_number", key=field.label))
    if field.kind == "bool" and value not in ("true", "false"):
        raise ValueError(t("cfg.err_bool", key=field.label))
    if field.kind in ("number", "bool"):
        value = value.strip()
    for raw in _written(field, fmt, value):
        out = text[:field.start] + raw + text[field.end:]
        try:
            after = fields(out, fmt)
        except ValueError:
            continue
        if _only_changed(before, after, fid, value, field.kind):
            return out
    raise ValueError(t("cfg.err_value", key=field.label))


def _only_changed(before: list[Field], after: list[Field], fid: str, value: str, kind: str) -> bool:
    old, new = {f.id: f for f in before}, {f.id: f for f in after}
    if old.keys() != new.keys() or new[fid].value != value or (kind != "null" and new[fid].kind != kind):
        return False
    return all(new[k].value == f.value and new[k].kind == f.kind for k, f in old.items() if k != fid)


def _written(field: Field, fmt: str, value: str) -> list[str]:
    """Możliwe zapisy wartości w pliku, od najbliższego dotychczasowemu."""
    quoted = json.dumps(value, ensure_ascii=False)
    if field.kind == "bool":
        return [_bool_like(field.style, value == "true")]
    if field.kind == "number":
        return [value]
    if field.kind == "null" and fmt in ("json", "yaml"):
        plain = [value] if value in ("true", "false", "null") or NUMBER.fullmatch(value) else []
        return [(" " if fmt == "yaml" and field.start == field.end else "") + x for x in [*plain, quoted]]
    if fmt in ("json", "toml"):
        return ([f"'{value}'"] if fmt == "toml" and field.style == "'" else []) + [quoted]
    if fmt == "yaml":
        single = "'" + value.replace("'", "''") + "'"
        return {"'": [single, quoted], '"': [quoted]}.get(field.style, [value, quoted])
    escaped = '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"' if fmt == "env" else f'"{value}"'
    return {'"': [f'"{value}"', escaped], "'": [f"'{value}'", f'"{value}"', escaped]}.get(field.style, [value, f'"{value}"', f"'{value}'", escaped])


def _bool_like(old: str, value: bool) -> str:
    pairs = {"yes": "no", "on": "off", "true": "false"}
    low = old.lower()
    yes = next((y for y, n in pairs.items() if low in (y, n)), "true")
    word = yes if value else pairs[yes]
    return word.upper() if old.isupper() else (word.capitalize() if old[:1].isupper() else word)


def _unique(items: list[Field]) -> list[Field]:
    seen: dict[tuple, int] = {}
    out = []
    for f in items:
        count = seen[f.path] = seen.get(f.path, 0) + 1
        out.append(f if count == 1 else Field((*f.path, f"#{count}"), f.value, f.kind, f.start, f.end, f.style))
    return out


# --- JSON (także z komentarzami // i /* */) --------------------------------------------------------

_JSON_SKIP = re.compile(r"(?:[\s﻿]+|//[^\n]*|/\*.*?\*/)*", re.S)
_JSON_WORD = re.compile(r"-?[0-9][0-9.eE+-]*|true|false|null")


def _json(text: str) -> list[Field]:
    out: list[Field] = []
    decoder = json.JSONDecoder()

    def skip(i: int) -> int:
        return _JSON_SKIP.match(text, i).end()

    def fail(i: int) -> ValueError:
        return ValueError(t("cfg.err_parse", line=text.count("\n", 0, min(i, len(text))) + 1))

    def string(i: int) -> tuple[str, int]:
        if text[i:i + 1] != '"':
            raise fail(i)
        try:
            return decoder.raw_decode(text, i)
        except json.JSONDecodeError:
            raise fail(i) from None

    def value(i: int, path: tuple) -> int:
        if len(path) > 60:
            raise fail(i)
        char = text[i:i + 1]
        if char == "{":
            i = skip(i + 1)
            while text[i:i + 1] != "}":
                key, i = string(i)
                i = skip(i)
                if text[i:i + 1] != ":":
                    raise fail(i)
                i = after(value(skip(i + 1), (*path, key)), "}")
            return i + 1
        if char == "[":
            i, n = skip(i + 1), 0
            while text[i:i + 1] != "]":
                i = after(value(i, (*path, n)), "]")
                n += 1
            return i + 1
        if char == '"':
            content, end = string(i)
            out.append(Field(path, content, "text", i, end, '"'))
            return end
        match = _JSON_WORD.match(text, i)
        if not match:
            raise fail(i)
        raw = match[0]
        kind = "bool" if raw in ("true", "false") else "null" if raw == "null" else "number"
        if kind == "number" and not NUMBER.fullmatch(raw):
            raise fail(i)
        out.append(Field(path, "" if kind == "null" else raw, kind, i, match.end(), raw))
        return match.end()

    def after(i: int, closing: str) -> int:
        i = skip(i)
        if text[i:i + 1] == ",":
            return skip(i + 1)
        if text[i:i + 1] != closing:
            raise fail(i)
        return i

    if skip(value(skip(0), ())) != len(text):
        raise fail(len(text))
    return out


# --- YAML ------------------------------------------------------------------------------------------


def _yaml(text: str) -> list[Field]:
    shift = 1 if text.startswith("﻿") else 0
    body, out = text[shift:], []
    loader = yaml.SafeLoader(body)
    spans: set[tuple[int, int]] = set()

    def walk(node: Any, path: tuple) -> None:
        if len(path) > 60 or len(out) > MAX_FIELDS:
            return
        if isinstance(node, yaml.MappingNode):
            for key, val in node.value:
                if isinstance(key, yaml.ScalarNode) and key.tag != "tag:yaml.org,2002:merge":
                    walk(val, (*path, key.value))
        elif isinstance(node, yaml.SequenceNode):
            for n, val in enumerate(node.value):
                walk(val, (*path, n))
        elif isinstance(node, yaml.ScalarNode) and node.style not in ("|", ">"):
            start, end = node.start_mark.index, node.end_mark.index
            if (start, end) in spans and start != end or "\n" in body[start:end]:  # alias (*x) wskazuje na to samo miejsce
                return
            spans.add((start, end))
            raw = body[start:end]
            kind = {"int": "number", "float": "number", "bool": "bool", "null": "null"}.get(node.tag.rpartition(":")[2], "text")
            shown = node.value
            if kind == "number" and not NUMBER.fullmatch(raw):
                kind = "text"  # 0755, 1_000, .inf — pokazujemy dosłownie
            elif kind == "bool":
                shown = "true" if raw.lower() in ("true", "yes", "on") else "false"
            elif kind == "null":
                shown = ""
            out.append(Field(path, shown, kind, start + shift, end + shift, node.style or raw if kind == "bool" else node.style or ""))

    try:
        docs = []
        while loader.check_node():
            docs.append(loader.get_node())
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        raise ValueError(t("cfg.err_parse", line=mark.line + 1 if mark else 1)) from None
    finally:
        loader.dispose()
    for n, doc in enumerate(docs):
        walk(doc, (n,) if len(docs) > 1 else ())
    return out


# --- pliki wierszowe: .env, INI, TOML --------------------------------------------------------------

_LINE = re.compile(r"(?P<pre>[ \t]*(?:export[ \t]+)?)(?P<key>[A-Za-z0-9_][\w.\-/ ]*?)(?P<sep>[ \t]*[=:][ \t]*)(?P<val>.*)")
_SECTION = re.compile(r"[ \t]*\[(.+)\][ \t]*(?:[#;].*)?")


def _lines(text: str):
    pos = 0
    for line in text.splitlines(keepends=True):
        yield pos, line.rstrip("\r\n")
        pos += len(line)


def _line_value(raw: str, offset: int, comment: str) -> tuple[str, int, int, str]:
    """(wartość, początek, koniec, cudzysłów) — z cudzysłowami w zakresie, bez komentarza na końcu wiersza."""
    quote = raw[:1]
    if quote in ('"', "'"):
        match = re.match(r'"((?:[^"\\]|\\.)*)"' if quote == '"' else r"'([^']*)'", raw)
        if match:
            inner = re.sub(r'\\(["\\])', r"\1", match[1]) if quote == '"' else match[1]
            return inner, offset, offset + match.end(), quote
    cut = re.search(comment, raw) if comment else None
    plain = (raw[:cut.start()] if cut else raw).rstrip()
    return plain, offset, offset + len(plain), ""


def _pairs(text: str, comment: str, sections: bool) -> list[Field]:
    out, section = [], ()
    for pos, line in _lines(text):
        if line.lstrip()[:1] in ("#", ";", "!", "/", ""):
            continue
        if sections and (head := _SECTION.fullmatch(line)):
            section = (head[1].strip(),)
            continue
        match = _LINE.fullmatch(line)
        if not match:
            continue
        value, start, end, quote = _line_value(match["val"], pos + match.start("val"), comment)
        kind = "bool" if sections and not quote and value.lower() in ("true", "false") else "text"
        out.append(Field((*section, match["key"]), value.lower() if kind == "bool" else value, kind, start, end, value if kind == "bool" else quote))
    return out


def _env(text: str) -> list[Field]:
    return _pairs(text, r"(?:^|\s)#", False)


def _ini(text: str) -> list[Field]:
    return _pairs(text, r"\s[#;]", True)


def _toml(text: str) -> list[Field]:
    try:
        tomllib.loads(text.lstrip("﻿"))
    except tomllib.TOMLDecodeError as exc:
        line = re.search(r"line (\d+)", str(exc))
        raise ValueError(t("cfg.err_parse", line=line[1] if line else "?")) from None
    out: list[Field] = []
    section: tuple = ()
    arrays: dict[str, int] = {}
    closing = None  # wielowierszowy napis
    for pos, line in _lines(text):
        if closing:
            closing = None if closing in line else closing
            continue
        if head := re.fullmatch(r"\s*\[\[(.+)\]\]\s*(?:#.*)?", line):
            name = head[1].strip()
            arrays[name] = arrays.get(name, -1) + 1
            section = (name, arrays[name])
            continue
        if head := _SECTION.fullmatch(line):
            section = (head[1].strip(),)
            continue
        match = re.fullmatch(r"\s*(?P<key>[\w.\-]+|\"[^\"]+\"|'[^']+')\s*=\s*(?P<val>.*)", line)
        if not match:
            continue
        raw, offset = match["val"], pos + match.start("val")
        triple = next((q for q in ('"""', "'''") if raw.startswith(q)), None)
        if triple:
            closing = triple if triple not in raw[3:] else None
            continue
        if raw[:1] in ("[", "{"):
            continue
        _, start, end, quote = _line_value(raw, offset, r"\s*#")
        try:
            parsed = tomllib.loads("x = " + text[start:end])["x"]
        except tomllib.TOMLDecodeError:
            continue
        token = text[start:end]
        if isinstance(parsed, bool):
            item = (token, "bool", token)
        elif isinstance(parsed, (int, float)) and NUMBER.fullmatch(token):
            item = (token, "number", token)
        elif isinstance(parsed, str):
            item = (parsed, "text", quote)
        else:
            continue
        if "\n" not in item[0]:
            out.append(Field((*section, match["key"].strip("\"'")), item[0], item[1], start, end, item[2]))
    return out
