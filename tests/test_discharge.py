"""G18 expected discharge, G22 no hospital contact, G23 move-in: attention and Board."""

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from kit import attention, discharge, tracker


def _referral(conn, stage="received", discharge_on=None, age_hours=1, now=None):
    now = now or tracker.utcnow()
    made = tracker.iso(now - timedelta(hours=age_hours))
    cur = conn.execute(
        "INSERT INTO referral (created_at, source, stage, stage_since)"
        " VALUES (?, 'upload', ?, ?)",
        (made, stage, made),
    )
    rid = cur.lastrowid
    if discharge_on is not None:
        conn.execute(
            "INSERT INTO field (referral_id, name, value, verified)"
            " VALUES (?, 'expected_discharge_date', ?, 'yes')",
            (rid, discharge_on),
        )
    conn.commit()
    return rid


QUIET = SimpleNamespace(stages={}, resources=[])


def test_only_iso_dates_are_read_and_nothing_is_guessed():
    assert discharge.parse("2026-10-20") == date(2026, 10, 20)
    for value in (None, "", "next Tuesday", "10/20/2026", "2026-13-01"):
        assert discharge.parse(value) is None


def test_unknown_dates_sort_last():
    known = {2: date(2026, 10, 19), 3: date(2026, 10, 18)}
    assert sorted([1, 2, 3, 4], key=lambda i: discharge.sort_key(known, i)) == [
        3,
        2,
        1,
        4,
    ]


def test_undecided_referral_leaving_by_tomorrow_is_at_risk(conn):
    now = datetime(2026, 10, 17, 19, 0, tzinfo=timezone.utc)  # Sat noon PDT
    soon = _referral(conn, "needs_info", "2026-10-18", now=now)
    today = _referral(conn, "received", "2026-10-17", now=now)
    _referral(conn, "clinical_review", "2026-10-19", now=now)  # two days out
    _referral(conn, "accepted", "2026-10-17", now=now)  # already decided
    _referral(conn, "received", None, now=now)  # unknown: never at risk
    assert discharge.at_risk(conn, now) == [
        (today, date(2026, 10, 17)),
        (soon, date(2026, 10, 18)),
    ]
    item = attention.discharge_item(conn, now)
    assert item.args == (("rid", today),) and "2 referrals are" in item.text
    assert f"#{today}" in item.text and "Oct 17" in item.text


@pytest.mark.parametrize(
    "now, tomorrow",
    [
        # 23:30 PST on Nov 1 2026 (DST ended that morning) is still Nov 1 in Pacific
        (datetime(2026, 11, 2, 7, 30, tzinfo=timezone.utc), "2026-11-02"),
        # 23:30 PDT on Mar 14 2027 (DST started that morning)
        (datetime(2027, 3, 15, 6, 30, tzinfo=timezone.utc), "2027-03-15"),
    ],
)
def test_today_is_the_pacific_day_across_daylight_saving(conn, now, tomorrow):
    rid = _referral(conn, "received", tomorrow, now=now)
    later = (date.fromisoformat(tomorrow) + timedelta(days=1)).isoformat()
    _referral(conn, "received", later, now=now)
    assert [r for r, _ in discharge.at_risk(conn, now)] == [rid]


def test_no_hospital_contact_in_24_hours(conn, settings):
    from kit import followup

    now = tracker.utcnow()
    quiet = _referral(conn, "needs_info", age_hours=30, now=now)
    called = _referral(conn, "needs_info", age_hours=30, now=now)
    _referral(conn, "received", age_hours=2, now=now)  # arrived recently
    _referral(conn, "declined", age_hours=30, now=now)  # closed
    followup.last_contact_by_referral(conn)  # creates contact_log if needed
    conn.execute(
        "INSERT INTO contact_log (referral_id, at, by, method) VALUES (?, ?, 'Dana', 'phone')",
        (called, tracker.iso(now - timedelta(hours=3))),
    )
    conn.commit()
    assert attention.no_contact_ids(conn, now) == [quiet]
    found = {i.key: i for i in attention.items(conn, settings, QUIET, now)}
    assert found["no_contact"].args == (("rid", quiet),)


def test_missing_optional_modules_are_skipped(conn, monkeypatch):
    import builtins

    real = builtins.__import__

    def no_such(name, *a, **k):
        if a and a[2] and set(a[2]) & {"followup", "movein"}:
            raise ImportError(name)
        return real(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", no_such)
    _referral(conn, "needs_info", age_hours=30)
    assert attention.no_contact_ids(conn, tracker.utcnow()) == []
    assert attention.movein_ids(conn) == []


def test_board_lists_stalled_referrals_soonest_discharge_first(
    make_settings, kit_rules
):
    from kit import db, web
    from tests import admin_account

    s = make_settings(KIT_PUBLIC="1", KIT_SECRET_KEY="k" * 40, **admin_account.ENV)
    conn = db.connect(s.db_path)
    later = _referral(conn, "received", "2026-12-20", age_hours=200)
    unknown = _referral(conn, "received", None, age_hours=300)
    soon = _referral(conn, "received", "2026-12-18", age_hours=100)
    conn.close()
    client = web.create_app(s, kit_rules).test_client()
    client.environ_base["wsgi.url_scheme"] = "https"
    client.post(
        "/signin", data=admin_account.FORM, headers={"CF-Connecting-IP": "203.0.113.8"}
    )
    html = client.get("/board").get_data(as_text=True)
    section = html.split('id="stalled"', 1)[1].split("</section>", 1)[0]
    order = [section.index(f"/referrals/{rid}") for rid in (soon, later, unknown)]
    assert order == sorted(order)


def test_closed_referrals_never_get_the_no_contact_item(conn):
    from kit.schema import TERMINAL

    now = tracker.utcnow()
    closed = {
        stage: _referral(conn, stage, age_hours=30, now=now) for stage in TERMINAL
    }
    assert "withdrawn" in closed
    open_one = _referral(conn, "accepted", age_hours=30, now=now)
    assert attention.no_contact_ids(conn, now) == [open_one]


def test_the_at_risk_stages_are_the_four_review_stages():
    assert discharge.UNDECIDED == (
        "received",
        "extracted",
        "needs_info",
        "clinical_review",
    )
    assert "withdrawn" not in discharge.UNDECIDED


def test_withdrawn_referral_leaving_tomorrow_is_not_at_risk(conn):
    now = datetime(2026, 10, 17, 19, 0, tzinfo=timezone.utc)
    _referral(conn, "withdrawn", "2026-10-18", now=now)
    assert discharge.at_risk(conn, now) == []


def test_open_move_in_items_link_to_the_move_in_section(conn, settings):
    from kit import movein

    one = _referral(conn, "accepted")
    assert [row["id"] for row in movein.incomplete(conn)] == [one]
    found = {i.key: i for i in attention.items(conn, settings, QUIET)}
    item = found["movein_open"]
    assert item.args == (("rid", one),) and item.anchor == "move-in"
    assert "1 accepted referral has" in item.text
