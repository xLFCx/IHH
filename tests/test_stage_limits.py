"""G7: an admin sets stall limits in the app; G12: packets left today."""

from datetime import timedelta

import pytest

from kit import clock, db, stage_limits, tracker, web
from tests import admin_account

BASE = clock.Thresholds(
    {"received": 4.0, "needs_info": 48.0}, clock.StageClock("business"), 2.0
)


@pytest.fixture
def admin(make_settings, kit_rules):
    s = make_settings(KIT_PUBLIC="1", KIT_SECRET_KEY="k" * 40, **admin_account.ENV)
    client = web.create_app(s, kit_rules).test_client()
    client.environ_base["wsgi.url_scheme"] = "https"
    client.post(
        "/signin", data=admin_account.FORM, headers={"CF-Connecting-IP": "203.0.113.9"}
    )
    return s, client


def test_defaults_until_an_admin_sets_a_limit(conn):
    rows = {r["name"]: r for r in stage_limits.rows(conn, BASE)}
    assert rows["received"]["hours"] == 4.0 and rows["received"]["set_by"] == ""
    assert rows["held_mail_hours"]["hours"] == 2.0
    assert not stage_limits.all_set(conn, BASE)
    eff = stage_limits.effective(conn, BASE)
    assert dict(eff) == dict(BASE) and eff.clock.kind == "business"


def test_saved_limits_override_the_file_and_are_logged(conn):
    changed = stage_limits.save(conn, {"received": 8.0, "held_mail_hours": 1.0}, "Dana")
    assert sorted(changed) == ["held_mail_hours", "received"]
    eff = stage_limits.effective(conn, BASE)
    assert eff["received"] == 8.0 and eff["needs_info"] == 48.0
    assert eff.held_mail_hours == 1.0 and eff.clock.kind == "business"
    assert stage_limits.save(conn, {"received": 8.0}, "Dana") == []  # unchanged
    log = stage_limits.history(conn)
    assert {(r["name"], r["old_hours"], r["new_hours"]) for r in log} == {
        ("received", None, 8.0),
        ("held_mail_hours", None, 1.0),
    }
    stage_limits.save(conn, {"needs_info": 24.0}, "Dana")
    assert stage_limits.all_set(conn, BASE)
    stage_limits.reset(conn, "Lee")
    assert dict(stage_limits.effective(conn, BASE)) == dict(BASE)
    assert stage_limits.history(conn)[0]["new_hours"] == -1  # reset is logged


@pytest.mark.parametrize("raw", ["0", "-3", "721", "lots", "1e9"])
def test_out_of_range_or_non_numbers_are_refused(raw):
    with pytest.raises(stage_limits.LimitError):
        stage_limits.parse({"received": raw}, BASE)


def test_blank_fields_are_left_unchanged_and_unknown_names_ignored():
    got = stage_limits.parse({"received": "", "needs_info": "12", "bogus": "5"}, BASE)
    assert got == {"needs_info": 12.0}


def test_the_admin_form_saves_and_shows_who_set_it(admin):
    s, client = admin
    html = client.get("/admin/status").get_data(as_text=True)
    assert (
        "Default (placeholder)" in html and "Placeholder values; RCP to confirm" in html
    )
    reply = client.post("/admin/status/limits", data={"received": "6"})
    assert reply.status_code == 302
    html = client.get("/admin/status").get_data(as_text=True)
    assert 'value="6"' in html and "Set by " in html
    conn = db.connect(s.db_path)
    assert stage_limits.stored(conn)["received"]["hours"] == 6.0
    conn.close()


def test_a_bad_value_saves_nothing_and_says_why(admin):
    s, client = admin
    reply = client.post(
        "/admin/status/limits", data={"received": "6", "needs_info": "999"}
    )
    assert reply.status_code == 400
    assert "at most 720 hours" in reply.get_data(as_text=True)
    conn = db.connect(s.db_path)
    assert stage_limits.stored(conn) == {}
    conn.close()


def test_non_admins_cannot_set_limits(make_settings, kit_rules):
    s = make_settings(
        KIT_PUBLIC="1", KIT_SECRET_KEY="k" * 40, KIT_EDITOR_PASSCODE="team-pass-123"
    )
    client = web.create_app(s, kit_rules).test_client()
    client.environ_base["wsgi.url_scheme"] = "https"
    client.post(
        "/signin",
        data={"passcode": "team-pass-123", "name": "Pat"},
        headers={"CF-Connecting-IP": "203.0.113.10"},
    )
    assert (
        client.post("/admin/status/limits", data={"received": "1"}).status_code == 403
    )
    conn = db.connect(s.db_path)
    assert stage_limits.stored(conn) == {}
    conn.close()


def test_a_post_without_the_form_token_is_refused(admin):
    s, client = admin
    reply = client.post("/admin/status/limits", data={"received": "1"}, csrf=False)
    assert reply.status_code == 400


def test_admin_limits_drive_what_counts_as_stalled(conn, settings, kit_rules):
    from kit import attention

    now = tracker.utcnow()
    since = tracker.iso(now - timedelta(days=10))
    conn.execute(
        "INSERT INTO referral (created_at, source, stage, stage_since)"
        " VALUES (?, 'upload', 'needs_info', ?)",
        (since, since),
    )
    conn.commit()

    def keys():
        return {i.key for i in attention.items(conn, settings, kit_rules, now)}

    assert "stalled" in keys()
    stage_limits.save(conn, {"needs_info": 720.0}, "Dana")
    assert "stalled" not in keys()


def test_packets_left_today(make_settings, conn):
    from kit import limits, status

    s = make_settings(EXTRACT_MODE="live", KIT_DAILY_LIVE_LIMIT="10")
    assert status.live_usage(conn, make_settings(), tracker.utcnow()) is None
    for _ in range(4):
        limits.allow(conn, "live_request", 10, 86400)
    usage = status.live_usage(conn, s, tracker.utcnow())
    assert usage == {"used": 4, "limit": 10, "packets_left": 2}
