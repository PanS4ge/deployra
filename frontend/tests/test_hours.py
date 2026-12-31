"""Godziny pracy: liczenie przedziałów, zmiana czasu, włączanie i wyłączanie na granicach oraz awarie."""

import asyncio
import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from deployra_panel.services import alerts, app_updates, git_deploy, hours, power
from test_projects import app as make_app
from test_resources import nodes  # noqa: F401 — fixture

WARSAW = ZoneInfo("Europe/Warsaw")
EVENING = [{"days": [0, 1, 2, 3, 4, 5, 6], "from": "14:00", "to": "23:00"}]


def at(text, zone=WARSAW):
    return datetime.fromisoformat(text).replace(tzinfo=zone).timestamp()


def plan(windows=None, zone="Europe/Warsaw"):
    return {"on": True, "zone": zone, "windows": windows or EVENING}


@pytest.mark.parametrize("moment,is_open", [("2026-10-01T13:59", False), ("2026-10-01T14:00", True), ("2026-10-01T22:59", True), ("2026-10-01T23:00", False)])
def test_window_borders(moment, is_open):
    assert hours.open_at(plan(), at(moment)) is is_open


def test_night_window_belongs_to_the_day_it_started():
    night = plan([{"days": [4], "from": "22:00", "to": "06:00"}])  # piątek wieczorem do soboty rano
    assert hours.open_at(night, at("2026-10-03T05:59")) and not hours.open_at(night, at("2026-10-03T06:00"))  # sobota
    assert not hours.open_at(night, at("2026-10-02T05:00")) and not hours.open_at(night, at("2026-10-03T23:00"))
    assert hours.next_change(night, at("2026-10-01T12:00")) == (datetime(2026, 10, 2, 22), True)


def test_touching_windows_and_whole_days_have_no_false_change():
    split = plan([{"days": list(range(7)), "from": "08:00", "to": "12:00"}, {"days": list(range(7)), "from": "12:00", "to": "20:00"}])
    assert hours.next_change(split, at("2026-10-01T09:00")) == (datetime(2026, 10, 1, 20), False)
    always = plan([{"days": list(range(7)), "from": "00:00", "to": "00:00"}])
    assert hours.open_at(always, at("2026-10-01T00:00")) and hours.next_change(always, at("2026-10-01T09:00")) is None


def test_hours_follow_the_clock_on_the_wall():
    """14:00 w Warszawie to latem 12:00, a zimą 13:00 czasu UTC."""
    utc = ZoneInfo("UTC")
    assert hours.open_at(plan(), at("2026-07-01T12:00", utc)) and not hours.open_at(plan(), at("2026-12-01T12:00", utc))
    assert hours.open_at(plan(), at("2026-12-01T13:00", utc))
    for night in ("2026-03-29T02:30", "2026-10-25T02:30"):  # noc zmiany czasu nie wywraca liczenia
        hours.next_change(plan([{"days": [6], "from": "02:15", "to": "02:45"}]), at(night))


@pytest.mark.parametrize("windows", [[], None, "x", [{}], [{"days": [], "from": "10:00", "to": "11:00"}], [{"days": [7], "from": "10:00", "to": "11:00"}],
                                     [{"days": [1], "from": "25:00", "to": "11:00"}], [{"days": [1], "from": "10:00"}], EVENING * 15])  # fmt: skip
def test_bad_plans_are_refused(windows):
    with pytest.raises(ValueError):
        hours.parse(windows)


@pytest.fixture
def clocked(admin, nodes, monkeypatch):  # noqa: F811
    """Aplikacja z planem 14–23, sterowany zegar i podsłuchane zasilanie."""
    panel, done = admin.app.state.panel, []
    admin.app_id = make_app(panel)

    async def act(_panel, row, action):
        done.append(action)
        if admin.broken:
            raise RuntimeError("węzeł milczy")
        panel.db.update("apps", row["id"], status="running" if action == "start" else "stopped")

    admin.broken, admin.done = False, done
    monkeypatch.setattr(power, "run", act)
    hours._FAILS.clear()

    def tick(moment):
        monkeypatch.setattr(hours.time, "time", lambda: at(moment))
        done.clear()
        asyncio.run(hours.tick(panel))
        return list(done)

    admin.tick = tick
    hours.save(panel, admin.app_id, True, EVENING, "Europe/Warsaw")
    return admin


def test_changes_happen_only_on_the_border(clocked):
    panel, tick = clocked.app.state.panel, clocked.tick
    assert tick("2026-10-01T10:00") == ["stop"] and tick("2026-10-01T10:01") == []
    panel.db.update("apps", clocked.app_id, status="running")  # ktoś włączył ją ręcznie przed czasem
    assert tick("2026-10-01T11:00") == []
    assert tick("2026-10-01T14:00") == [] and tick("2026-10-01T23:00") == ["stop"]
    assert tick("2026-10-02T17:00") == ["start"]  # panel był wyłączony o 14:00
    panel.db.update("apps", clocked.app_id, status="stopped")  # wyłączona ręcznie w trakcie
    assert tick("2026-10-02T18:00") == [] and tick("2026-10-02T23:30") == [] and tick("2026-10-03T14:00") == ["start"]


def test_deployment_is_left_alone_and_automatic_one_does_not_run_all_night(clocked, monkeypatch):
    panel, tick = clocked.app.state.panel, clocked.tick
    panel.db.update("apps", clocked.app_id, status="deploying")
    assert tick("2026-10-01T03:00") == []
    panel.db.update("apps", clocked.app_id, status="stopped", hours_state="off")
    monkeypatch.setattr(panel.jobs, "start", lambda *_: type("J", (), {"id": "j"})())
    git_deploy.redeploy(panel, panel.db.get("apps", clocked.app_id), "a" * 40)  # commit w środku nocy
    panel.db.update("apps", clocked.app_id, status="running")
    assert tick("2026-10-01T03:10") == ["stop"]


def test_failure_is_retried_and_reported_once(clocked, monkeypatch):
    sent = []

    async def event(_panel, rule, message):
        sent.append((rule, message.text))

    monkeypatch.setattr(alerts, "event", event)
    clocked.broken = True
    for minute in range(5):
        assert clocked.tick(f"2026-10-01T23:0{minute}") == ["stop"]
    assert len(sent) == 1 and sent[0][0] == "app_hours" and "węzeł milczy" in sent[0][1]
    clocked.broken = False
    assert clocked.tick("2026-10-01T23:06") == ["stop"] and clocked.tick("2026-10-01T23:07") == []


def test_card_saves_the_plan_and_shows_the_next_change(clocked):
    panel, url = clocked.app.state.panel, f"/apps/{clocked.app_id}/hours"
    clocked.cookies.set("dpl_tz", "Europe%2FWarsaw")
    windows = [{"days": [5, 6], "from": "10:00", "to": "22:00"}]
    assert clocked.post(url, data={"on": "1", "windows": json.dumps(windows)}).status_code == 200
    saved = panel.db.get("apps", clocked.app_id)
    assert saved["work_hours"] == {"on": True, "zone": "Europe/Warsaw", "windows": windows} and saved["hours_state"] is None
    card = clocked.get(url).text
    assert "Europe/Warsaw" in card and "10:00" in card and "według planu" in card
    assert "bi-clock" in clocked.get("/apps").text
    for bad in ("nie json", "[]", '[{"days":[1]}]'):
        assert clocked.post(url, data={"on": "1", "windows": bad}).status_code == 400
    assert clocked.post(url, data={"windows": "[]"}).status_code == 200  # wyłączenie planu pamięta godziny
    saved = panel.db.get("apps", clocked.app_id)
    assert hours.of(saved) is None and saved["work_hours"]["windows"] == windows and hours.describe(saved) == ""


def test_automatic_update_does_not_start_a_stopped_app(clocked, monkeypatch):
    panel, updated = clocked.app.state.panel, []
    panel.db.update("apps", clocked.app_id, update_policy="auto")
    panel.db.insert("app_updates", app_id=clocked.app_id, checked_at=1.0, items=[{"service": None, "image": "nginx:1", "kind": "digest", "current": "1", "latest": "1"}])

    async def update(_panel, _job, app_id, _changes):
        updated.append(app_id)

    monkeypatch.setattr(app_updates, "update_app", update)
    monkeypatch.setattr(app_updates, "plan", lambda *_, **__: {})
    job = type("J", (), {"log": lambda self, line: None})()
    for status, expected in (("stopped", []), ("running", [clocked.app_id])):
        panel.db.update("apps", clocked.app_id, status=status)
        asyncio.run(app_updates.auto_update(panel, app_updates.settings(panel), job))
        assert updated == expected
