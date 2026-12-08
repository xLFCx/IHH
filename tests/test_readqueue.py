"""G11: Upload and Retry queue the read; the mail poller does it, outside gunicorn."""

import io
from datetime import timedelta

import pytest

from kit import db, readqueue, senders, tracker, web

T0 = tracker.utcnow().replace(microsecond=0)


@pytest.fixture
def live(make_settings):
    return make_settings(
        EXTRACT_MODE="live",
        ANTHROPIC_API_KEY="sk-ant-test",
        KIT_DAILY_LIVE_LIMIT="10",
        INTAKE_IMAP_HOST="mail.example.com",
    )


@pytest.fixture
def no_reads_in_requests(monkeypatch):
    """Any read inside a web request fails the test."""
    from kit import pipeline

    def forbidden(*args, **kwargs):
        raise AssertionError("a packet was read inside the web request")

    monkeypatch.setattr(pipeline, "process", forbidden)


def stored(conn, settings, sample):
    from kit import pipeline

    rid, _ = pipeline.ingest_pdf(
        conn, settings, sample("01-clean-orange"), "p.pdf", "upload"
    )
    return rid


class Reader:
    def __init__(self):
        self.calls = []

    def __call__(self, conn, settings, rules, rid, now=None):
        self.calls.append(rid)
        return True


def test_upload_in_live_mode_queues_and_returns_at_once(
    conn, live, kit_rules, sample, no_reads_in_requests
):
    client = web.create_app(live, kit_rules).test_client()
    reply = client.post(
        "/upload",
        data={"packet": (io.BytesIO(sample("01-clean-orange")), "p.pdf")},
        content_type="multipart/form-data",
    )
    assert reply.status_code == 302
    (rid,) = [r[0] for r in conn.execute("SELECT id FROM referral")]
    assert readqueue.is_queued(conn, rid)


def test_retry_in_live_mode_queues_too(
    conn, live, kit_rules, sample, no_reads_in_requests
):
    rid = stored(conn, live, sample)
    client = web.create_app(live, kit_rules).test_client()
    assert client.post(f"/referrals/{rid}/retry").status_code == 302
    assert readqueue.is_queued(conn, rid)


def test_fixtures_mode_still_reads_at_once(conn, settings, kit_rules, sample):
    """Saved results are instant and make no API call: nothing to queue for."""
    rid = stored(conn, settings, sample)
    client = web.create_app(settings, kit_rules).test_client()
    client.post(f"/referrals/{rid}/retry")
    assert not readqueue.is_queued(conn, rid)
    assert (
        conn.execute("SELECT stage FROM referral WHERE id = ?", (rid,)).fetchone()[0]
        != "received"
    )


def test_no_mail_poller_means_no_queue(make_settings, conn, kit_rules, sample):
    s = make_settings(EXTRACT_MODE="live", ANTHROPIC_API_KEY="sk-ant-test")
    assert readqueue.use_queue(s) is False  # nothing would ever empty it


def test_the_poller_reads_what_is_queued(conn, live, kit_rules, sample):
    rid = stored(conn, live, sample)
    readqueue.enqueue(conn, rid, T0)
    read = Reader()
    assert readqueue.run_queued(conn, live, kit_rules, read, now=T0) == [rid]
    assert read.calls == [rid] and not readqueue.is_queued(conn, rid)


def test_two_pollers_never_read_the_same_referral(live, kit_rules, sample, conn):
    rid = stored(conn, live, sample)
    readqueue.enqueue(conn, rid, T0)
    other = db.connect(live.db_path)
    assert readqueue.claim(conn, rid, T0) is True
    assert readqueue.claim(other, rid, T0) is False
    other.close()


def test_a_claim_left_by_a_crashed_poller_is_picked_up_later(
    conn, live, kit_rules, sample
):
    rid = stored(conn, live, sample)
    readqueue.enqueue(conn, rid, T0)
    assert readqueue.claim(conn, rid, T0)
    read = Reader()
    assert (
        readqueue.run_queued(conn, live, kit_rules, read, now=T0 + timedelta(minutes=5))
        == []
    )
    later = T0 + readqueue.STALE_CLAIM + timedelta(minutes=1)
    assert readqueue.run_queued(conn, live, kit_rules, read, now=later) == [rid]


def test_queued_reads_wait_while_the_daily_limit_is_nearly_used(
    conn, live, kit_rules, sample
):
    from kit import limits

    rid = stored(conn, live, sample)
    readqueue.enqueue(conn, rid, T0)
    for _ in range(9):
        limits.allow(conn, "live_request", 1000, 86400, T0)
    read = Reader()
    assert readqueue.run_queued(conn, live, kit_rules, read, now=T0) == []
    assert readqueue.is_queued(conn, rid)


def test_a_waiting_queue_is_reported_when_the_poller_is_down(conn, live, sample):
    rid = stored(conn, live, sample)
    readqueue.enqueue(conn, rid, T0)
    assert readqueue.waiting(conn, now=T0 + timedelta(minutes=5)) == []
    assert readqueue.waiting(conn, now=T0 + timedelta(minutes=11)) == [rid]


def test_the_page_says_queued_and_refreshes(conn, live, kit_rules, sample):
    rid = stored(conn, live, sample)
    readqueue.enqueue(conn, rid, T0)
    html = web.create_app(live, kit_rules).test_client().get(f"/referrals/{rid}")
    text = html.get_data(as_text=True)
    assert "Queued for reading" in text and 'http-equiv="refresh"' in text


def test_other_tables_are_untouched(conn, live, kit_rules, sample):
    rid = stored(conn, live, sample)
    senders.set_address(conn, "nick@outlook.example", "approved", "Ana")

    def dump():
        names = [
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            if r[0] not in ("read_queue",) and not r[0].startswith("sqlite_")
        ]
        return {
            n: conn.execute(f"SELECT * FROM {n} ORDER BY 1").fetchall() for n in names
        }

    readqueue.enqueue(conn, rid, T0)  # creates the table
    readqueue.waiting(conn, now=T0)
    before = dump()
    readqueue.claim(conn, rid, T0)
    assert dump() == before
