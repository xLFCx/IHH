from datetime import datetime, timedelta, timezone

import pytest

from kit import tracker

T0 = datetime(2026, 10, 13, 9, 0, tzinfo=timezone.utc)
THRESHOLDS = {
    "received": 4.0,
    "extracted": 24.0,
    "needs_info": 48.0,
    "clinical_review": 24.0,
    "accepted": 72.0,
}


def new(conn, now=T0):
    with conn:
        return tracker.create_referral(conn, "upload", now=now)


def test_new_referral_starts_received_with_an_event(conn):
    rid = new(conn)
    row = conn.execute("SELECT * FROM referral WHERE id = ?", (rid,)).fetchone()
    assert row["stage"] == "received" and row["stage_since"] == tracker.iso(T0)
    events = conn.execute("SELECT stage, actor FROM stage_event").fetchall()
    assert [tuple(e) for e in events] == [("received", "intake")]


def test_allowed_move_updates_stage_blocker_and_history(conn):
    rid = new(conn)
    with conn:
        tracker.set_stage(
            conn,
            rid,
            "needs_info",
            "tester",
            "Missing: tb_clearance",
            T0 + timedelta(hours=1),
        )
    row = conn.execute("SELECT * FROM referral WHERE id = ?", (rid,)).fetchone()
    assert (row["stage"], row["blocker"]) == ("needs_info", "Missing: tb_clearance")
    assert conn.execute("SELECT COUNT(*) FROM stage_event").fetchone()[0] == 2


@pytest.mark.parametrize("stage", ["placed", "received", "banana"])
def test_disallowed_move_is_refused_and_changes_nothing(conn, stage):
    rid = new(conn)
    with pytest.raises(ValueError, match="cannot move from received"):
        tracker.set_stage(conn, rid, stage, "tester")
    assert conn.execute("SELECT stage FROM referral").fetchone()[0] == "received"


def test_terminal_stage_cannot_be_left(conn):
    rid = new(conn)
    with conn:
        tracker.set_stage(conn, rid, "declined", "tester")
    with pytest.raises(ValueError):
        tracker.set_stage(conn, rid, "extracted", "tester")


def test_unknown_referral_is_a_lookup_error(conn):
    with pytest.raises(LookupError):
        tracker.set_stage(conn, 999, "extracted", "tester")


def test_hours_and_stalled():
    since = tracker.iso(T0)
    assert tracker.hours_in_stage(since, T0 + timedelta(hours=5)) == 5.0
    assert (
        tracker.is_stalled("received", since, THRESHOLDS, T0 + timedelta(hours=5))
        is True
    )
    assert (
        tracker.is_stalled("received", since, THRESHOLDS, T0 + timedelta(hours=3))
        is False
    )
    assert (
        tracker.is_stalled("placed", since, THRESHOLDS, T0 + timedelta(days=30))
        is False
    )


def test_board_counts_medians_and_stalled(conn):
    a, b, c = new(conn), new(conn), new(conn, T0 + timedelta(hours=8))
    with conn:
        tracker.set_stage(conn, c, "declined", "tester", now=T0 + timedelta(hours=9))
    now = T0 + timedelta(hours=10)
    board = {row["stage"]: row for row in tracker.board(conn, THRESHOLDS, now)}
    assert board["received"]["count"] == 2
    assert board["received"]["median_hours"] == 10.0
    assert board["received"]["stalled"] == [a, b]
    assert board["declined"]["count"] == 1 and board["declined"]["terminal"] is True
    assert board["declined"]["stalled"] == []
    assert board["placed"]["count"] == 0 and board["placed"]["median_hours"] is None
