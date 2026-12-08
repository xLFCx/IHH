from datetime import datetime, timezone

import pytest

from kit import clock, config, rules, tracker, web

BUSINESS = clock.StageClock("business")
THRESHOLDS = {"received": 4.0}


def utc(text):
    return datetime.fromisoformat(text).astimezone(timezone.utc)


def test_friday_evening_arrival_is_not_stalled_overnight_on_business_hours():
    since = "2026-10-17T00:00:00+00:00"  # Friday Oct 16, 17:00 PDT
    friday_night = utc("2026-10-16T21:30:00-07:00")
    wall = clock.Thresholds(THRESHOLDS)
    business = clock.Thresholds(THRESHOLDS, BUSINESS)
    assert tracker.is_stalled("received", since, wall, friday_night)  # 4.5 wall hours
    assert not tracker.is_stalled("received", since, business, friday_night)
    monday_8am = utc("2026-10-19T08:00:00-07:00")
    assert tracker.hours_in_stage(since, monday_8am, BUSINESS) == 0
    monday_noon_plus = utc("2026-10-19T12:01:00-07:00")
    assert tracker.is_stalled("received", since, business, monday_noon_plus)


@pytest.mark.parametrize(
    "since, now",
    [
        # DST ends Sun Nov 1 2026: Friday 16:00 PDT to Monday 09:00 PST
        ("2026-10-30T16:00:00-07:00", "2026-11-02T09:00:00-08:00"),
        # DST starts Sun Mar 14 2027: Friday 16:00 PST to Monday 09:00 PDT
        ("2027-03-12T16:00:00-08:00", "2027-03-15T09:00:00-07:00"),
    ],
)
def test_business_hours_across_a_daylight_saving_change(since, now):
    # 1 hour on Friday (16-17) + 1 hour on Monday (08-09), never 0 or 3
    hours = BUSINESS.hours_between(utc(since), utc(now))
    assert hours == pytest.approx(2.0)


def test_the_wall_clock_is_unchanged():
    since = "2026-10-17T00:00:00+00:00"
    now = utc("2026-10-19T12:00:00-07:00")
    before = (now - datetime.fromisoformat(since)).total_seconds() / 3600
    assert tracker.hours_in_stage(since, now) == before
    assert tracker.hours_in_stage(since, now, clock.WALL) == before
    plain, wrapped = dict(THRESHOLDS), clock.Thresholds(THRESHOLDS)
    for moment in (utc("2026-10-16T20:00:00-07:00"), now):
        assert tracker.is_stalled("received", since, plain, moment) == (
            tracker.is_stalled("received", since, wrapped, moment)
        )


def test_hours_inside_one_business_day_and_weekends():
    monday_9 = utc("2026-10-19T09:00:00-07:00")
    monday_1530 = utc("2026-10-19T15:30:00-07:00")
    assert BUSINESS.hours_between(monday_9, monday_1530) == pytest.approx(6.5)
    saturday = utc("2026-10-17T10:00:00-07:00")
    sunday = utc("2026-10-18T18:00:00-07:00")
    assert BUSINESS.hours_between(saturday, sunday) == 0
    assert BUSINESS.hours_between(monday_1530, monday_9) == 0  # never negative


def test_the_shipped_stages_file_uses_business_hours_and_placeholder_numbers():
    loaded = rules.load_rules(config.ROOT / "rules").stages
    assert loaded.clock.kind == "business"  # G7, op 10/17
    assert loaded.clock.describe().startswith(
        "business hours only: Mon, Tue, Wed, Thu, Fri, 08:00-17:00"
    )
    assert loaded.held_mail_hours == 2.0  # G6 placeholder
    assert dict(loaded) == {
        "received": 4.0,
        "extracted": 24.0,
        "needs_info": 48.0,
        "clinical_review": 24.0,
        "accepted": 72.0,
    }


@pytest.mark.parametrize(
    "extra, message",
    [
        ("clock: hourly\n", "clock must be wall or business"),
        (
            "clock: business\nbusiness_hours:\n  start: '17:00'\n  end: '08:00'\n",
            "after start",
        ),
        ("clock: business\nbusiness_hours:\n  days: [funday]\n", "days uses names"),
        ("clock: business\nbusiness_hours:\n  timezone: Mars/Base\n", "not known"),
        ("clock: business\nbusiness_hours:\n  lunch: '12:00'\n", "unknown key"),
    ],
)
def test_bad_clock_settings_stop_startup_with_a_clear_message(tmp_path, extra, message):
    rules_dir = tmp_path / "rules"
    rules_dir.mkdir()
    for f in (config.ROOT / "rules").iterdir():
        if f.is_file() and not f.name.startswith("stages.yaml"):
            (rules_dir / f.name).write_bytes(f.read_bytes())
        elif f.is_dir():
            (rules_dir / f.name).symlink_to(f)
    base = (config.ROOT / "rules" / "stages.yaml").read_text()
    head = base.split("\n# Which hours count")[0] + "\n"
    (rules_dir / "stages.yaml").write_text(head + extra)
    with pytest.raises(rules.RuleError, match=message):
        rules.load_rules(rules_dir)


def test_status_page_shows_which_clock_is_used(make_settings, kit_rules):
    from tests import admin_account  # G5: admin pages need a named admin account

    s = make_settings(
        KIT_PUBLIC="1",
        KIT_EDITOR_PASSCODE="pass-1234-abc",
        KIT_SECRET_KEY="k" * 40,
        **admin_account.ENV,
    )
    client = web.create_app(s, kit_rules).test_client()
    client.environ_base["wsgi.url_scheme"] = "https"
    client.post(
        "/signin",
        data=admin_account.FORM,
        headers={"CF-Connecting-IP": "203.0.113.7"},
    )
    html = client.get("/admin/status").get_data(as_text=True)
    assert 'data-clock="business"' in html and "business hours only" in html
    assert "Placeholder values; RCP to confirm" in html


def test_held_mail_hours_must_be_positive(tmp_path):
    rules_dir = tmp_path / "rules"
    rules_dir.mkdir()
    for f in (config.ROOT / "rules").iterdir():
        if f.is_file() and not f.name.startswith("stages.yaml"):
            (rules_dir / f.name).write_bytes(f.read_bytes())
        elif f.is_dir():
            (rules_dir / f.name).symlink_to(f)
    base = (config.ROOT / "rules" / "stages.yaml").read_text()
    (rules_dir / "stages.yaml").write_text(
        base.replace("held_mail_hours: 2", "held_mail_hours: 0")
    )
    with pytest.raises(rules.RuleError, match="held_mail_hours must be a positive"):
        rules.load_rules(rules_dir)
