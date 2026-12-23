"""Transfer i opłaty węzłów."""

import time
from datetime import date, datetime, timedelta

import pytest

from deployra_panel.services import alerts, node_costs, resources

GB = node_costs.GB
FORM = {"limit_gb": "1 000", "mode": "sum", "reset_day": "1", "renew_on": "", "every": "1", "cost": "", "currency": "PLN", "url": ""}


def host(rx, tx, ts, uptime, iface="eth0"):
    return {"wan_rx": rx, "wan_tx": tx, "wan_if": iface, "ts": ts, "uptime": uptime}


@pytest.fixture
def node(admin, monkeypatch):
    panel, sent = admin.app.state.panel, []

    async def capture(panel, rule_id, message):
        sent.append((rule_id, message.level, message.text))

    monkeypatch.setattr(alerts, "event", capture)
    node_id = panel.db.insert("nodes", name="vps", transport="direct", api_url="http://127.0.0.1:1", status="paired", info={"version": "5.2.0"})
    return admin, panel, node_id, sent


def test_counters_become_daily_traffic(node):
    _, panel, node_id, _ = node
    ts = datetime(2026, 3, 10, 12).timestamp()

    def read(rx, tx, at, uptime, iface="eth0"):
        node_costs.count(panel, panel.node(node_id), host(rx, tx, at, uptime, iface), at)
        row = panel.db.fetchone("SELECT SUM(rx) AS rx, SUM(tx) AS tx FROM node_traffic WHERE node_id = ?", [node_id])
        return (row["rx"] or 0, row["tx"] or 0)

    assert read(5000, 900, ts, 1000) == (0, 0)  # to, co było przed panelem, się nie liczy
    assert read(5100, 950, ts + 60, 1060) == (100, 50)
    assert read(30, 20, ts + 200, 50) == (130, 70)  # restart serwera: liczniki od zera
    assert read(9000, 20, ts + 400, 120) == (9130, 90)  # restart, po którym licznik zdążył urosnąć ponad poprzedni
    assert read(9100, 30, ts + 460, 180) == (9230, 100)
    assert read(50, 5, ts + 520, 240) == (9280, 105)  # wyzerowana karta bez restartu
    assert read(10**12, 10**12, ts + 580, 10**6) == (9280, 105)  # inna maszyna, która działa od dawna
    assert read(7, 7, ts + 640, 10**6 + 60, "eth1") == (9280, 105)  # inna karta: tylko nowy punkt odniesienia
    assert read(8, 9, ts + 86400, 10**6 + 85820, "eth1") == (9281, 107)
    assert [r["day"] for r in panel.db.fetchall("SELECT day FROM node_traffic ORDER BY day")] == ["2026-03-10", "2026-03-11"]
    node_costs.count(panel, panel.node(node_id), {"net_rx": 5, "ts": ts}, ts)  # starszy węzeł nie podaje łącza
    assert panel.node(node_id)["net_mark"]["if"] == "eth1"


def test_reading_is_counted_by_the_resource_loop(node):
    _, panel, node_id, _ = node
    now = time.time()
    for step, rx in enumerate((1000, 4000)):
        usage = {"host": {**host(rx, 0, now + step * 60, 5000 + step * 60), "cpu": 1.0, "ram": 1.0, "disk": 1.0}}
        resources.store(panel, panel.node(node_id), usage, {}, now + step * 60)
    assert panel.db.scalar("SELECT SUM(rx) FROM node_traffic") == 3000


def test_billing_period_in_short_months():
    assert node_costs.period(31, date(2026, 2, 28)) == (date(2026, 2, 28), date(2026, 3, 31))
    assert node_costs.period(31, date(2026, 2, 27)) == (date(2026, 1, 31), date(2026, 2, 28))
    assert node_costs.period(30, date(2026, 3, 1)) == (date(2026, 2, 28), date(2026, 3, 30))
    assert node_costs.period(15, date(2027, 1, 3)) == (date(2026, 12, 15), date(2027, 1, 15))
    assert node_costs.period(1, date(2026, 12, 31)) == (date(2026, 12, 1), date(2027, 1, 1))


def test_usage_modes(node):
    _, panel, node_id, _ = node
    for day, rx, tx in (("2026-03-14", 500, 500), ("2026-03-15", 30 * GB, 10 * GB), ("2026-03-18", 10 * GB, 10 * GB)):
        panel.db.insert("node_traffic", node_id=node_id, day=day, rx=rx, tx=tx)
    today = date(2026, 3, 18)

    def used(**bill):
        panel.db.update("nodes", node_id, billing={"limit_gb": 100, "reset_day": 15, **bill})
        return node_costs.usage(panel, panel.node(node_id), today)

    assert used(mode="sum")["percent"] == 60 and used(mode="out")["percent"] == 20 and used(mode="max")["percent"] == 40
    result = used(mode="sum")
    assert (result["start"], result["reset"], result["since"]) == (date(2026, 3, 15), date(2026, 4, 15), None)
    assert round(result["forecast"] / GB) == 465  # 60 GB w 4 dni, okres ma 31
    panel.db.execute("DELETE FROM node_traffic WHERE day < '2026-03-18'")
    assert used(mode="sum")["since"] == today and used(mode="sum")["forecast"] is None


def test_traffic_alert_fires_once_and_ends_with_new_period(node):
    client, panel, node_id, sent = node
    today = node_costs.day_of(time.time())
    panel.db.insert("node_traffic", node_id=node_id, day=today.isoformat(), rx=70 * GB, tx=15 * GB)
    assert client.post(f"/nodes/{node_id}/billing", data={**FORM, "limit_gb": "100"}).status_code == 204
    import asyncio

    asyncio.run(node_costs.tick(panel))
    assert [s[0] for s in sent] == ["node_traffic"] and "85%" in sent[0][2] and "85 z 100 GB" in sent[0][2]
    panel.db.execute("UPDATE node_traffic SET day = ?", [(today - timedelta(days=40)).isoformat()])
    asyncio.run(node_costs.tick(panel))
    assert sent[-1][:2] == ("node_traffic", "ok") and not alerts._active(panel)
    panel.db.execute("UPDATE node_traffic SET day = ?", [(today - timedelta(days=node_costs.KEEP_DAYS + 1)).isoformat()])
    asyncio.run(node_costs.tick(panel))
    assert panel.db.scalar("SELECT COUNT(*) FROM node_traffic") == 0


def test_renewal_alert_and_paid_button(node):
    client, panel, node_id, sent = node
    today = node_costs.day_of(time.time())
    due = today + timedelta(days=3)
    save = lambda **extra: client.post(f"/nodes/{node_id}/billing", data={**FORM, "renew_on": due.isoformat(), "every": "12", "cost": "120,50", **extra})  # noqa: E731
    assert save().status_code == 204
    assert [s[0] for s in sent] == ["node_renewal"] and "120.50 PLN" in sent[0][2] and due.strftime("%d.%m.%Y") in sent[0][2]
    page = client.get("/nodes/costs", headers={"HX-Request": ""}).text
    assert f"/nodes/{node_id}/billing/paid" in page and "10.04 PLN" in page  # rocznie 120,50 to 10,04 miesięcznie
    assert client.post(f"/nodes/{node_id}/billing/paid").status_code == 204
    assert panel.node(node_id)["billing"]["renew_on"] == node_costs.add_months(due, 12).isoformat()
    assert sent[-1][:2] == ("node_renewal", "ok") and not alerts._active(panel)
    assert save(renew_on="").status_code == 204
    assert client.post(f"/nodes/{node_id}/billing/paid").status_code == 400


@pytest.mark.anyio
async def test_paid_keeps_the_day_and_catches_up(node, monkeypatch):
    _, panel, node_id, _ = node
    monkeypatch.setattr(node_costs, "day_of", lambda ts: date(2026, 2, 20))
    panel.db.update("nodes", node_id, billing={"renew_on": "2026-01-31", "renew_day": 31, "every": 1})
    assert await node_costs.paid(panel, panel.node(node_id)) == date(2026, 2, 28)
    assert await node_costs.paid(panel, panel.node(node_id)) == date(2026, 3, 31)  # 31, a nie 28
    panel.db.update("nodes", node_id, billing={"renew_on": "2025-10-05", "renew_day": 5, "every": 1})
    assert await node_costs.paid(panel, panel.node(node_id)) == date(2026, 3, 5)  # zaległe miesiące naraz


def test_bad_values_are_refused(node):
    client, panel, node_id, _ = node
    for bad in ({"url": "javascript:alert(1)"}, {"url": "https://"}, {"url": 'https://a.example/"x'}, {"limit_gb": "dużo"}, {"limit_gb": "nan"}, {"cost": "-1"},
                {"reset_day": "32"}, {"reset_day": "1.5"}, {"every": "5"}, {"mode": "x"}, {"currency": "złoty"}, {"renew_on": "2026-02-31"}):  # fmt: skip
        assert client.post(f"/nodes/{node_id}/billing", data={**FORM, **bad}).status_code == 400, bad
    assert not panel.node(node_id)["billing"]
    assert client.post(f"/nodes/{node_id}/billing", data={**FORM, "url": "https://panel.example.com/vps?id=1", "limit_gb": "1 000,5"}).status_code == 204
    assert panel.node(node_id)["billing"]["limit_gb"] == 1000.5
    assert 'href="https://panel.example.com/vps?id=1"' in client.get("/nodes/costs", headers={"HX-Request": ""}).text


def test_pages_and_deleting_a_node(node):
    client, panel, node_id, _ = node
    old = panel.db.insert("nodes", name="stary", transport="direct", api_url="http://127.0.0.1:2", status="paired", info={"version": "5.1.0"})
    panel.db.insert("node_traffic", node_id=node_id, day="2026-01-01", rx=1, tx=1)
    panel.db.insert("alerts", rule="node_renewal", target_kind="node", target_id=node_id, target_name="vps", status="firing", message="x", started_at=1.0)
    page = client.get("/nodes/costs", headers={"HX-Request": ""})
    assert page.status_code == 200 and "5.2.0" in page.text and f'id="node-{old}"' in page.text
    assert "/nodes/costs" in client.get("/nodes", headers={"HX-Request": ""}).text
    assert f"/nodes/costs#node-{node_id}" in client.get(f"/nodes/{node_id}/settings", headers={"HX-Request": ""}).text
    assert client.post(f"/nodes/{node_id}/delete").status_code == 204
    assert panel.db.scalar("SELECT COUNT(*) FROM node_traffic") == 0 and not alerts._active(panel)


def test_page_in_english(node):
    client, panel, node_id, _ = node
    today = node_costs.day_of(time.time())
    panel.db.insert("node_traffic", node_id=node_id, day=today.isoformat(), rx=5 * GB, tx=GB)
    client.post(f"/nodes/{node_id}/billing", data={**FORM, "limit_gb": "10", "renew_on": (today - timedelta(days=2)).isoformat(), "cost": "5", "currency": "EUR"})
    client.cookies.set("dpl_lang", "en")
    panel.db.execute("UPDATE users SET lang = 'en'")
    page = client.get("/nodes/costs", headers={"HX-Request": ""}).text
    body = page[page.index("<main"):page.index("</main>")]
    assert "overdue, days: 2" in body and "6.0 GB of 10.0 GB" in body and not set(body) & set("ąćęłńśźżĄĆĘŁŃŚŹŻ")
