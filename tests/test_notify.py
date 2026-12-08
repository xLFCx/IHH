import json
import os
import re
import smtplib
import urllib.request
from datetime import datetime, timedelta, timezone

import pytest

from kit import auth, db, notify, senders, tracker, web
from kit import notify_channels as channels

NOW = datetime(2026, 10, 17, 18, 0, tzinfo=timezone.utc)
NTFY = {"NOTIFY_NTFY_URL": "https://ntfy.example.com/staff"}
BEFORE = NOW - timedelta(minutes=5)
PASS = "open-sesame-123"


class Wire:
    """Stands in for every HTTP call. Records; answers with the queued replies."""

    def __init__(self):
        self.calls = []
        self.replies = []

    def __call__(self, url, body, headers):
        self.calls.append({"url": url, "body": body, "headers": headers})
        reply = self.replies.pop(0) if self.replies else (200, b"{}")
        if isinstance(reply, Exception):
            raise reply
        return reply


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("a test tried to reach the network")

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    monkeypatch.setattr(channels, "http_post", refuse)


@pytest.fixture
def wire(monkeypatch):
    w = Wire()
    monkeypatch.setattr(channels, "http_post", w)
    return w


def new_referral(conn, subject="", sender="", source="email", at=NOW):
    with conn:
        return tracker.create_referral(conn, source, sender, subject, at)


def move(conn, rid, stage, at=NOW, actor="system"):
    with conn:
        tracker.set_stage(conn, rid, stage, actor, "", at)


def turn_on(conn, *names, at=BEFORE, **events):
    notify.set_switch(conn, notify.MASTER, "Dana", on=True, now=at)
    for name in names:
        notify.set_switch(conn, name, "Dana", on=True, events=events.get(name), now=at)


def first_pump(conn, env, kit_rules, at=NOW, on=("ntfy", "email", "sms", "webhook")):
    """Switch the given channels on, then a first pass that only records where
    history ends."""
    turn_on(conn, *on)
    assert notify.pump(conn, env, kit_rules, at)["queued"] == 0


# ---- off by default ----


def test_every_switch_starts_off(conn):
    state = notify.switches(conn)
    assert set(state) == {"master", "ntfy", "ntfy_it", "email", "sms", "webhook"}
    assert not any(s["on"] for s in state.values())
    assert state["sms"]["events"] == "action" and state["email"]["events"] == "all"


def test_credentials_but_switches_off_sends_nothing(conn, kit_rules, wire):
    notify.pump(conn, NTFY, kit_rules, BEFORE)
    new_referral(conn)
    assert notify.pump(conn, NTFY, kit_rules, NOW) == {"queued": 1}
    assert wire.calls == []


def test_master_off_stops_every_channel(conn, kit_rules, wire):
    notify.set_switch(conn, "ntfy", "Dana", on=True, now=BEFORE)
    notify.pump(conn, NTFY, kit_rules, BEFORE)
    new_referral(conn)
    notify.pump(conn, NTFY, kit_rules, NOW)
    assert wire.calls == []
    assert notify.channel_states(conn, NTFY)[0]["state"] == "off"


def test_switching_off_stops_the_next_pass_without_a_restart(conn, kit_rules, wire):
    first_pump(conn, NTFY, kit_rules)
    new_referral(conn)
    notify.pump(conn, NTFY, kit_rules, NOW)
    assert len(wire.calls) == 1
    notify.set_switch(conn, "ntfy", "Dana", on=False, now=NOW)
    new_referral(conn, at=NOW + timedelta(seconds=10))
    notify.pump(conn, NTFY, kit_rules, NOW + timedelta(seconds=30))
    assert len(wire.calls) == 1


def test_switching_on_does_not_replay_what_happened_while_off(conn, kit_rules, wire):
    notify.pump(conn, NTFY, kit_rules, BEFORE)
    new_referral(conn, at=NOW - timedelta(minutes=2))  # while off
    turn_on(conn, "ntfy", at=NOW - timedelta(minutes=1))
    rid = new_referral(conn)
    notify.pump(conn, NTFY, kit_rules, NOW)
    assert len(wire.calls) == 1 and f"#{rid}:" in wire.calls[0]["headers"]["Title"]


def test_events_choice_per_channel(conn, kit_rules, wire):
    first_pump(conn, NTFY, kit_rules, on=())
    turn_on(conn, "ntfy", ntfy="action")
    rid = new_referral(conn)
    move(conn, rid, "needs_info")
    notify.pump(conn, NTFY, kit_rules, NOW)
    assert [c["headers"]["Priority"] for c in wire.calls] == ["high"]
    notify.set_switch(conn, "ntfy", "Dana", events="none", now=NOW)
    move(conn, rid, "clinical_review")
    notify.pump(conn, NTFY, kit_rules, NOW + timedelta(minutes=1))
    assert len(wire.calls) == 1


def test_every_change_is_logged_and_bad_ones_refused(conn):
    assert notify.set_switch(conn, "sms", "Dana", on=True, now=NOW)
    assert not notify.set_switch(conn, "sms", "Dana", on=True, now=NOW)  # unchanged
    notify.set_switch(conn, "sms", "Lee", events="all", now=NOW)
    log = notify.switch_log(conn)
    assert [(r["name"], r["old"], r["new"], r["changed_by"]) for r in log] == [
        ("sms", "on, action", "on, all", "Lee"),
        ("sms", "off, action", "on, action", "Dana"),
    ]
    with pytest.raises(notify.SwitchError):
        notify.set_switch(conn, "pager", "Dana", on=True)
    with pytest.raises(notify.SwitchError):
        notify.set_switch(conn, "sms", "Dana", events="everything")


def test_unknown_or_partial_credentials_stay_not_configured(conn):
    env = {"NOTIFY_TWILIO_AUTH_TOKEN": "x", "NOTIFY_SMS_PROVIDER": "twilio"}
    notify.set_switch(conn, notify.MASTER, "Dana", on=True)
    notify.set_switch(conn, "sms", "Dana", on=True)
    states = {r["channel"].name: r["state"] for r in notify.channel_states(conn, env)}
    assert states == {
        "ntfy": "not_configured",
        "ntfy_it": "not_configured",
        "email": "not_configured",
        "sms": "not_configured",
        "webhook": "not_configured",
    }
    assert notify.live_channels(conn, env) == []


def test_runner_with_no_credentials_exits_cleanly_and_says_why(
    monkeypatch, capsys, tmp_path
):
    """Exit 0, not a failure: deploys restart the unit before any credentials exist,
    and a failed unit would page."""
    for key in [k for k in os.environ if k.startswith("NOTIFY_")]:
        monkeypatch.delenv(key)
    monkeypatch.setenv("KIT_DATA_DIR", str(tmp_path))
    assert notify.main(["--once"]) == 0
    assert "No notification channel has credentials" in capsys.readouterr().out
    assert not (tmp_path / "notify.ok").exists()
    assert notify.enabled({}) is False


def test_runner_writes_a_heartbeat_each_pass(monkeypatch, capsys, tmp_path, wire):
    monkeypatch.setenv("KIT_DATA_DIR", str(tmp_path))
    for key, value in NTFY.items():
        monkeypatch.setenv(key, value)
    assert notify.enabled(notify.load_env())
    assert notify.main(["--once"]) == 0
    beat = datetime.fromisoformat((tmp_path / "notify.ok").read_text())
    assert abs((tracker.utcnow() - beat).total_seconds()) < 60
    assert "notify: queued=0" in capsys.readouterr().out
    assert wire.calls == []  # switches are off


# ---- first run: no history blast ----


def test_first_run_starts_at_the_newest_event(conn, kit_rules, wire):
    for _ in range(3):
        rid = new_referral(conn)
        move(conn, rid, "needs_info")
    top = conn.execute("SELECT MAX(id) FROM stage_event").fetchone()[0]
    first_pump(conn, NTFY, kit_rules)
    assert notify._state(conn, "stage_event") == str(top)
    assert wire.calls == []
    rid = new_referral(conn)
    assert notify.pump(conn, NTFY, kit_rules, NOW)["sent"] == 1
    assert f"Referral #{rid}" in wire.calls[0]["headers"]["Title"]


def test_old_held_mail_and_old_errors_are_not_announced(conn, kit_rules, wire):
    senders.hold(conn, "<a@x.org>", "a@x.org", "Referral", "a.pdf", 1, "")
    rid = new_referral(conn)
    with conn:
        conn.execute("UPDATE referral SET error = 'bad' WHERE id = ?", (rid,))
    first_pump(conn, NTFY, kit_rules)
    assert notify.pump(conn, NTFY, kit_rules, NOW).get("sent", 0) == 0


# ---- the workflow events ----


def test_each_stage_becomes_the_right_event(conn, kit_rules, wire):
    first_pump(conn, NTFY, kit_rules)
    rid = new_referral(conn)
    move(conn, rid, "extracted")
    move(conn, rid, "clinical_review")
    move(conn, rid, "accepted", actor="Dana")
    notify.pump(conn, NTFY, kit_rules, NOW)
    events = [
        r["event"]
        for r in conn.execute("SELECT event FROM notify_outbox ORDER BY event_key")
    ]
    assert sorted(events) == sorted(
        ["intake_received", "packet_processed", "approval_needed", "decision_recorded"]
    )
    assert len(wire.calls) == 4
    priorities = {c["headers"]["Title"]: c["headers"]["Priority"] for c in wire.calls}
    assert priorities[
        f"Recuperative Care Intake: Referral #{rid}: Ready for clinical review and approval"
    ] == ("high")


def test_each_new_held_email_alerts_once_on_every_action_channel(
    conn, kit_rules, wire, fake_smtp
):
    """G6: held mail must reach people who are not looking at /admin/mail, once per
    message, and say nothing about who sent it or what it is about."""
    env = dict(
        NTFY,
        NOTIFY_EMAIL_TO="staff@example.org",
        NOTIFY_EMAIL_FROM="intake@example.org",
        NOTIFY_SMTP_HOST="smtp.example.org",
    )
    first_pump(conn, env, kit_rules, on=())
    turn_on(conn, "ntfy", "email", email="action")
    sender, subject = "rn.casey@stmarys-hosp.example", "Referral Jane Q Doe DOB 1950"
    senders.hold(conn, "<h1@x>", sender, subject, ["jdoe.pdf"], 1, "", now=NOW)
    senders.hold(
        conn, "<h1@x>", sender, subject, ["jdoe.pdf"], 1, "", now=NOW
    )  # re-poll
    for minutes in (0, 1, 5):
        notify.pump(conn, env, kit_rules, NOW + timedelta(minutes=minutes))
    assert len(wire.calls) == 1 and len(fake_smtp) == 1  # once, on both channels
    ntfy, mail = wire.calls[0], fake_smtp[0]
    assert ntfy["headers"]["Priority"] == "high"  # the "needs a person" class
    assert ntfy["headers"].get("Click", "") == ""  # no base URL set in this test
    sent = (
        ntfy["body"].decode()
        + json.dumps(ntfy["headers"])
        + mail["Subject"]
        + mail.get_content()
    )
    assert "sender needs approval" in sent
    for private in ("casey", "stmarys", "Jane", "Doe", "1950", "jdoe"):
        assert private not in sent
    # A second message is a second alert; one already decided by the next pass is not.
    senders.hold(conn, "<h2@x>", "b@y.example", "R", ["b.pdf"], 1, "", now=NOW)
    senders.hold(conn, "<h3@x>", "c@z.example", "R", ["c.pdf"], 1, "", now=NOW)
    with conn:
        conn.execute(
            "UPDATE held_message SET decision = 'reject' WHERE message_id = '<h3@x>'"
        )
    notify.pump(conn, env, kit_rules, NOW + timedelta(minutes=6))
    assert len(wire.calls) == 2 and len(fake_smtp) == 2


def test_held_mail_errors_and_stalled_count(conn, kit_rules, wire):
    first_pump(conn, NTFY, kit_rules)
    senders.hold(conn, "<b@x.org>", "b@x.org", "Referral", "b.pdf", 1, "")
    rid = new_referral(conn, at=NOW - timedelta(days=30))
    with conn:
        conn.execute("UPDATE referral SET error = 'Unreadable' WHERE id = ?", (rid,))
    notify.pump(conn, NTFY, kit_rules, NOW)
    events = {r["event"] for r in conn.execute("SELECT event FROM notify_outbox")}
    assert {"mail_held", "processing_failed", "stalled"} <= events
    links = [c["headers"].get("Click", "") for c in wire.calls]
    assert links == ["", "", ""]  # no NOTIFY_BASE_URL, so no link
    # The same state on the next pass says nothing new.
    before = len(wire.calls)
    notify.pump(conn, NTFY, kit_rules, NOW + timedelta(minutes=1))
    assert len(wire.calls) == before


def test_link_goes_to_the_signed_in_page(conn, kit_rules, wire):
    env = dict(NTFY, NOTIFY_BASE_URL="https://app.example.org/")
    first_pump(conn, env, kit_rules)
    rid = new_referral(conn)
    notify.pump(conn, env, kit_rules, NOW)
    assert (
        wire.calls[0]["headers"]["Click"] == f"https://app.example.org/referrals/{rid}"
    )


def test_no_patient_details_leave_the_system(conn, kit_rules, wire):
    env = dict(
        NTFY,
        NOTIFY_WEBHOOK_URL="https://hooks.example.com/x",
        NOTIFY_WEBHOOK_FORMAT="json",
    )
    first_pump(conn, env, kit_rules)
    rid = new_referral(
        conn, subject="Referral for Jane Q Doe DOB 1950-02-03", sender="rn@hosp.example"
    )
    with conn:
        conn.execute(
            "INSERT INTO field (referral_id, name, value, page, quote, confidence, verified)"
            " VALUES (?, 'patient_name', 'Jane Q Doe', 1, 'Jane Q Doe', 'high', 'yes')",
            (rid,),
        )
    move(conn, rid, "needs_info")
    notify.pump(conn, env, kit_rules, NOW)
    assert len(wire.calls) == 4
    sent = b" ".join(c["body"] + json.dumps(c["headers"]).encode() for c in wire.calls)
    for private in (b"Jane", b"Doe", b"1950", b"hosp.example"):
        assert private not in sent


@pytest.mark.parametrize(
    "webhook_format, sms_provider",
    [
        ("slack", "gateway"),
        ("teams", "twilio"),
        ("json", "vonage"),
        ("teams-legacy", "sns"),
    ],
)
def test_no_patient_details_on_any_channel(
    conn, kit_rules, wire, fake_smtp, webhook_format, sms_provider
):
    """Every channel and every provider shape, with every switch on: a planted name,
    birth date, sender and subject must appear in none of them."""
    env = dict(
        NTFY,
        NOTIFY_BASE_URL="https://app.example.org",
        NOTIFY_EMAIL_TO="staff@example.org",
        NOTIFY_EMAIL_FROM="intake@example.org",
        NOTIFY_SMTP_HOST="smtp.example.org",
        NOTIFY_WEBHOOK_URL="https://hooks.example.com/x",
        NOTIFY_WEBHOOK_FORMAT=webhook_format,
        NOTIFY_SMS_PROVIDER=sms_provider,
        NOTIFY_SMS_TO=(
            "5550100@sms.example.net" if sms_provider == "gateway" else "+15550100"
        ),
        NOTIFY_TWILIO_ACCOUNT_SID="AC1",
        NOTIFY_TWILIO_AUTH_TOKEN="t",
        NOTIFY_TWILIO_FROM="+15550199",
        NOTIFY_VONAGE_API_KEY="k",
        NOTIFY_VONAGE_API_SECRET="s",
        NOTIFY_VONAGE_FROM="RCP",
        NOTIFY_SNS_REGION="us-west-2",
        NOTIFY_AWS_ACCESS_KEY_ID="AKIDEXAMPLE",
        NOTIFY_AWS_SECRET_ACCESS_KEY="secret",
    )
    first_pump(conn, env, kit_rules)
    rid = new_referral(
        conn, subject="Referral for Jane Q Doe DOB 1950-02-03", sender="rn@hosp.example"
    )
    with conn:
        conn.execute(
            "INSERT INTO field (referral_id, name, value, page, quote, confidence, verified)"
            " VALUES (?, 'patient_name', 'Jane Q Doe', 1, 'Jane Q Doe', 'high', 'yes')",
            (rid,),
        )
    move(conn, rid, "needs_info")
    notify.pump(conn, env, kit_rules, NOW)
    sent_by = {
        r["channel"]
        for r in conn.execute(
            "SELECT channel FROM notify_delivery WHERE status = 'sent'"
        )
    }
    assert sent_by == {"ntfy", "email", "sms", "webhook"}  # every channel really sent
    out = [c["body"] + json.dumps(c["headers"]).encode() for c in wire.calls]
    out += [m.as_bytes() for m in fake_smtp]
    sent = b" ".join(out)
    assert f"/referrals/{rid}".encode() in sent  # positive control: content got out
    for private in (b"Jane", b"Doe", b"1950", b"hosp.example"):
        assert private not in sent


def test_overdue_held_email_alerts_once_after_the_threshold(
    conn, kit_rules, wire, monkeypatch
):
    """G6: an email still undecided after attention.HELD_OVERDUE_HOURS alerts once,
    never before, never once decided, and never for what was overdue at first run."""
    hours = kit_rules.stages.held_mail_hours  # the same value the notifier uses
    late = NOW - timedelta(hours=hours, minutes=30)
    sender, subject = "rn.casey@stmarys-hosp.example", "Referral Jane Q Doe DOB 1950"
    senders.hold(conn, "<old@x>", sender, subject, ["a.pdf"], 1, "", now=late)
    first_pump(conn, NTFY, kit_rules)  # <old@x> was overdue already: remembered only
    senders.hold(conn, "<new@x>", sender, subject, ["b.pdf"], 1, "", now=NOW)
    senders.hold(conn, "<gone@x>", sender, subject, ["c.pdf"], 1, "", now=NOW)
    notify.pump(conn, NTFY, kit_rules, NOW + timedelta(minutes=1))
    assert [c["headers"]["Title"] for c in wire.calls] == [
        "Recuperative Care Intake: Email held: sender needs approval"
    ] * 2  # the two new holds, not yet overdue
    with conn:
        conn.execute(
            "UPDATE held_message SET decision = 'reject' WHERE message_id = '<gone@x>'"
        )
    before = len(wire.calls)
    notify.pump(
        conn, NTFY, kit_rules, NOW + timedelta(hours=hours) - timedelta(minutes=1)
    )
    assert len(wire.calls) == before  # not before the threshold
    for minutes in (1, 2, 30):  # past it: once, however many passes
        notify.pump(
            conn, NTFY, kit_rules, NOW + timedelta(hours=hours, minutes=minutes)
        )
    overdue = [c for c in wire.calls[before:]]
    assert len(overdue) == 1  # <new@x> only: not <old@x> (history), not <gone@x>
    call = overdue[0]
    assert call["headers"]["Title"].endswith("Email still waiting for sender approval")
    assert call["headers"]["Priority"] == "high"
    text = call["body"].decode() + json.dumps(call["headers"])
    assert f"over {hours:g} hours" in text
    for private in ("casey", "stmarys", "Jane", "Doe", "1950", ".pdf"):
        assert private not in text


def test_limits_an_admin_sets_change_when_alerts_fire(
    conn, kit_rules, wire, monkeypatch
):
    """G7: the notifier must use the same limits as the Board, not the file's."""
    from kit import attention, stage_limits

    stage_limits.save(conn, {"held_mail_hours": 4, "received": 1}, "Dana", now=NOW)
    first_pump(conn, NTFY, kit_rules)
    senders.hold(conn, "<w@x>", "a@b.example", "R", ["a.pdf"], 1, "", now=NOW)
    notify.pump(conn, NTFY, kit_rules, NOW + timedelta(hours=3))  # past the file's 2
    titles = [c["headers"]["Title"] for c in wire.calls]
    assert not any(
        t.endswith("Email still waiting for sender approval") for t in titles
    )
    notify.pump(conn, NTFY, kit_rules, NOW + timedelta(hours=4, minutes=1))
    late = [c for c in wire.calls if c["headers"]["Title"].endswith("approval")]
    assert len(late) == 1 and b"over 4 hours" in late[0]["body"]
    # Stalls are counted on business hours, so check the limit handed over instead.
    seen = []
    monkeypatch.setattr(
        attention, "stalled_count", lambda c, limits, now: seen.append(limits) or 0
    )
    notify.pump(conn, NTFY, kit_rules, NOW + timedelta(hours=5))
    assert seen and seen[-1]["received"] == 1 and kit_rules.stages["received"] != 1


def test_it_ntfy_topic_is_its_own_channel(conn, kit_rules, wire):
    """The IT topic: off by default, no staff events, system alerts only once its
    toggle is on, and it never borrows the staff topic's address or token."""
    env = dict(
        NTFY,
        NOTIFY_NTFY_TOKEN="staff-token",
        NOTIFY_NTFY_IT_URL="https://ntfy.example.com/it",
        NOTIFY_NTFY_IT_TOKEN="it-token",
    )
    assert notify.switches(conn)["ntfy_it"] == {
        "on": False,
        "events": "none",
        "since": "",
    }
    first_pump(conn, env, kit_rules, on=("ntfy", "ntfy_it"))
    new_referral(conn)
    notify.pump(conn, env, kit_rules, NOW)
    assert [c["url"] for c in wire.calls] == ["https://ntfy.example.com/staff"]
    assert wire.calls[0]["headers"]["Authorization"] == "Bearer staff-token"
    notify.set_system_route(conn, "ntfy_it", True, "Dana", now=BEFORE)
    notify.emit(conn, "system_problem", text="Failing: disk.", key="s1", now=NOW)
    notify.pump(conn, env, kit_rules, NOW + timedelta(minutes=1))
    it = [c for c in wire.calls if c["url"] == "https://ntfy.example.com/it"]
    assert len(it) == 1 and it[0]["headers"]["Authorization"] == "Bearer it-token"
    assert not [
        c for c in wire.calls[1:] if c["url"] == "https://ntfy.example.com/staff"
    ]  # the staff topic's System toggle is off


def test_every_stage_has_an_event():
    """A new stage (like G17's "withdrawn") must not go out silently."""
    from kit import schema

    assert [s for s in schema.STAGES if s not in notify.STAGE_EVENTS] == []


def test_old_activity_after_an_outage_is_not_sent(conn, kit_rules, wire):
    first_pump(conn, NTFY, kit_rules)
    new_referral(conn, at=NOW + timedelta(hours=3))
    tally = notify.pump(conn, NTFY, kit_rules, NOW + timedelta(hours=5))
    assert tally["queued"] == 1 and "sent" not in tally


# ---- never twice ----


def test_two_passes_and_two_processes_send_once(settings, conn, kit_rules, wire):
    first_pump(conn, NTFY, kit_rules)
    new_referral(conn)
    other = db.connect(settings.db_path)
    notify.pump(conn, NTFY, kit_rules, NOW)
    notify.pump(other, NTFY, kit_rules, NOW)
    notify.pump(conn, NTFY, kit_rules, NOW + timedelta(minutes=5))
    other.close()
    assert len(wire.calls) == 1


def test_an_interrupted_send_is_never_repeated(conn, kit_rules, wire):
    first_pump(conn, NTFY, kit_rules)
    new_referral(conn)
    notify.scan(conn, kit_rules, NOW)
    key = conn.execute("SELECT event_key FROM notify_outbox").fetchone()[0]
    assert notify._claim(conn, key, "ntfy", NOW)  # then the process died
    notify.pump(conn, NTFY, kit_rules, NOW + timedelta(minutes=11))
    assert wire.calls == []
    row = conn.execute("SELECT status FROM notify_delivery").fetchone()
    assert row["status"] == "unknown"


def test_a_certain_failure_is_retried_then_given_up(conn, kit_rules, wire):
    first_pump(conn, NTFY, kit_rules)
    new_referral(conn)
    wire.replies = [(503, b""), (503, b""), (503, b""), (200, b"")]
    for minutes in (0, 1, 3, 6, 9, 12):
        notify.pump(conn, NTFY, kit_rules, NOW + timedelta(minutes=minutes))
    row = conn.execute("SELECT status, attempts FROM notify_delivery").fetchone()
    assert (row["status"], row["attempts"]) == ("failed", 3)
    assert len(wire.calls) == 3


def test_an_ambiguous_failure_is_not_retried(conn, kit_rules, wire):
    first_pump(conn, NTFY, kit_rules)
    new_referral(conn)
    wire.replies = [TimeoutError("read timed out")]
    notify.pump(conn, NTFY, kit_rules, NOW)
    notify.pump(conn, NTFY, kit_rules, NOW + timedelta(minutes=5))
    assert len(wire.calls) == 1
    status = conn.execute("SELECT status FROM notify_delivery").fetchone()[0]
    assert status == "unknown"


def test_emit_never_raises(settings, kit_rules):
    conn = db.connect(settings.db_path)
    assert notify.emit(conn, "needs_info", 4, now=NOW)
    assert not notify.emit(conn, "no_such_event")
    conn.close()
    assert notify.emit(conn, "needs_info", 4) is False  # closed connection


# ---- channels ----


def test_suite_blocks_real_smtp():
    with pytest.raises(RuntimeError, match="blocked"):
        smtplib.SMTP("localhost")


def test_email_through_the_blocked_smtp_is_recorded_not_sent(conn, kit_rules):
    env = {
        "NOTIFY_EMAIL_TO": "staff@example.org",
        "NOTIFY_EMAIL_FROM": "intake@example.org",
        "NOTIFY_SMTP_HOST": "smtp.example.org",
    }
    first_pump(conn, env, kit_rules)
    new_referral(conn)
    assert notify.pump(conn, env, kit_rules, NOW)["unknown"] == 1


class FakeSMTP:
    sent: list = []

    def __init__(self, host, port, timeout=None, context=None):
        self.host = host

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self, context=None):
        pass

    def login(self, user, password):
        pass

    def send_message(self, msg):
        FakeSMTP.sent.append(msg)
        return {}


@pytest.fixture
def fake_smtp(monkeypatch):
    FakeSMTP.sent = []
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    return FakeSMTP.sent


def test_email_and_sms_gateway(conn, kit_rules, fake_smtp):
    env = {
        "NOTIFY_BASE_URL": "https://app.example.org",
        "NOTIFY_EMAIL_TO": "a@example.org, b@example.org",
        "NOTIFY_EMAIL_FROM": "intake@example.org",
        "NOTIFY_SMTP_HOST": "smtp.example.org",
        "NOTIFY_SMS_PROVIDER": "gateway",
        "NOTIFY_SMS_TO": "5550100@sms.example.net",
    }
    first_pump(conn, env, kit_rules)
    rid = new_referral(conn)
    move(conn, rid, "needs_info")
    notify.pump(conn, env, kit_rules, NOW)
    # Email gets both events; SMS gets only the one that needs a person.
    to = [m["To"] for m in fake_smtp]
    assert to.count("a@example.org, b@example.org") == 2
    assert to.count("5550100@sms.example.net") == 1
    text = next(m for m in fake_smtp if m["To"].startswith("555")).get_content()
    assert "follow-up" in text and f"/referrals/{rid}" in text and len(text) <= 301


def test_sms_text_is_short_and_keeps_the_link():
    msg = channels.Message(
        "x", "action", "T" * 50, "word " * 200, "https://a.example/r/1"
    )
    text = channels.sms_text(msg)
    assert len(text) <= channels.SMS_MAX and text.endswith("https://a.example/r/1")


def message(link="https://app.example.org/referrals/3"):
    return channels.Message(
        "needs_info", "action", "Referral #3: Missing", "Follow up.", link
    )


def test_ntfy_request(wire):
    channels.Ntfy(
        {"NOTIFY_NTFY_URL": "https://n.example/t", "NOTIFY_NTFY_TOKEN": "tk"}
    ).send(message())
    call = wire.calls[0]
    assert call["url"] == "https://n.example/t"
    assert call["headers"]["Authorization"] == "Bearer tk"
    assert call["headers"]["Click"].endswith("/referrals/3")


@pytest.mark.parametrize("fmt", ["slack", "teams", "teams-legacy", "json"])
def test_webhook_formats(wire, fmt):
    channels.Webhook(
        {"NOTIFY_WEBHOOK_URL": "https://h.example/x", "NOTIFY_WEBHOOK_FORMAT": fmt}
    ).send(message())
    body = json.loads(wire.calls[0]["body"])
    if fmt == "slack":
        assert "Referral #3" in body["text"]
    elif fmt == "teams":
        # The shape a Teams Workflow webhook requires.
        assert body["type"] == "message"
        attachment = body["attachments"][0]
        assert attachment["contentType"] == "application/vnd.microsoft.card.adaptive"
        card = attachment["content"]
        assert card["type"] == "AdaptiveCard"
        assert card["body"][0]["text"] == "Referral #3: Missing"
        assert card["body"][0]["color"] == "Attention"  # an "action" event
        assert card["actions"][0]["url"].endswith("/referrals/3")
    elif fmt == "teams-legacy":
        assert body["@type"] == "MessageCard"
        assert body["potentialAction"][0]["targets"][0]["uri"].endswith("/referrals/3")
    else:
        assert body["event"] == "needs_info" and body["url"].endswith("/referrals/3")


def test_webhook_bad_format_is_a_certain_failure(wire):
    hook = channels.Webhook(
        {"NOTIFY_WEBHOOK_URL": "https://h.example/x", "NOTIFY_WEBHOOK_FORMAT": "irc"}
    )
    with pytest.raises(channels.Undelivered):
        hook.send(message())
    assert wire.calls == []


TWILIO = {
    "NOTIFY_SMS_PROVIDER": "twilio",
    "NOTIFY_SMS_TO": "+15550100,+15550101",
    "NOTIFY_TWILIO_ACCOUNT_SID": "AC123",
    "NOTIFY_TWILIO_AUTH_TOKEN": "secret",
    "NOTIFY_TWILIO_FROM": "+15550199",
}


def test_twilio_request(wire):
    note = channels.Sms(TWILIO).send(message())
    assert note == "2/2 number(s) via twilio"
    call = wire.calls[0]
    assert (
        call["url"] == "https://api.twilio.com/2010-04-01/Accounts/AC123/Messages.json"
    )
    assert call["headers"]["Authorization"].startswith("Basic ")
    assert b"To=%2B15550100" in call["body"] and b"From=%2B15550199" in call["body"]


def test_sms_partial_and_total_failure(wire):
    wire.replies = [(400, b""), (201, b"")]
    assert channels.Sms(TWILIO).send(message()).startswith("1/2")
    wire.replies = [(401, b""), (401, b"")]
    with pytest.raises(channels.Undelivered, match="Twilio answered HTTP 401"):
        channels.Sms(TWILIO).send(message())


def test_vonage_refusal_inside_a_200_is_a_failure(wire):
    env = {
        "NOTIFY_SMS_PROVIDER": "vonage",
        "NOTIFY_SMS_TO": "+15550100",
        "NOTIFY_VONAGE_API_KEY": "k",
        "NOTIFY_VONAGE_API_SECRET": "s",
        "NOTIFY_VONAGE_FROM": "RCP",
    }
    wire.replies = [(200, b'{"messages": [{"status": "4"}]}')]
    with pytest.raises(channels.Undelivered, match="status 4"):
        channels.Sms(env).send(message())
    assert b"to=15550100" in wire.calls[0]["body"]


def test_sns_request_is_signed(wire):
    env = {
        "NOTIFY_SMS_PROVIDER": "sns",
        "NOTIFY_SMS_TO": "+15550100",
        "NOTIFY_SNS_REGION": "us-west-2",
        "NOTIFY_AWS_ACCESS_KEY_ID": "AKIDEXAMPLE",
        "NOTIFY_AWS_SECRET_ACCESS_KEY": "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY",
    }
    channels.Sms(env).send(message())
    call = wire.calls[0]
    assert call["url"] == "https://sns.us-west-2.amazonaws.com/"
    auth = call["headers"]["Authorization"]
    assert auth.startswith("AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/")
    assert "/us-west-2/sns/aws4_request" in auth and "Signature=" in auth
    assert (
        b"Action=Publish" in call["body"] and b"PhoneNumber=%2B15550100" in call["body"]
    )


def test_sigv4_matches_the_aws_reference_example():
    # Expected value computed independently with botocore's SigV4Auth (2026-10-17).
    headers = channels.sigv4_headers(
        "AKIDEXAMPLE",
        "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY",
        "us-east-1",
        "service",
        "example.amazonaws.com",
        b"Param1=value1",
        datetime(2026, 10, 17, 17, 52, 10, tzinfo=timezone.utc),
    )
    assert headers["X-Amz-Date"] == "20261017T175210Z"
    assert headers["Authorization"].endswith(SIGV4_EXPECTED)


SIGV4_EXPECTED = (
    "Signature=97b1da67136be1af2db12505c126b141fd0494d0715809c3931646e64ac67807"
)


def test_unknown_sms_provider_is_not_configured():
    sms = channels.Sms({"NOTIFY_SMS_PROVIDER": "pigeon", "NOTIFY_SMS_TO": "+1"})
    assert not sms.configured and any("pigeon" not in m for m in sms.missing())


ALL_SECRETS = {
    "NOTIFY_NTFY_URL": "https://ntfy.example.com/topic-zz9",
    "NOTIFY_NTFY_TOKEN": "tk_live_zz9",
    "NOTIFY_NTFY_IT_URL": "https://ntfy.example.com/it-zz9",
    "NOTIFY_NTFY_IT_TOKEN": "tk_it_zz9",
    "NOTIFY_EMAIL_TO": "staff-zz9@example.org",
    "NOTIFY_EMAIL_FROM": "from-zz9@example.org",
    "NOTIFY_SMTP_HOST": "smtp-zz9.example.org",
    "NOTIFY_SMTP_PASSWORD": "pw-zz9",
    "NOTIFY_SMS_PROVIDER": "twilio",
    "NOTIFY_SMS_TO": "+15550109",
    "NOTIFY_TWILIO_ACCOUNT_SID": "ACzz9",
    "NOTIFY_TWILIO_AUTH_TOKEN": "auth-zz9",
    "NOTIFY_TWILIO_FROM": "+15550199",
    "NOTIFY_WEBHOOK_URL": "https://hooks.example.com/zz9",
}


def test_no_value_is_ever_described():
    for channel in channels.build(ALL_SECRETS):
        for key, state in channel.describe():
            assert state in ("set", "missing", "not set (optional)"), key


# ---- the admin page ----


# G5: the shared passcode is a coordinator; admin pages need a named admin account.
LOGINS = {
    "admin": ("dana", "Dana", "dana-pass-1234"),
    "coordinator": ("lee", "Lee", "lee-pass-1234"),
}


@pytest.fixture(scope="module")
def account_env():
    return ",".join(
        auth.account_line(login, name, role, pw)
        for role, (login, name, pw) in LOGINS.items()
    )


def signed_in(make_settings, kit_rules, accounts, role="admin"):
    s = make_settings(
        KIT_PUBLIC="1",
        KIT_EDITOR_PASSCODE=PASS,
        KIT_SECRET_KEY="k" * 40,
        KIT_ACCOUNTS=accounts,
    )
    client = web.create_app(s, kit_rules).test_client()
    client.environ_base["wsgi.url_scheme"] = "https"
    login, _, pw = LOGINS[role]
    reply = client.post(
        "/signin",
        data={"passcode": pw, "name": login},
        headers={"CF-Connecting-IP": "203.0.113.9"},
    )
    assert reply.status_code == 302  # positive control: really signed in
    return client


@pytest.fixture
def admin(make_settings, kit_rules, account_env):
    return signed_in(make_settings, kit_rules, account_env)


def test_admin_page_shows_states_and_never_a_value(admin, monkeypatch):
    monkeypatch.setattr(notify, "load_env", lambda env=None: dict(ALL_SECRETS))
    page = admin.get("/admin/notify/").get_data(as_text=True)
    assert "Staff notifications" in page and "Master switch" in page
    assert "zz9" not in page  # not one value, not even a fragment
    assert page.count("Send a test") == 5  # every channel has credentials
    monkeypatch.setattr(notify, "load_env", lambda env=None: {})
    page = admin.get("/admin/notify/").get_data(as_text=True)
    assert "Not configured" in page and "Missing: NOTIFY_NTFY_URL" in page
    assert "Send a test" not in page


def test_admin_switches_take_effect_and_are_logged(admin, make_settings, wire):
    reply = admin.post("/admin/notify/switch", data={"name": "master", "action": "on"})
    assert reply.status_code == 302
    admin.post(
        "/admin/notify/switch", data={"name": "sms", "action": "on", "events": "all"}
    )
    page = admin.get("/admin/notify/").get_data(as_text=True)
    assert "off → on" in page and "off, action → on, all" in page and "Dana" in page
    # Times are shown in Pacific. The log entry is stamped "now", so the zone
    # is PDT or PST depending on the date the suite runs (test_timefmt pins both).
    assert re.search(r"\d{1,2}:\d{2} [AP]M P[DS]T", page)
    assert (
        admin.post(
            "/admin/notify/switch", data={"name": "sms", "events": "loud"}
        ).status_code
        == 400
    )
    assert (
        admin.post(
            "/admin/notify/switch", data={"name": "master", "action": "off"}, csrf=False
        ).status_code
        == 400
    )
    conn = db.connect(make_settings().db_path)
    state = notify.switches(conn)
    conn.close()
    assert state["master"]["on"] and state["sms"] == {
        "on": True,
        "events": "all",
        "since": state["sms"]["since"],
    }


def test_admin_test_button_sends_one_and_is_rate_limited(admin, monkeypatch, wire):
    monkeypatch.setattr(notify, "load_env", lambda env=None: dict(NTFY))
    assert admin.post("/admin/notify/test/ntfy", csrf=False).status_code == 400
    assert wire.calls == []  # no token, no send
    reply = admin.post("/admin/notify/test/ntfy")
    assert reply.status_code == 302 and "result=sent" in reply.headers["Location"]
    assert len(wire.calls) == 1
    assert "Test notification" in wire.calls[0]["headers"]["Title"]
    assert "Dana" in wire.calls[0]["body"].decode()  # who, and nothing about patients
    for _ in range(notify.TESTS_PER_HOUR - 1):
        admin.post("/admin/notify/test/ntfy")
    limited = admin.post("/admin/notify/test/ntfy")
    assert "rate+limited" in limited.headers["Location"]
    assert len(wire.calls) == notify.TESTS_PER_HOUR
    page = admin.get("/admin/notify/?result=rate+limited").get_data(as_text=True)
    assert "Too many tests" in page and "Test notification" in page


def test_test_button_on_an_unconfigured_channel_sends_nothing(admin, wire):
    reply = admin.post("/admin/notify/test/webhook")
    assert "not+configured" in reply.headers["Location"] and wire.calls == []


def test_coordinator_cannot_see_or_switch(make_settings, kit_rules, wire, account_env):
    client = signed_in(make_settings, kit_rules, account_env, role="coordinator")
    assert client.get("/admin/notify/").status_code == 403
    reply = client.post("/admin/notify/switch", data={"name": "master", "action": "on"})
    assert reply.status_code == 403
    conn = db.connect(make_settings().db_path)
    assert not notify.switches(conn)["master"]["on"]
    conn.close()


def test_signed_out_visitor_cannot_see_or_test(make_settings, kit_rules, wire):
    s = make_settings(KIT_PUBLIC="1", KIT_EDITOR_PASSCODE=PASS, KIT_SECRET_KEY="k" * 40)
    client = web.create_app(s, kit_rules).test_client()
    client.environ_base["wsgi.url_scheme"] = "https"
    assert client.get("/admin/notify/").status_code == 403
    assert wire.calls == []


# ---- the staff guide ----


def test_staff_guide_is_for_any_signed_in_staff(make_settings, kit_rules, account_env):
    """Coordinators read it too; signed-out visitors get the sign-in form."""
    s = make_settings(KIT_PUBLIC="1", KIT_EDITOR_PASSCODE=PASS, KIT_SECRET_KEY="k" * 40)
    out = web.create_app(s, kit_rules).test_client()
    out.environ_base["wsgi.url_scheme"] = "https"
    assert out.get("/admin/notify/guide").status_code == 403
    coordinator = signed_in(make_settings, kit_rules, account_env, role="coordinator")
    page = coordinator.get("/admin/notify/guide").get_data(as_text=True)
    assert "Staff notifications: a guide for the RCP team" in page
    for heading in ("What you'll be told about", "What a message looks like"):
        assert heading in page
    assert coordinator.get("/admin/notify/").status_code == 403  # settings stay admin


def test_staff_guide_lists_every_alert_and_no_values(admin, monkeypatch):
    from kit import notify_admin

    staff_events = {e for e in notify.EVENTS if e != "test"}
    assert set(notify_admin.GUIDE_EVENTS) == staff_events  # nothing undocumented
    monkeypatch.setattr(notify, "load_env", lambda env=None: dict(ALL_SECRETS))
    page = admin.get("/admin/notify/guide").get_data(as_text=True)
    for name in staff_events:
        assert notify.EVENTS[name][1] in page
    assert "zz9" not in page  # no setting value, not even a fragment
    assert "2-hour limit" in page  # the live limit, not a hard-coded number
    assert "10 kinds of staff alert: 7 mean a person" in page  # IT alerts not counted
    assert "also 2 IT alerts" in page
    assert "Staff guide" in admin.get("/admin/notify/").get_data(as_text=True)
