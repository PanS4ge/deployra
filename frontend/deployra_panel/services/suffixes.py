"""Końcówki, pod którymi każdy może kupić własną domenę: noreto.glogow.pl to cała domena, a nie subdomena „glogow.pl”.

Polskie końcówki regionalne i branżowe są z Public Suffix List; reszta świata po staremu: „com”, „co” itd. przed kodem kraju.
"""

from __future__ import annotations

_SECOND_LEVEL = {"com", "net", "org", "edu", "gov", "co", "info", "biz", "waw", "ac", "art", "shop"}
_SHARED = {"duckdns.org", "ddns.net", "no-ip.org", "eu.org", "mikr.us", "mikrus.xyz"}
_PL = frozenset("""
agro aid atm augustow auto babia-gora bedzin beep beskidy bialowieza bialystok bielawa bieszczady boleslawiec bydgoszcz bytom cieszyn
czeladz czest dlugoleka elblag elk gda gdansk gdynia gliwice glogow gmina gniezno gorlice grajewo gsm ilawa jaworzno jelenia-gora jgora
kalisz karpacz kartuzy kaszuby katowice kazimierz-dolny kepno ketrzyn klodzko kobierzyce kolobrzeg konin konskowola krakow krasnik kutno
lapy lebork leczna legnica lezajsk limanowa lomza lowicz lubartow lubin lublin lukow mail malbork malopolska mazowsze mazury med media
miasta mielec mielno mil mragowo naklo nieruchomosci nom nowaruda nysa olawa olecko olkusz olsztyn opoczno opole ostroda ostroleka
ostrowiec ostrowwlkp pc pila pisz podhale podlasie polkowice pomorskie pomorze poniatowa powiat poznan priv prochowice pruszkow przeworsk
pulawy radom rawa-maz realestate rel rybnik rzeszow sanok sejny sex sklep skoczow slask slupsk sopot sos sosnowiec stalowa-wola
starachowice stargard suwalki swidnica swidnik swiebodzin swinoujscie szczecin szczytno szkola targi tarnobrzeg tgory tm torun tourism
travel turek turystyka tychy ustka walbrzych warmia warszawa wegrow wielun wlocl wloclawek wodzislaw wolomin wroc wroclaw zachpomor zagan
zakopane zarow zgora zgorzelec
""".split())  # fmt: skip


def is_suffix(name: str) -> bool:
    """„pl”, „com.pl”, „glogow.pl” — tego nikt nie ma na własność."""
    head, _, tld = name.rpartition(".")
    return not head or name in _SHARED or (head in _SECOND_LEVEL and len(tld) == 2) or (tld == "pl" and head in _PL)


def zone(domain: str) -> str:
    """Część, którą się kupuje: sklep.firma.com.pl → firma.com.pl."""
    parts = domain.split(".")
    return next((".".join(parts[i - 1 :]) for i in range(1, len(parts)) if is_suffix(".".join(parts[i:]))), domain)


def parent(domain: str) -> str:
    """Domena, w której leży ten adres: sklep.firma.pl → firma.pl; kupiona domena (firma.pl, noreto.glogow.pl) zostaje sobą."""
    return domain if domain == zone(domain) else domain.partition(".")[2]
