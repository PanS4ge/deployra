"""Czego serwer węzła nie potrafi (limity RAM, CPU, liczby procesów) i na co przy nim uważać.

Sprawdza to sam węzeł i wysyła w opisie (`info.limits`), bez listy dostawców. Starszy węzeł tego pola nie ma, a wtedy
niczego nie pokazujemy. Limity z ustawień aplikacji zostają w bazie: po przeniesieniu na serwer, który je obsługuje, działają.
"""

from __future__ import annotations

from typing import Any

from ..i18n import t

SHOWN = ("memory", "cpu", "pids")
NOTES = ("rootless", "vfs", "arm", "openvz")


def _data(node: dict[str, Any] | None) -> dict[str, Any]:
    data = ((node or {}).get("info") or {}).get("limits")
    return data if isinstance(data, dict) else {}


def missing(node: dict[str, Any] | None) -> list[str]:
    absent = _data(node).get("missing") or []
    return [key for key in SHOWN if key in absent]


def lacks_memory(node: dict[str, Any] | None) -> bool:
    return "memory" in missing(node)


def names(node: dict[str, Any] | None, only: tuple[str, ...] = SHOWN) -> str:
    """„RAM, CPU” — pusty tekst, gdy wszystkie limity działają."""
    return ", ".join(t(f"nolimit.kind.{key}") for key in missing(node) if key in only)


def notes(node: dict[str, Any] | None) -> list[str]:
    return [t(f"nolimit.note.{key}") for key in NOTES if key in (_data(node).get("notes") or [])]


def ignored(node: dict[str, Any] | None, memory_mb: Any, cpus: Any) -> str:
    """Które z ustawionych limitów aplikacji na tym węźle nie działają."""
    return names(node, tuple(key for key, value in (("memory", memory_mb), ("cpu", cpus)) if value))
