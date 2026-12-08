"""Na jakich portach słucha proces w kontenerze — z /proc/net/tcp{,6} (bez netstat/ss w obrazie)."""

from __future__ import annotations

LOOPBACK = ("0100007F", "00000000000000000000000001000000")
COMMAND = ["cat", "/proc/net/tcp", "/proc/net/tcp6"]


def parse_listening(text: str) -> dict[int, bool]:
    """Porty TCP w stanie LISTEN → {port: czy słucha na wszystkich adresach (nie tylko 127.0.0.1)}."""
    out: dict[int, bool] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 4 or parts[3] != "0A" or ":" not in parts[1]:
            continue
        addr, _, port_hex = parts[1].rpartition(":")
        try:
            port = int(port_hex, 16)
        except ValueError:
            continue
        out[port] = out.get(port, False) or addr not in LOOPBACK
    return out
