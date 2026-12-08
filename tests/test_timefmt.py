from datetime import datetime, timezone

import pytest

from kit import timefmt


@pytest.mark.parametrize(
    "stored,shown",
    [
        # Summer: PDT is UTC-7.
        ("2026-10-17T17:53:23+00:00", "Oct 17, 2026 10:53 AM PDT"),
        # Winter: PST is UTC-8.
        ("2026-12-01T20:05:00+00:00", "Dec 1, 2026 12:05 PM PST"),
        # Crossing midnight moves the date back.
        ("2026-10-18T03:10:00+00:00", "Oct 17, 2026 8:10 PM PDT"),
        # A stored time with no offset is UTC (tracker.iso always writes one).
        ("2026-10-17T17:53:23", "Oct 17, 2026 10:53 AM PDT"),
        # Minutes-only form some rows use.
        ("2026-10-17T17:53", "Oct 17, 2026 10:53 AM PDT"),
    ],
)
def test_stored_utc_is_shown_in_pacific_time(stored, shown):
    assert timefmt.pacific(stored) == shown


def test_a_datetime_object_works_too():
    moment = datetime(2026, 10, 17, 17, 53, tzinfo=timezone.utc)
    assert timefmt.pacific(moment) == "Oct 17, 2026 10:53 AM PDT"


@pytest.mark.parametrize("blank", [None, ""])
def test_blank_stays_blank(blank):
    assert timefmt.pacific(blank) == ""


def test_something_that_is_not_a_time_is_shown_as_it_is():
    assert timefmt.pacific("not recorded") == "not recorded"


def test_the_filter_is_available_to_templates(settings, kit_rules):
    from kit import web

    app = web.create_app(settings, kit_rules)
    rendered = app.jinja_env.from_string("{{ t|pacific }}").render(
        t="2026-10-17T17:53:23+00:00"
    )
    assert rendered == "Oct 17, 2026 10:53 AM PDT"


@pytest.mark.parametrize(
    "stored",
    ["2026-10-17T17:53:23", "2026-10-17T17:53:23Z", "2026-10-17T17:53:23+00:00"],
)
def test_naive_z_and_offset_values_are_all_utc(stored):
    assert timefmt.pacific(stored) == "Oct 17, 2026 10:53 AM PDT"


@pytest.mark.parametrize(
    "stored,shown",
    [
        # 2026-11-01 is the end of daylight time: 1:30 AM happens twice.
        ("2026-11-01T08:30:00+00:00", "Nov 1, 2026 1:30 AM PDT"),
        ("2026-11-01T09:30:00+00:00", "Nov 1, 2026 1:30 AM PST"),
        ("2026-11-20T18:00:00+00:00", "Nov 20, 2026 10:00 AM PST"),
    ],
)
def test_november_after_the_change_shows_pst(stored, shown):
    assert timefmt.pacific(stored) == shown


@pytest.mark.parametrize("host_tz", ["UTC", "America/New_York", "Asia/Tokyo"])
def test_the_host_time_zone_does_not_matter(monkeypatch, host_tz):
    import time

    monkeypatch.setenv("TZ", host_tz)
    time.tzset()
    try:
        assert timefmt.pacific("2026-10-17T17:53:23Z") == "Oct 17, 2026 10:53 AM PDT"
    finally:
        monkeypatch.undo()
        time.tzset()
