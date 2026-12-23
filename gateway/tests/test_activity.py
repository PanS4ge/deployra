"""Ruch na domenach i budzenie uśpionych aplikacji."""

import asyncio
import json

from deployra_common.schemas import ProxyState, Site
from deployra_gateway.activity import Activity
from deployra_gateway.analytics import SyslogReceiver

BROWSER = "Mozilla/5.0 (X11; Linux) Firefox/131.0"


def hit(host="app.example.com", path="/", status=200, agent=BROWSER, ts=1000.0, method="GET"):
    return {"h": host, "a": "203.0.113.9", "u": agent, "s": status, "m": method, "b": 10, "t": ts, "r": path}


def test_robots_and_errors_are_not_visits():
    activity = Activity()
    for record in (hit(agent="Googlebot/2.1"), hit(status=404, path="/wp-login.php"), hit(agent=""), hit(agent="Deployra-Uptime/1.0")):
        activity.ingest(record)
    assert activity.last()["domains"] == {}
    activity.ingest(hit(ts=1000.0))
    activity.ingest(hit(agent="okhttp/4.12", ts=1200.0))  # aplikacja w telefonie korzysta z API
    assert activity.last()["domains"] == {"app.example.com": 1200.0}


def test_browser_wakes_through_the_page_and_program_with_any_request():
    activity = Activity()
    activity.set_asleep(["app.example.com", "*.shop.example.com"])
    activity.ingest(hit(status=503))  # sama strona: czekamy na jej skrypt, bo skanery też udają przeglądarki
    activity.ingest(hit(status=302, path="/__deployra/wake"))  # lista dostępu nie wpuściła
    activity.ingest(hit(status=503, path="/.env", agent="curl/8"))
    assert activity.take() == []
    assert activity.ingest(hit(status=204, path="/__deployra/wake", method="POST")) is True
    assert activity.ingest(hit(host="a.shop.example.com", status=503, agent="curl/8")) is False
    assert sorted(activity.take()) == ["*.shop.example.com", "app.example.com"] and activity.take() == []


def test_wait_returns_as_soon_as_someone_comes():
    activity = Activity()
    activity.set_asleep(["app.example.com"])

    async def go():
        waiting = asyncio.create_task(activity.wait(30))
        await asyncio.sleep(0.05)
        activity.ingest(hit(status=204, path="/__deployra/wake"))
        return await asyncio.wait_for(waiting, 2)

    assert asyncio.run(go()) == ["app.example.com"]


def test_wake_requests_do_not_count_as_traffic(ctx):
    receiver = SyslogReceiver(ctx.analytics, ctx.ipwatch, ctx.activity)
    ctx.apply_proxy(ProxyState(sites=[Site(id=1, domains=["app.example.com"], upstream={"host": "10.0.0.1", "port": 80}, asleep=True)]))
    receiver.datagram_received(b"<190>deployra: " + json.dumps(hit(status=204, path="/__deployra/wake")).encode(), None)
    assert ctx.analytics.received == 0 and ctx.activity.take() == ["app.example.com"]


def test_country_networks_come_from_the_database(ctx, monkeypatch):
    ctx.geoip.dir.mkdir(parents=True, exist_ok=True)
    ctx.geoip.path("country").write_bytes(b"x")
    ctx.geoip._readers["country"] = [("198.51.100.0/24", {"country": {"iso_code": "PL"}}), ("203.0.113.0/24", {"country": {"iso_code": "RU"}}), ("192.0.2.0/24", {})]
    site = Site(id=1, domains=["app.example.com"], upstream={"host": "10.0.0.1", "port": 80}, guard={"countries": ["RU"]})
    ctx.apply_proxy(ProxyState(sites=[site]))
    conf = ctx.config.nginx_dir / "http" / "site-1.conf"
    assert ctx.country_rules_waiting() and "deployra_geo" not in conf.read_text(encoding="utf-8")
    assert ctx.geoip.build_networks() and not ctx.country_rules_waiting()
    ctx.apply_proxy()
    assert "$deployra_geo_1" in conf.read_text(encoding="utf-8")
    assert "203.0.113.0/24 RU;" in (ctx.config.nginx_dir / "http" / "00-geo.conf").read_text(encoding="utf-8")
