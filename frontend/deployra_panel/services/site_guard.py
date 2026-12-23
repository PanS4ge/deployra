"""Ochrona hosta (kraje, limit zapytań) i przerwa techniczna. Reguły wykonuje bramka, tu są zapis i zabezpieczenia."""

from __future__ import annotations

import re
from typing import Any

from deployra_common.schemas import SiteGuard, SiteMaintenance

from ..i18n import t

SINCE = (5, 2, 0)  # wersja bramki, która zna te reguły
# ISO 3166-1 alfa-2; nazwy w języku użytkownika podaje przeglądarka (Intl.DisplayNames)
COUNTRIES = (
    "AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH BI BJ BL BM BN BO BQ BR BS BT BV BW BY BZ CA CC CD CF CG CH CI CK CL CM CN "
    "CO CR CU CV CW CX CY CZ DE DJ DK DM DO DZ EC EE EG EH ER ES ET FI FJ FK FM FO FR GA GB GD GE GF GG GH GI GL GM GN GP GQ GR GS GT GU GW GY HK HM "
    "HN HR HT HU ID IE IL IM IN IO IQ IR IS IT JE JM JO JP KE KG KH KI KM KN KP KR KW KY KZ LA LB LC LI LK LR LS LT LU LV LY MA MC MD ME MF MG MH MK "
    "ML MM MN MO MP MQ MR MS MT MU MV MW MX MY MZ NA NC NE NF NG NI NL NO NP NR NU NZ OM PA PE PF PG PH PK PL PM PN PR PS PT PW PY QA RE RO RS RU RW "
    "SA SB SC SD SE SG SH SI SJ SK SL SM SN SO SR SS ST SV SX SY SZ TC TD TF TG TH TJ TK TL TM TN TO TR TT TV TW TZ UA UG UM US UY UZ VA VC VE VG VI "
    "VN VU WF WS XK YE YT ZA ZM ZW"
).split()


def _own_domain(panel: Any, domains: list[str]) -> bool:
    own = str(panel.db.setting("panel_domain") or "").strip().lower()
    return bool(own) and any(d == own or (d.startswith("*.") and own.partition(".")[2] == d[2:]) for d in domains)


def from_form(panel: Any, form: Any, domains: list[str]) -> dict[str, Any] | None:
    """Pola sekcji „Ochrona” → wartość kolumny `sites.guard` (None: brak ograniczeń)."""
    mode = str(form.get("guard_mode") or "")
    codes = [c.upper() for c in re.split(r"[\s,;]+", str(form.get("guard_countries") or "")) if c]
    if unknown := [c for c in codes if c not in COUNTRIES]:
        raise ValueError(t("guard.bad_country", codes=", ".join(unknown)))
    if mode and not codes:
        raise ValueError(t("guard.need_country"))
    rate = int(form.get("guard_rate") or 0) or None
    if not mode and not rate:
        return None
    if mode and _own_domain(panel, domains):  # jedna pomyłka i nikt nie wejdzie do panelu, żeby ją cofnąć
        raise ValueError(t("guard.panel_domain"))
    guard = SiteGuard(country_mode="allow" if mode == "allow" else "block", countries=codes if mode else [], rate=rate,
                      burst=int(form.get("guard_burst") or 0))  # fmt: skip
    return guard.model_dump()


def maintenance(panel: Any, site: dict, text: str, ip: str | None) -> dict[str, Any]:
    if site["kind"] != "proxy":
        raise ValueError(t("msg.bad_data"))
    if _own_domain(panel, site.get("domains") or []):
        raise ValueError(t("guard.panel_domain"))
    return SiteMaintenance(text=text.strip()[:500], ip=ip or None).model_dump()


def summary(site: dict) -> str:
    """Krótki opis ograniczeń do odznaki na liście hostów."""
    guard, parts = site.get("guard") or {}, []
    if guard.get("countries"):
        shown = ", ".join(guard["countries"][:4]) + ("…" if len(guard["countries"]) > 4 else "")
        parts.append(t("guard.only" if guard.get("country_mode") == "allow" else "guard.without", codes=shown))
    if guard.get("rate"):
        parts.append(t("guard.per_second", rate=guard["rate"]))
    return " · ".join(parts)
