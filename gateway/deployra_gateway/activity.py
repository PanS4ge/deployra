"""Ostatni ruch na domenach i wejścia na uśpione aplikacje (usypianie w panelu: `services/sleep.py`).

Oba biorą się z tych samych logów nginx co statystyki. Panel pyta o ostatni ruch (`/api/activity`), a o wejściach
na uśpione strony dowiaduje się od razu, bo `/api/wake` czeka z odpowiedzią, aż ktoś wejdzie. Dzięki temu bramka nie
musi umieć połączyć się z panelem.
"""

from __future__ import annotations

import asyncio
import re
import threading
import time
from collections.abc import Iterable
from typing import Any

from .ipwatch import PROBES

WAKE_PATH = "/__deployra/wake"  # woła go strona budzenia; nginx odpowiada 204 dopiero po sprawdzeniu listy dostępu
# roboty nie budzą aplikacji i nie trzymają jej na nogach; biblioteki HTTP (curl, okhttp, python) to często zwykli klienci API
CRAWLERS = re.compile(
    r"bot|crawl|spider|slurp|monitor|uptime|deployra|headless|lighthouse|facebookexternalhit|preview|feedfetcher|nmap|masscan|zgrab|censys|scan",
    re.IGNORECASE,
)
MAX_DOMAINS = 5000


def covers(names: Iterable[str], host: str) -> str | None:
    """Domena z listy, do której należy host (także `*.example.com`)."""
    wild = "*." + host.partition(".")[2]
    return next((name for name in names if name in (host, wild)), None)


class Activity:
    def __init__(self) -> None:
        self.started = time.time()  # wcześniejszego ruchu nie znamy, więc panel nie uśpi niczego zaraz po restarcie bramki
        self._lock = threading.Lock()
        self._seen: dict[str, float] = {}
        self._asleep: set[str] = set()
        self._wanted: dict[str, float] = {}

    def set_asleep(self, domains: Iterable[str]) -> None:
        with self._lock:
            self._asleep = {d.lower() for d in domains}
            self._wanted = {d: ts for d, ts in self._wanted.items() if d in self._asleep}

    def ingest(self, record: dict[str, Any]) -> bool:
        """True: to techniczne żądanie strony budzenia, którego nie liczymy do statystyk."""
        host = str(record.get("h") or "").lower().strip(".")[:253]
        path, agent = str(record.get("r") or ""), str(record.get("u") or "")
        try:
            status, ts = int(record.get("s") or 0), float(record.get("t") or time.time())
        except (TypeError, ValueError):
            return False
        technical = path.split("?")[0] == WAKE_PATH and status == 204
        if not host or not agent or CRAWLERS.search(agent):
            return technical
        with self._lock:
            sleeping = covers(self._asleep, host) if self._asleep else None
            if sleeping:
                # przeglądarka budzi przez stronę budzenia, a program (API, webhook) JavaScriptu nie uruchomi, więc budzi samym żądaniem
                program = status == 503 and "mozilla" not in agent.lower() and not PROBES.search(path)
                if technical or program:
                    self._wanted.setdefault(sleeping, ts)
            elif not technical and (status < 400 or status >= 500):  # 4xx to głównie skanery i zablokowani
                self._seen[host] = max(ts, self._seen.get(host, 0.0))
                if len(self._seen) > MAX_DOMAINS:
                    self._seen = dict(sorted(self._seen.items(), key=lambda item: -item[1])[: MAX_DOMAINS // 2])
        return technical

    def last(self) -> dict[str, Any]:
        with self._lock:
            return {"since": self.started, "domains": dict(self._seen)}

    def take(self) -> list[str]:
        with self._lock:
            wanted, self._wanted = list(self._wanted), {}
        return wanted

    async def wait(self, seconds: float) -> list[str]:
        """Domeny, na które ktoś właśnie wszedł; bez wejść pusta lista po `seconds`."""
        deadline = time.monotonic() + seconds
        while True:
            wanted = self.take()
            if wanted or time.monotonic() >= deadline:
                return wanted
            await asyncio.sleep(0.2)
