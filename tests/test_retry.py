"""A packet whose read failed is retried by the mail poller, within bounds."""

from datetime import timedelta

import pytest

from kit import limits, retry, senders, tracker

T0 = tracker.utcnow().replace(microsecond=0)


@pytest.fixture
def live(make_settings):
    return make_settings(
        EXTRACT_MODE="live", ANTHROPIC_API_KEY="sk-ant-test", KIT_DAILY_LIVE_LIMIT="10"
    )


def failed(conn, source="email", error="Daily request limit reached. Retry tomorrow."):
    rid = tracker.create_referral(conn, source, "a@x.org", "s", T0)
    conn.execute("UPDATE referral SET error = ? WHERE id = ?", (error, rid))
    conn.commit()
    return rid


class Reader:
    """Stands in for pipeline.process; succeeds on the listed attempt numbers."""

    def __init__(self, succeed_on=()):
        self.calls = []
        self.succeed_on = set(succeed_on)

    def __call__(self, conn, settings, rules, rid, now=None):
        self.calls.append(rid)
        ok = len(self.calls) in self.succeed_on
        conn.execute(
            "UPDATE referral SET error = ? WHERE id = ?",
            ("" if ok else "still failing", rid),
        )
        conn.commit()
        return ok


def use_requests(conn, n, at):
    for _ in range(n):
        limits.allow(conn, "live_request", 1000, 86400, at)


def test_a_failed_email_read_is_retried(conn, live, kit_rules):
    rid = failed(conn)
    read = Reader(succeed_on={1})
    out = retry.retry_failed(conn, live, kit_rules, read, now=T0)
    assert read.calls == [rid] and out == [{"id": rid, "try": 1, "ok": True}]
    assert (
        conn.execute("SELECT error FROM referral WHERE id = ?", (rid,)).fetchone()[0]
        == ""
    )


def test_retries_wait_while_the_daily_limit_is_nearly_used(conn, live, kit_rules):
    rid = failed(conn)
    use_requests(conn, 9, T0)  # 9 of 10 = 90%
    read = Reader(succeed_on={1})
    assert retry.retry_failed(conn, live, kit_rules, read, now=T0) == []
    later = T0 + timedelta(hours=25)  # the 24-hour window has moved past them
    assert retry.retry_failed(conn, live, kit_rules, read, now=later)[0]["id"] == rid


def test_a_referral_waits_thirty_minutes_between_tries(conn, live, kit_rules):
    rid = failed(conn)
    read = Reader()
    retry.retry_failed(conn, live, kit_rules, read, now=T0)
    retry.retry_failed(conn, live, kit_rules, read, now=T0 + timedelta(minutes=29))
    assert read.calls == [rid]
    retry.retry_failed(conn, live, kit_rules, read, now=T0 + timedelta(minutes=31))
    assert read.calls == [rid, rid]


def test_after_three_tries_the_error_stays_for_a_person(conn, live, kit_rules):
    rid = failed(conn)
    read = Reader()
    for hour in range(6):
        retry.retry_failed(conn, live, kit_rules, read, now=T0 + timedelta(hours=hour))
    assert read.calls == [rid] * retry.MAX_TRIES == [rid] * 3
    error = conn.execute("SELECT error FROM referral WHERE id = ?", (rid,)).fetchone()[
        0
    ]
    assert error == "still failing"


def test_at_most_a_few_per_pass(conn, live, kit_rules):
    ids = [failed(conn) for _ in range(5)]
    read = Reader()
    retry.retry_failed(conn, live, kit_rules, read, now=T0)
    assert read.calls == ids[: retry.PER_PASS] and retry.PER_PASS == 2


def test_fixtures_mode_never_retries(conn, settings, kit_rules):
    failed(conn)
    read = Reader()
    assert retry.retry_failed(conn, settings, kit_rules, read, now=T0) == []
    assert read.calls == []


def test_only_emailed_packets_that_never_got_read(conn, live, kit_rules):
    failed(conn, source="upload")
    failed(conn, error="")  # no error: nothing to retry
    moved = failed(conn)
    conn.execute("UPDATE referral SET stage = 'clinical_review' WHERE id = ?", (moved,))
    conn.commit()
    read = Reader()
    assert retry.retry_failed(conn, live, kit_rules, read, now=T0) == []


def test_other_tables_are_untouched(conn, live, kit_rules):
    failed(conn)
    senders.hold(conn, "<m>", "x@new.example.org", "s", ["p.pdf"], True, "")
    senders.set_address(conn, "nick@outlook.example", "approved", "Ana")

    def dump():
        skip = {"referral", "auto_retry", "rate_event"}
        names = [
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            if r[0] not in skip and not r[0].startswith("sqlite_")
        ]
        return {
            n: conn.execute(f"SELECT * FROM {n} ORDER BY 1").fetchall() for n in names
        }

    before = dump()
    retry.retry_failed(conn, live, kit_rules, Reader(), now=T0)
    assert dump() == before


def test_the_busy_marker_is_up_while_it_reads(conn, live, kit_rules):
    failed(conn)
    busy = live.data_dir / "intake.busy"
    seen = []

    def read(conn, settings, rules, rid, now=None):
        seen.append(busy.exists())
        return True

    retry.retry_failed(conn, live, kit_rules, read, now=T0)
    assert seen == [True] and not busy.exists()


def test_the_poller_retries_after_each_mail_pass(make_settings, monkeypatch, capsys):
    from kit import mailbox
    from tests.fakeimap import FakeImap

    s = make_settings(INTAKE_IMAP_HOST="mail.example.com")
    calls = []
    monkeypatch.setattr(mailbox.config, "load_settings", lambda: s)
    monkeypatch.setattr(mailbox, "connect", lambda settings: FakeImap([]))
    monkeypatch.setattr(
        mailbox.retry,
        "retry_failed",
        lambda conn, settings, rules: (
            calls.append(1) or [{"id": 7, "try": 2, "ok": False}]
        ),
    )
    assert mailbox.main([]) == 0
    assert calls == [1]
    assert "retried referral 7 (try 2): still failing" in capsys.readouterr().out


def test_a_packet_refused_for_size_is_never_retried(conn, live, kit_rules):
    from kit import extract

    too_big = failed(
        conn, error=extract.TOO_LARGE + " for reading (about 22 MB at most)."
    )
    other = failed(conn)
    read = Reader()
    retry.retry_failed(conn, live, kit_rules, read, now=T0)
    assert read.calls == [other] and too_big not in read.calls


def test_both_size_refusals_carry_the_marker(live, kit_rules):
    """The skip matches a prefix, so both messages must keep starting with it."""
    import pytest as _pytest

    from kit import assess, extract, schema

    big = b"x" * (extract.LIVE_MAX_PDF_BYTES + 1)
    with _pytest.raises(schema.ExtractionError) as read_err:
        extract._live(big, live, client=object())
    with _pytest.raises(schema.ExtractionError) as grade_err:
        assess._live(big, live, kit_rules.criteria, 1, object(), None)
    for err in (read_err, grade_err):
        assert str(err.value).startswith(extract.TOO_LARGE)
