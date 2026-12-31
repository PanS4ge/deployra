"""Notatki pluginu. Leżą w jego ustawieniach w bazie panelu, więc obejmuje je kopia panelu."""

from __future__ import annotations

import secrets
import threading
import time
from datetime import date
from typing import Any

LIMIT = 500
MAX_TEXT = 2000


class Store:
    def __init__(self, api: Any) -> None:
        self._api = api
        self._lock = threading.Lock()  # trasy, zdarzenia i praca w tle działają w różnych wątkach

    def all(self) -> list[dict[str, Any]]:
        """Najpierw te z terminem, od najbliższego, potem pozostałe od najnowszej."""
        notes = self._api.setting("items", [])
        return sorted(notes, key=lambda n: (n["due"] is None, n["due"] or "", -n["at"]))

    def add(self, text: Any, due: Any = None, app: dict[str, Any] | None = None, author: str = "") -> dict[str, Any]:
        text = str(text or "").strip()
        if not text or len(text) > MAX_TEXT:
            raise ValueError(self._api.t("bad_text", max=MAX_TEXT))
        try:
            due = date.fromisoformat(str(due)).isoformat() if due else None
        except ValueError:
            raise ValueError(self._api.t("bad_date")) from None
        note = {"id": secrets.token_hex(6), "text": text, "due": due, "at": time.time(), "author": author, "reminded": False,
                "app_id": app["id"] if app else None, "app": app["name"] if app else ""}  # fmt: skip
        with self._lock:
            notes = self._api.setting("items", [])
            if len(notes) >= LIMIT:
                raise ValueError(self._api.t("full", max=LIMIT))
            self._api.set_setting("items", [*notes, note])
        return note

    def delete(self, keep: Any) -> None:
        """Usuwa notatki, dla których `keep(notatka)` jest fałszem."""
        with self._lock:
            self._api.set_setting("items", [n for n in self._api.setting("items", []) if keep(n)])

    def coming(self, days: int) -> list[dict[str, Any]]:
        """Notatki z terminem za najwyżej `days` dni, także zaległe."""
        today = date.today()
        return [{**n, "left": left} for n in self.all() if n["due"] and (left := (date.fromisoformat(n["due"]) - today).days) <= days]

    def reminded(self, ids: set[str]) -> None:
        with self._lock:
            self._api.set_setting("items", [{**n, "reminded": n["reminded"] or n["id"] in ids} for n in self._api.setting("items", [])])
