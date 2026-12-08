"""G8: a stop request lets the mail poller finish the packet it is reading, then exit.

No real mail server, no network: a fake IMAP server and a fake reader."""

import os
import signal
import threading
import time

import pytest

from kit import mailbox, readqueue, retry, stopping, tracker
from tests.fakeimap import FakeImap


@pytest.fixture(autouse=True)
def clean_stop_flag():
    old = signal.getsignal(signal.SIGTERM)
    stopping.reset()
    yield
    stopping.reset()
    signal.signal(signal.SIGTERM, old)  # never leave a handler on the test runner


@pytest.fixture
def live(make_settings):
    return make_settings(
        EXTRACT_MODE="live",
        ANTHROPIC_API_KEY="dummy",
        KIT_DAILY_LIVE_LIMIT="100",
        INTAKE_IMAP_HOST="mail.example.com",
    )


def test_first_sigterm_asks_politely_second_one_is_the_default():
    stopping.install()
    os.kill(os.getpid(), signal.SIGTERM)  # handled: the test process survives
    assert stopping.requested()
    assert signal.getsignal(signal.SIGTERM) == signal.SIG_DFL  # a second one kills


def test_wait_returns_early_when_a_stop_is_requested():
    assert stopping.wait(0) is False
    stopping.request()
    assert stopping.wait(30) is True  # returns at once, does not sleep 30 s


def test_the_mailbox_pass_finishes_the_current_message_then_stops(
    live, conn, kit_rules, monkeypatch
):
    handled = []

    def handle(conn, settings, rules, raw, process_fn=None, now=None):
        handled.append(raw)
        stopping.request()  # SIGTERM arrives while this message is being read
        return {
            "outcome": "accepted",
            "sender": "a@hospital.example",
            "referral_ids": [1],
            "reason": "",
        }

    monkeypatch.setattr(mailbox, "handle_message", handle)
    imap = FakeImap([b"first message", b"second message"])
    results = mailbox.poll(imap, conn, live, kit_rules)
    assert handled == [b"first message"] and len(results) == 1
    # The finished message was filed; the untouched one is still waiting in the inbox.
    assert list(imap.inbox.values()) == [b"second message"]
    assert b"first message" in imap.folders[live.processed_folder].values()
    assert not (live.data_dir / "intake.busy").exists()


def _failed_email_referral(conn):
    with conn:
        rid = tracker.create_referral(conn, "email", "a@hospital.example", "x")
        conn.execute("UPDATE referral SET error = 'API timed out' WHERE id = ?", (rid,))
    return rid


def test_a_stop_during_the_retry_phase_starts_no_second_retry(live, conn, kit_rules):
    first, second = _failed_email_referral(conn), _failed_email_referral(conn)
    read = []

    def process(conn, settings, rules, rid, now=None):
        read.append(rid)
        stopping.request()

    tried = retry.retry_failed(conn, live, kit_rules, process_fn=process)
    assert read == [first] and [t["id"] for t in tried] == [first]
    assert second not in read


def test_a_stop_during_queued_reads_starts_no_second_read(live, conn, kit_rules):
    with conn:
        a = tracker.create_referral(conn, "upload", "Dana", "a.pdf")
        b = tracker.create_referral(conn, "upload", "Dana", "b.pdf")
    readqueue.enqueue(conn, a)
    readqueue.enqueue(conn, b)
    read = []

    def process(conn, settings, rules, rid, now=None):
        read.append(rid)
        stopping.request()

    assert readqueue.run_queued(conn, live, kit_rules, process_fn=process) == [a]
    assert read == [a] and readqueue.is_queued(conn, b)  # still queued for next time


def test_a_looping_poller_exits_cleanly_after_a_stop(live, monkeypatch, capsys):
    monkeypatch.setattr(mailbox.config, "load_settings", lambda: live)
    monkeypatch.setattr(mailbox, "connect", lambda settings: FakeImap([]))
    monkeypatch.setattr(mailbox.stopping, "install", lambda: None)
    stopping.request()  # e.g. systemctl restart during the first pass
    assert mailbox.main(["--loop", "60"]) == 0  # returns, does not sleep 60 s
    assert "stopping" in capsys.readouterr().out
    assert (live.data_dir / "intake.ok").exists()  # the finished pass still counted


def test_a_one_shot_run_keeps_the_default_sigterm_behaviour(live, monkeypatch):
    monkeypatch.setattr(mailbox.config, "load_settings", lambda: live)
    monkeypatch.setattr(mailbox, "connect", lambda settings: FakeImap([]))
    before = signal.getsignal(signal.SIGTERM)
    assert mailbox.main([]) == 0
    assert signal.getsignal(signal.SIGTERM) == before


def test_a_real_sigterm_ends_the_loop_sleep_at_once():
    stopping.install()
    timer = threading.Timer(0.2, os.kill, (os.getpid(), signal.SIGTERM))
    started = time.monotonic()
    timer.start()
    try:
        assert stopping.wait(5) is True  # the signal, not a call, ended the wait
    finally:
        timer.cancel()
    assert time.monotonic() - started < 2
