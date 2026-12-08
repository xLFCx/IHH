from datetime import datetime, timedelta, timezone

from kit import limits

T0 = datetime(2026, 10, 17, 9, 0, tzinfo=timezone.utc)


def test_allows_up_to_the_limit_then_refuses(conn):
    assert [limits.allow(conn, "k", 2, 60, T0) for _ in range(3)] == [True, True, False]
    assert limits.used(conn, "k", 60, T0) == 2


def test_window_slides(conn):
    assert limits.allow(conn, "k", 1, 60, T0) is True
    assert limits.allow(conn, "k", 1, 60, T0 + timedelta(seconds=30)) is False
    assert limits.allow(conn, "k", 1, 60, T0 + timedelta(seconds=61)) is True


def test_refused_attempts_do_not_extend_the_wait(conn):
    limits.allow(conn, "k", 1, 60, T0)
    limits.allow(conn, "k", 1, 60, T0 + timedelta(seconds=59))
    assert limits.allow(conn, "k", 1, 60, T0 + timedelta(seconds=61)) is True


def test_keys_are_independent_and_zero_limit_refuses(conn):
    assert limits.allow(conn, "a", 1, 60, T0) is True
    assert limits.allow(conn, "b", 1, 60, T0) is True
    assert limits.allow(conn, "c", 0, 60, T0) is False


def test_old_rows_of_any_key_are_cleared(conn):
    limits.allow(conn, "signin:one-off", 5, 600, T0)
    limits.allow(conn, "other", 5, 600, T0 + timedelta(days=3))
    left = conn.execute("SELECT COUNT(*) FROM rate_event WHERE key = 'signin:one-off'")
    assert left.fetchone()[0] == 0
