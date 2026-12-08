"""Self-contained IT alerts: the watchdog (kit.watchdog) and the System alerts toggle
in kit.notify. No network: HTTP is faked."""

import io
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

import pytest

from kit import attention, notify, watchdog
from kit import notify_channels as channels

NOW = datetime(2026, 10, 17, 21, 0, tzinfo=timezone.utc)
BEFORE = NOW - timedelta(minutes=30)
NTFY = {"NOTIFY_NTFY_URL": "https://ntfy.example.com/it"}


class Wire:
    def __init__(self):
        self.calls = []

    def __call__(self, url, body, headers):
        self.calls.append({"url": url, "body": body, "headers": headers})
        return (200, b"{}")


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


def fail(name="disk", detail="3.1 GB free (4%) on /data/secret-host"):
    return attention.Check(name, False, detail)


def ok(name="disk"):
    return attention.Check(name, True, "fine")


def outbox(conn):
    notify.ensure_schema(conn)
    return conn.execute("SELECT * FROM notify_outbox ORDER BY created_at").fetchall()


def test_one_failed_run_is_not_an_alert_two_are(conn):
    assert watchdog.step(conn, [fail()], NOW) == []
    queued = watchdog.step(conn, [fail()], NOW + timedelta(minutes=5))
    assert queued == [("system_problem", "disk")]
    assert watchdog.step(conn, [fail()], NOW + timedelta(minutes=10)) == []


def test_a_blip_that_clears_says_nothing(conn):
    watchdog.step(conn, [fail()], NOW)
    assert watchdog.step(conn, [ok()], NOW + timedelta(minutes=5)) == []
    assert outbox(conn) == []


def test_recovery_is_announced_once_and_realerts_every_six_hours(conn):
    watchdog.step(conn, [fail()], NOW)
    watchdog.step(conn, [fail()], NOW + timedelta(minutes=5))
    later = NOW + timedelta(hours=6, minutes=6)
    assert watchdog.step(conn, [fail()], later) == [("system_problem", "disk")]
    assert watchdog.step(conn, [ok()], later + timedelta(minutes=5)) == [
        ("system_recovered", "disk")
    ]
    assert watchdog.step(conn, [ok()], later + timedelta(minutes=10)) == []
    events = [r["event"] for r in outbox(conn)]
    assert events == ["system_problem", "system_problem", "system_recovered"]


def test_unchecked_checks_are_neither_failures_nor_recoveries(conn):
    skipped = attention.Check("backup", None, "not configured")
    assert watchdog.step(conn, [skipped], NOW) == []
    assert watchdog.step(conn, [skipped], NOW + timedelta(minutes=5)) == []


def test_messages_carry_check_names_only(conn):
    watchdog.step(conn, [fail()], NOW)
    watchdog.step(conn, [fail()], NOW + timedelta(minutes=5))
    row = outbox(conn)[0]
    assert "disk" in row["text"] and "/admin/status" in row["text"]
    assert "GB" not in row["text"] and "secret-host" not in row["text"]
    assert row["path"] == "/admin/status"


# ---- the System alerts toggle ----


def _turn_on(conn, events="all"):
    notify.set_switch(conn, notify.MASTER, "Dana", on=True, now=BEFORE)
    notify.set_switch(conn, "ntfy", "Dana", on=True, events=events, now=BEFORE)


def _alert(conn):
    watchdog.step(conn, [fail()], NOW)
    watchdog.step(conn, [fail()], NOW + timedelta(minutes=1))


def test_system_alerts_go_nowhere_with_the_toggle_off(conn, wire):
    _turn_on(conn, "all")  # "every update" is every STAFF update
    _alert(conn)
    notify.deliver(conn, NTFY, NOW + timedelta(minutes=2))
    assert wire.calls == []


def test_toggle_on_reaches_a_channel_that_sends_no_staff_events(conn, wire):
    _turn_on(conn, "none")
    notify.set_system_route(conn, "ntfy", True, "Dana", now=BEFORE)
    _alert(conn)
    notify.deliver(conn, NTFY, NOW + timedelta(minutes=2))
    assert len(wire.calls) == 1
    assert "System problem" in wire.calls[0]["headers"]["Title"]


def test_the_master_switch_stops_system_alerts_too(conn, wire):
    _turn_on(conn, "none")
    notify.set_system_route(conn, "ntfy", True, "Dana", now=BEFORE)
    notify.set_switch(conn, notify.MASTER, "Dana", on=False, now=BEFORE)
    _alert(conn)
    notify.deliver(conn, NTFY, NOW + timedelta(minutes=2))
    assert wire.calls == []


def test_toggle_changes_are_logged_and_staff_routes_never_include_system_events(conn):
    assert notify.system_routes(conn)["ntfy"] is False  # off by default
    assert notify.set_system_route(conn, "ntfy", True, "Dana")
    assert not notify.set_system_route(conn, "ntfy", True, "Dana")  # unchanged
    log = notify.switch_log(conn)[0]
    assert (log["old"], log["new"]) == ("system off", "system on")
    for choice in notify.CHOICES:
        assert not notify.routes(choice) & notify.SYSTEM_EVENTS
    with pytest.raises(notify.SwitchError):
        notify.set_system_route(conn, "pager", True, "Dana")


def test_two_processes_delivering_send_once(conn, settings, wire):
    from kit import db

    _turn_on(conn, "none")
    notify.set_system_route(conn, "ntfy", True, "Dana", now=BEFORE)
    _alert(conn)
    other = db.connect(settings.db_path)
    notify.deliver(conn, NTFY, NOW + timedelta(minutes=2))
    notify.deliver(other, NTFY, NOW + timedelta(minutes=2))
    other.close()
    assert len(wire.calls) == 1


# ---- the full pass: web check, delivery without the notifier, heartbeat ----


class FakeOpener:
    def __init__(self, codes):
        self.codes = codes
        self.urls = []

    def __call__(self, request, timeout=None):
        url = request.full_url
        self.urls.append(url)
        code = self.codes.get(url, 200)
        if isinstance(code, Exception):
            raise code
        reply = io.BytesIO(b"ok")
        reply.status = code
        return reply


def test_web_check():
    up = FakeOpener({"http://app/healthz": 200})
    assert watchdog.web_check("http://app/healthz", up).ok is True
    assert watchdog.web_check("", up).ok is None
    down = FakeOpener({"http://app/healthz": urllib.error.URLError("refused")})
    assert watchdog.web_check("http://app/healthz", down).ok is False


def test_run_delivers_itself_and_pings_the_heartbeat(conn, settings, wire, monkeypatch):
    _turn_on(conn, "none")
    notify.set_system_route(conn, "ntfy", True, "Dana", now=BEFORE)
    monkeypatch.setattr(
        attention, "system_checks", lambda s, now: [fail("mail_poller")]
    )
    env = {**NTFY, "KIT_HEARTBEAT_URL": "https://hc.example.com/ping/abc"}
    opener = FakeOpener({})
    first = watchdog.run(conn, settings, env, now=NOW, opener=opener)
    assert first["failing"] == ["mail_poller"] and first["queued"] == []
    second = watchdog.run(
        conn, settings, env, now=NOW + timedelta(minutes=5), opener=opener
    )
    assert second["queued"] == [("system_problem", "mail_poller")]
    assert len(wire.calls) == 1  # delivered with no notifier process running
    assert opener.urls[-1] == "https://hc.example.com/ping/abc/fail"
    monkeypatch.setattr(attention, "system_checks", lambda s, now: [ok("mail_poller")])
    third = watchdog.run(
        conn, settings, env, now=NOW + timedelta(minutes=10), opener=opener
    )
    assert third["queued"] == [("system_recovered", "mail_poller")]
    assert opener.urls[-1] == "https://hc.example.com/ping/abc"
    assert len(wire.calls) == 2


def test_cli_exit_status(monkeypatch, tmp_path):
    from tools import watchdog as cli

    monkeypatch.setenv("KIT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(attention, "system_checks", lambda s, now: [ok()])
    assert cli.main([]) == 0
    monkeypatch.setattr(attention, "system_checks", lambda s, now: [fail()])
    assert cli.main([]) == 0  # the pass ran; a systemd timer unit must not go "failed"
    assert cli.main(["--exit-nonzero-on-failure"]) == 1
    bad = tmp_path / "loose.env"
    bad.write_text("X=1\n")
    bad.chmod(0o644)  # readable by others: the settings loader refuses it
    assert cli.main(["--env-file", str(bad)]) == 2


def test_turning_system_alerts_on_does_not_replay_older_ones(conn, wire):
    _turn_on(conn, "none")
    _alert(conn)  # queued at NOW, before the toggle
    notify.set_system_route(conn, "ntfy", True, "Dana", now=NOW + timedelta(minutes=3))
    notify.deliver(conn, NTFY, NOW + timedelta(minutes=4))
    assert wire.calls == []
    watchdog.step(conn, [fail()], NOW + timedelta(hours=6, minutes=2))  # re-alert
    notify.deliver(conn, NTFY, NOW + timedelta(hours=6, minutes=3))
    assert len(wire.calls) == 1


def test_the_events_table_labels_system_alerts_it(make_settings, kit_rules):
    from kit import web
    from tests import admin_account

    s = make_settings(KIT_PUBLIC="1", KIT_SECRET_KEY="k" * 40, **admin_account.ENV)
    client = web.create_app(s, kit_rules).test_client()
    client.environ_base["wsgi.url_scheme"] = "https"
    client.post(
        "/signin", data=admin_account.FORM, headers={"CF-Connecting-IP": "203.0.113.13"}
    )
    html = client.get("/admin/notify/").get_data(as_text=True)
    row = html.split("<code>system_problem</code>", 1)[1].split("</tr>", 1)[0]
    assert '<span class="badge">IT</span>' in row
    assert "System alerts for IT" in html
