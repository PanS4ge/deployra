"""Godzina w strefie przeglądarki."""

from datetime import datetime, timezone

import pytest

from deployra_panel import clock
from deployra_panel.web import dt, dts

STAMP = datetime(2026, 12, 16, 5, 52, tzinfo=timezone.utc).timestamp()


def test_zone_names_are_validated():
    assert str(clock.zone("Europe/Warsaw")) == str(clock.zone("Europe%2FWarsaw")) == "Europe/Warsaw"
    assert str(clock.zone("America/Argentina/Buenos_Aires")) == "America/Argentina/Buenos_Aires"
    for bad in (None, "", "../../etc/passwd", "/etc/passwd", "Nie/Ma", "Europe/Warsaw\n", "x" * 80):
        assert clock.zone(bad) is None


@pytest.mark.parametrize(("zone", "text"), [("Europe/Warsaw", "2026-12-16 06:52"), ("America/New_York", "2026-12-16 00:52"), ("UTC", "2026-12-16 05:52")])
def test_filters_use_the_viewer_zone(zone, text):
    token = clock.current.set(clock.zone(zone))
    try:
        assert dt(STAMP) == dt("2026-12-16T05:52:00Z") == text and dts(STAMP).endswith(text[-5:] + ":00")
    finally:
        clock.current.reset(token)


def test_page_shows_user_time(admin):
    panel = admin.app.state.panel
    panel.db.insert("notifications", message="próba", level="info", created_at="2026-12-16 05:52:00", is_read=0)
    panel.db.set_setting("update_latest", {"version": "99.0.0", "published_at": "2026-12-16T05:52:00Z"})
    for zone, hour in (("Europe/Warsaw", "06:52"), ("Asia/Tokyo", "14:52")):
        admin.cookies.set(clock.COOKIE, zone)
        page = admin.get("/settings/updates", headers={"HX-Request": ""}).text
        assert f"2026-12-16 {hour}" in page and "dpl_tz=" in page
