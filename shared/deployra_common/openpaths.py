"""Wzorce adresów na listach dostępu: które strony są otwarte bez logowania i do czego uprawnia klucz.

`/public/link` to dokładnie ten adres, `/public/*` wszystko pod nim. Gdzie indziej `*` zastępuje znaki w obrębie jednego
członu (`/video/*/podglad`, `/video/*.mp4`), a `**` także przez ukośniki (`/**/*.css`).

Wzorzec porównujemy z surowym adresem żądania, bo taki dostaje aplikacja. Adres, który aplikacja mogłaby odczytać inaczej niż
bramka (`/public/../admin`, `%2e%2e`, `//`, `;`), nie pasuje do niczego, czyli wymaga logowania. Te same wyrażenia czyta
nginx (PCRE) na bramce i Python w panelu.
"""

from __future__ import annotations

import re
from urllib.parse import quote, unquote, urlsplit

from .i18n import tr

LIMIT = 100
# kropki jako człon, podwójny ukośnik, `\`, `;` i `#`, a z zakodowanych: `%`, `.`, `/`, `\`, `;`, `#`, `?` i znaki sterujące
UNSAFE = r"[^?]*(?://|/\.\.?(?:[/?]|$)|[\\;#]|%(?:2[35EFef]|5[Cc]|3[BFbf]|[01][0-9A-Fa-f]|7[Ff]))"
_BAD = re.compile("^" + UNSAFE)
_ALLOWED = re.compile(r"/[\w.~!$&'()+,=:@ */-]*")  # \w także z polskimi literami


def check(pattern: str) -> str:
    """Poprawny wzorzec albo ValueError. Cały adres strony skracamy do ścieżki."""
    text = pattern.strip()
    if re.match(r"^https?://", text, re.IGNORECASE):
        text = urlsplit(text).path or "/"
    text = unquote(text.partition("?")[0])
    if not _ALLOWED.fullmatch(text) or len(text) > 300 or _BAD.match(quote(text, safe="/*")):
        raise ValueError(tr("srv.openpaths.bad", path=pattern.strip()[:100]))
    if "*" in text and not text.strip("/*"):
        raise ValueError(tr("srv.openpaths.everything", path=text))
    return text


def parse(text: str) -> list[str]:
    """Pole formularza: jeden wzorzec w linii, `#` zaczyna komentarz."""
    lines = [line.strip() for line in text.splitlines()]
    out = list(dict.fromkeys(check(line) for line in lines if line and not line.startswith("#")))
    if len(out) > LIMIT:
        raise ValueError(tr("srv.openpaths.too_many", limit=LIMIT))
    return out


def regex(pattern: str) -> str:
    """Wyrażenie dla ścieżki z żądania (bez `^`). Znaki spoza ASCII są w nim zakodowane tak, jak wysyła je przeglądarka."""
    below = pattern.endswith("/*")
    parts = re.split(r"(\*\*+|\*)", pattern[:-1] if below else pattern)
    body = "".join("[^?]*" if p.startswith("**") else "[^/?]*" if p == "*" else re.escape(quote(p, safe="/~!$&'()+,=:@")) for p in parts)
    return body + ("[^?]*" if below else "") + r"(?:\?|$)"


def matches(patterns: list[str], uri: str) -> bool:
    """Czy surowy adres żądania pasuje do któregoś wzorca."""
    return uri.startswith("/") and not _BAD.match(uri) and any(re.match(regex(p), uri) for p in patterns)
