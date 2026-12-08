from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from kit import attention, db, senders, status, tracker, web
from tests import admin_account

PASS = "open-sesame-123"


def https(client):
    client.environ_base["wsgi.url_scheme"] = "https"
    return client


# G5: the shared passcode is a coordinator now, so these admin-page tests sign in
# with the named test admin account (tests/admin_account.py).
def signin(client, passcode=admin_account.PASSCODE, name=admin_account.LOGIN):
    return client.post(
        "/signin",
        data={"passcode": passcode, "name": name},
        headers={"CF-Connecting-IP": "203.0.113.9"},
    )


@pytest.fixture
def public(make_settings, kit_rules):
    s = make_settings(
        KIT_PUBLIC="1",
        KIT_EDITOR_PASSCODE=PASS,
        KIT_SECRET_KEY="k" * 40,
        **admin_account.ENV,
    )
    return s, https(web.create_app(s, kit_rules).test_client())


def hold_one(settings):
    conn = db.connect(settings.db_path)
    senders.hold(conn, "<m1@x.org>", "a@x.org", "Referral", ["a.pdf"], 1, "")
    conn.close()


# ---- /healthz stays exactly as it was; /healthz/deep says only ok/degraded ----


def test_plain_healthz_is_unchanged(settings, kit_rules):
    client = web.create_app(settings, kit_rules).test_client()
    reply = client.get("/healthz")
    assert reply.status_code == 200 and reply.get_data(as_text=True) == "ok"


def test_deep_health_reports_names_only(settings, kit_rules):
    client = web.create_app(settings, kit_rules).test_client()
    reply = client.get("/healthz/deep")
    body = reply.get_json()
    assert set(body) == {"status", "checks"}
    assert set(body["checks"]) == {
        "database",
        "mail_poller",
        "notifier",
        "disk",
        "backup",
    }
    assert set(body["checks"].values()) <= {"ok", "fail", "skipped"}
    text = reply.get_data(as_text=True)
    assert str(settings.data_dir) not in text and "GB" not in text


def test_deep_health_is_degraded_when_the_poller_stops(
    make_settings, kit_rules, monkeypatch
):
    monkeypatch.setattr(status, "DEEP_CACHE_SECONDS", -1)  # every call re-checks
    s = make_settings(INTAKE_IMAP_HOST="imap.example.com")
    s.data_dir.mkdir(parents=True, exist_ok=True)
    stale = tracker.utcnow() - timedelta(minutes=30)
    (s.data_dir / "intake.ok").write_text(tracker.iso(stale))
    client = web.create_app(s, kit_rules).test_client()
    reply = client.get("/healthz/deep")
    assert reply.status_code == 503
    assert reply.get_json() == {
        "status": "degraded",
        "checks": {**reply.get_json()["checks"], "mail_poller": "fail"},
    }
    (s.data_dir / "intake.ok").write_text(tracker.iso(tracker.utcnow()))
    assert client.get("/healthz/deep").get_json()["checks"]["mail_poller"] == "ok"


def test_deep_health_never_shows_held_mail(make_settings, kit_rules):
    s = make_settings(KIT_PUBLIC="1", KIT_SECRET_KEY="k" * 40)
    hold_one(s)
    text = web.create_app(s, kit_rules).test_client().get("/healthz/deep").data
    assert b"x.org" not in text and b"held" not in text


# ---- /admin/status ----


def test_status_page_is_admin_only(public):
    s, client = public
    assert client.get("/admin/status").status_code == 403


def test_status_page_for_an_admin(public):
    s, client = public
    assert signin(client).status_code == 302  # shared passcode = admin
    html = client.get("/admin/status").get_data(as_text=True)
    assert "System status" in html and "Health checks" in html
    assert "flask" in html and "Resource entries to re-check" in html


def test_dependencies_compare_pins_with_installed(tmp_path):
    req = tmp_path / "requirements.txt"
    req.write_text("# c\npyyaml==0.0.1\nnot-a-real-package-xyz==1.0\nflask>=1\n")
    deps = {d["name"]: d for d in status.dependencies(req)}
    assert set(deps) == {"pyyaml", "not-a-real-package-xyz"}
    assert deps["pyyaml"]["installed"] and not deps["pyyaml"]["ok"]
    assert deps["not-a-real-package-xyz"]["installed"] is None


def test_the_real_tree_installs_what_it_pins():
    off = [d for d in status.dependencies() if not d["ok"]]
    assert off == []


# ---- the attention list and badge ----


def test_signed_out_pages_carry_no_attention_markup(public):
    s, client = public
    hold_one(s)
    for path in ("/guide", "/signin", "/prompts"):
        html = client.get(path).get_data(as_text=True)
        assert "attention" not in html and "waiting for you" not in html


def test_admin_sees_held_mail_and_coordinator_does_not(public):
    s, client = public
    hold_one(s)
    signin(client)
    html = client.get("/admin/status").get_data(as_text=True)
    assert 'data-key="held_mail"' in html and "1 email is waiting" in html
    visible = attention.for_role(
        [attention.Item("held_mail", "action", "x", "admin.mail", admin_only=True)],
        "coordinator",
    )
    assert visible == []


def test_decided_but_unpolled_mail_is_not_work(conn):
    senders.hold(conn, "<m2@x.org>", "a@x.org", "R", ["a.pdf"], 1, "")
    assert attention.held_count(conn) == 1
    row = senders.pending(conn)[0]
    senders.decide(conn, row["id"], "approve_domain", "Dana")
    assert attention.held_count(conn) == 0


def test_items_on_a_quiet_system(conn, settings, kit_rules):
    quiet = SimpleNamespace(stages=kit_rules.stages, resources=[])
    assert attention.items(conn, settings, quiet) == []


def test_stalled_and_intake_items(conn, settings, kit_rules):
    now = tracker.utcnow()
    old = tracker.iso(now - timedelta(days=10))
    with conn:
        conn.execute(
            "INSERT INTO referral (created_at, source, stage, stage_since)"
            " VALUES (?, 'upload', 'received', ?)",
            (old, old),
        )
        for i, outcome in enumerate(("accepted", "accepted", "rejected")):
            conn.execute(
                "INSERT INTO intake_message (message_id, source, sender, subject,"
                " received_at, outcome) VALUES (?, 'email', 's', 'x', ?, ?)",
                (f"m{i}", tracker.iso(now), outcome),
            )
    quiet = SimpleNamespace(stages=kit_rules.stages, resources=[])
    found = {i.key: i for i in attention.items(conn, settings, quiet, now)}
    # The 10-day-old referral also has no hospital contact logged (G22).
    assert set(found) == {"stalled", "intake_new", "intake_rejected", "no_contact"}
    assert "2 referrals received" in found["intake_new"].text
    assert attention.badge_count(list(found.values())) == 3  # news is not counted


def test_resources_to_recheck():
    today = date(2026, 10, 17)
    entries = [
        {"name": "A", "confidence": "high", "verified_date": "2026-10-13"},
        {"name": "B", "confidence": "medium", "verified_date": "2026-10-13"},
        {"name": "C", "confidence": "high", "verified_date": "2025-01-01"},
        {"name": "D", "confidence": "high"},
    ]
    found = {
        r["name"]: r["why"] for r in attention.resources_to_recheck(entries, today)
    }
    assert set(found) == {"B", "C", "D"}
    assert "medium" in found["B"] and "2025-01-01" in found["C"]


def test_backup_check(tmp_path):
    now = tracker.utcnow()
    assert attention.backup_check(now).ok is None  # KIT_BACKUP_DIR unset in tests
    assert attention.backup_check(now, tmp_path / "missing").ok is False
    assert attention.backup_check(now, tmp_path).ok is False
    (tmp_path / "20261017").mkdir()
    assert attention.backup_check(now, tmp_path).ok is True


def test_a_broken_check_does_not_break_pages(public, monkeypatch, caplog):
    s, client = public
    signin(client)

    def boom(*a, **k):
        raise RuntimeError("check failed")

    monkeypatch.setattr(attention, "items", boom)
    with caplog.at_level("ERROR"):
        assert client.get("/guide").status_code == 200
    assert "attention list failed" in caplog.text


# ---- links, intake activity, decisions ----


def test_coordinators_keep_the_line_but_not_admin_links():
    items = [
        attention.Item("system", "problem", "IT has the details.", "status.page"),
        attention.Item("stalled", "action", "2 stalled.", "board"),
    ]
    shown = {i.key: i.endpoint for i in attention.for_role(items, "coordinator")}
    assert shown == {"system": "", "stalled": "board"}
    assert attention.for_role(items, "admin") == items


def test_unlinked_items_render_as_plain_text(settings, kit_rules):
    app = web.create_app(settings, kit_rules)
    item = attention.Item("system", "problem", "IT has the details.", "")
    with app.test_request_context("/"):
        from flask import render_template

        html = render_template("_attention.html", attention=[item])
    assert "IT has the details." in html and "<a " not in html


def _intake(conn, message_id, at, outcome):
    with conn:
        conn.execute(
            "INSERT INTO intake_message (message_id, source, sender, subject,"
            " received_at, outcome) VALUES (?, 'email', 's', 'x', ?, ?)",
            (message_id, at, outcome),
        )


def test_intake_activity_counts_by_pacific_day(conn):
    now = datetime(2026, 10, 17, 19, 0, tzinfo=timezone.utc)  # noon PDT
    _intake(conn, "a", "2026-10-17T18:00:00+00:00", "accepted")
    _intake(conn, "b", "2026-10-17T18:30:00+00:00", "rejected")
    _intake(conn, "c", "2026-10-15T18:00:00+00:00", "accepted")
    senders.hold(conn, "<h@x.org>", "a@x.org", "R", ["a.pdf"], 1, "", now=now)
    days = status.intake_activity(conn, now)
    assert len(days) == 7 and days[0]["day"] == "2026-10-17"
    assert (days[0]["accepted"], days[0]["rejected"], days[0]["held"]) == (1, 1, 1)
    assert days[2]["accepted"] == 1 and days[1]["accepted"] == 0


def test_evening_mail_counts_on_the_pacific_day_it_arrived(conn):
    now = datetime(2026, 10, 18, 3, 0, tzinfo=timezone.utc)  # Oct 17, 8 PM PDT
    _intake(conn, "late", "2026-10-18T02:00:00+00:00", "accepted")  # 7 PM PDT
    days = status.intake_activity(conn, now)
    assert days[0]["day"] == "2026-10-17" and days[0]["accepted"] == 1
    assert "2026-10-18" not in [d["day"] for d in days]


def test_recent_decisions_shows_people_not_the_pipeline(conn):
    rid = tracker.create_referral(conn, "upload", "", "x")
    tracker.set_stage(conn, rid, "extracted", "system")
    tracker.set_stage(conn, rid, "clinical_review", "Dana")
    senders.hold(conn, "<d@x.org>", "a@x.org", "R", ["a.pdf"], 1, "")
    senders.decide(conn, senders.pending(conn)[0]["id"], "approve_domain", "Lee")
    conn.commit()
    found = [(d["actor"], d["what"]) for d in status.recent_decisions(conn)]
    assert ("Dana", "stage: clinical_review") in found
    assert ("Lee", "approve_domain") in found
    assert all(actor not in ("system", "intake") for actor, _ in found)


def test_status_page_shows_activity_and_decisions(public):
    s, client = public
    signin(client)
    html = client.get("/admin/status").get_data(as_text=True)
    assert "Intake, last 7 days" in html and "Recent decisions" in html


def test_read_failures_and_live_usage(make_settings, kit_rules):
    from kit import limits

    s = make_settings(EXTRACT_MODE="live", KIT_DAILY_LIVE_LIMIT="5")
    conn = db.connect(s.db_path)
    quiet = SimpleNamespace(stages=kit_rules.stages, resources=[])
    rid = tracker.create_referral(conn, "upload", "", "x")
    conn.execute("UPDATE referral SET error = 'API error' WHERE id = ?", (rid,))
    conn.commit()
    keys = {i.key: i for i in attention.items(conn, s, quiet)}
    assert "read_failed" in keys and "live_limit" not in keys
    for _ in range(4):
        limits.allow(conn, "live_request", 5, 86400)
    warn = attention.items(conn, s, quiet)[0]
    assert warn.level == "action" and "4 of 5 AI requests" in warn.text
    assert "about 0 packets left today" in warn.text  # (5 - 4) // 3
    limits.allow(conn, "live_request", 5, 86400)
    live = {i.key: i for i in attention.items(conn, s, quiet)}["live_limit"]
    assert live.level == "problem" and live.admin_only
    assert "All 5 AI requests" in live.text
    fixtures = make_settings(KIT_DAILY_LIVE_LIMIT="5")
    assert attention.live_usage_item(conn, fixtures, tracker.utcnow()) is None
    conn.close()


def test_notifier_check(settings):
    now = tracker.utcnow()
    off = attention.notifier_check(settings, now, {})
    assert off.ok is None  # off = skipped, so /healthz/deep stays ok
    on = {"NOTIFY_NTFY_URL": "https://ntfy.example.com/t"}  # a channel = expected up
    assert attention.notifier_check(settings, now, on).ok is False  # no heartbeat
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    (settings.data_dir / "notify.ok").write_text(tracker.iso(now))
    assert attention.notifier_check(settings, now, on).ok is True
    stale = tracker.iso(now - timedelta(minutes=20))
    (settings.data_dir / "notify.ok").write_text(stale)
    assert attention.notifier_check(settings, now, on).ok is False


def test_a_busy_poller_is_alive_until_it_is_stuck(make_settings):
    s = make_settings(INTAKE_IMAP_HOST="imap.example.com")
    s.data_dir.mkdir(parents=True, exist_ok=True)
    now = tracker.utcnow()
    (s.data_dir / "intake.ok").write_text(tracker.iso(now - timedelta(minutes=40)))
    assert attention.poller_check(s, now).ok is False  # long pass, no marker
    busy = s.data_dir / "intake.busy"
    busy.write_text(tracker.iso(now - timedelta(minutes=3)))
    assert attention.poller_check(s, now).ok is True  # reading
    busy.write_text(tracker.iso(now - timedelta(minutes=25)))
    assert attention.poller_check(s, now).ok is False  # stuck or died mid-pass
    busy.unlink()
    (s.data_dir / "intake.ok").write_text(tracker.iso(now))
    assert attention.poller_check(s, now).ok is True  # idle and healthy


# ---- senders today, thresholds ----


def test_senders_today_counts_each_message_once(conn):
    now = datetime(2026, 10, 17, 19, 0, tzinfo=timezone.utc)  # noon PDT
    morning = datetime(2026, 10, 17, 16, 0, tzinfo=timezone.utc)  # 9 AM PDT
    yesterday = "2026-10-17T05:00:00+00:00"  # Oct 16, 10 PM PDT
    # held this morning, released later today: one message, counted once
    senders.hold(conn, "<r@a.org>", "Nurse@A.org", "S1", ["a.pdf"], 1, "", now=morning)
    _intake(conn, "<r@a.org>", "2026-10-17T18:00:00+00:00", "accepted")
    conn.execute("UPDATE intake_message SET sender = 'nurse@a.org'")
    senders.resolve(conn, "<r@a.org>", "accepted")
    # still held
    senders.hold(conn, "<w@a.org>", "nurse@a.org", "S2", ["b.pdf"], 1, "", now=morning)
    # straight through, and refused
    _intake(conn, "<x@b.org>", "2026-10-17T17:00:00+00:00", "accepted")
    _intake(conn, "<y@b.org>", "2026-10-17T17:30:00+00:00", "rejected")
    # arrived yesterday Pacific: not today
    _intake(conn, "<z@b.org>", yesterday, "accepted")
    conn.commit()
    rows = {r["sender"]: r for r in status.senders_today(conn, now)}
    a = rows["nurse@a.org"]
    assert (a["received"], a["accepted"], a["released"], a["held"]) == (2, 1, 1, 1)
    b = rows["s"]  # _intake's sender
    assert (b["received"], b["accepted"], b["rejected"]) == (2, 1, 1)
    assert sum(r["received"] for r in rows.values()) == 4


def test_uploads_are_labelled_by_who_uploaded(conn):
    now = datetime(2026, 10, 17, 19, 0, tzinfo=timezone.utc)
    with conn:
        conn.execute(
            "INSERT INTO intake_message (message_id, source, sender, subject,"
            " received_at, outcome) VALUES ('u1', 'upload', 'Dana', 'f.pdf', ?, 'accepted')",
            ("2026-10-17T18:00:00+00:00",),
        )
    assert [r["sender"] for r in status.senders_today(conn, now)] == ["upload by dana"]


def test_status_page_shows_senders_and_thresholds_without_subjects(public):
    s, client = public
    conn = db.connect(s.db_path)
    senders.hold(conn, "<p@a.org>", "nurse@a.org", "PATIENT JANE DOE", ["a.pdf"], 1, "")
    conn.close()
    signin(client)
    html = client.get("/admin/status").get_data(as_text=True)
    assert "Senders today" in html and "nurse@a.org" in html
    assert "PATIENT JANE DOE" not in html  # counts only, never subjects
    assert "Placeholder values; RCP to confirm" in html
    assert "rules/stages.yaml" in html and "Needs info" in html


# ---- review fixes: future/naive stamps, checks that raise, unopenable DB ----


def test_a_future_heartbeat_is_not_healthy(make_settings):
    s = make_settings(INTAKE_IMAP_HOST="imap.example.com")
    s.data_dir.mkdir(parents=True, exist_ok=True)
    now = tracker.utcnow()
    (s.data_dir / "intake.ok").write_text(tracker.iso(now + timedelta(days=2)))
    check = attention.poller_check(s, now)
    assert check.ok is False and "future" in check.detail
    (s.data_dir / "intake.busy").write_text(tracker.iso(now + timedelta(hours=1)))
    assert attention.poller_check(s, now).ok is False
    (s.data_dir / "intake.busy").write_text(tracker.iso(now + timedelta(seconds=30)))
    assert attention.poller_check(s, now).ok is True  # small skew is fine


def test_a_heartbeat_without_an_offset_is_read_as_utc(make_settings):
    s = make_settings(INTAKE_IMAP_HOST="imap.example.com")
    s.data_dir.mkdir(parents=True, exist_ok=True)
    now = tracker.utcnow()
    naive = (now - timedelta(minutes=1)).replace(tzinfo=None).isoformat()
    (s.data_dir / "intake.ok").write_text(naive)
    assert attention.poller_check(s, now).ok is True


def test_a_check_that_raises_degrades_instead_of_500(settings, kit_rules, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("secret detail /var/data")

    monkeypatch.setattr(attention, "disk_check", boom)
    reply = web.create_app(settings, kit_rules).test_client().get("/healthz/deep")
    assert reply.status_code == 503
    assert reply.get_json()["checks"]["disk"] == "fail"
    assert b"secret detail" not in reply.data and b"/var/data" not in reply.data


def test_an_unopenable_database_reports_database_fail(settings, kit_rules, monkeypatch):
    from kit import appctx

    def cannot_open():
        raise OSError("disk I/O error")

    app = web.create_app(settings, kit_rules)
    monkeypatch.setattr(appctx, "conn", cannot_open)
    reply = app.test_client().get("/healthz/deep")
    assert reply.status_code == 503
    assert reply.get_json()["checks"]["database"] == "fail"


def test_backup_dir_is_read_at_check_time(tmp_path, monkeypatch):
    now = tracker.utcnow()
    monkeypatch.delenv("KIT_BACKUP_DIR", raising=False)
    assert attention.backup_check(now).ok is None
    (tmp_path / "20261017").mkdir()
    monkeypatch.setenv("KIT_BACKUP_DIR", str(tmp_path))
    assert attention.backup_check(now).ok is True


def test_deep_health_reuses_a_recent_answer(settings, kit_rules, monkeypatch):
    calls = []
    real = status.all_checks

    def counted(*a):
        calls.append(1)
        return real(*a)

    monkeypatch.setattr(status, "all_checks", counted)
    client = web.create_app(settings, kit_rules).test_client()
    first = client.get("/healthz/deep")
    second = client.get("/healthz/deep")
    assert len(calls) == 1 and first.get_json() == second.get_json()
    monkeypatch.setattr(status, "DEEP_CACHE_SECONDS", -1)
    client.get("/healthz/deep")
    assert len(calls) == 2


# ---- the stalled link must go somewhere (op bug: on /board it reloaded /board) ----


def _stall(conn, n):
    old = tracker.iso(tracker.utcnow() - timedelta(days=10))
    ids = []
    with conn:
        for _ in range(n):
            cur = conn.execute(
                "INSERT INTO referral (created_at, source, stage, stage_since)"
                " VALUES (?, 'upload', 'received', ?)",
                (old, old),
            )
            ids.append(cur.lastrowid)
    return ids


def _attention_links(html):
    import re

    section = html.split('class="attention"', 1)[1].split("</section>", 1)[0]
    return re.findall(r'data-key="(\w+)">\s*<a href="([^"]+)"', section)


@pytest.mark.parametrize("count", [1, 2])
def test_the_stalled_link_on_the_board_is_never_the_bare_board(public, count):
    s, client = public
    conn = db.connect(s.db_path)
    ids = _stall(conn, count)
    conn.close()
    signin(client)
    links = dict(_attention_links(client.get("/board").get_data(as_text=True)))
    assert links["stalled"] != "/board"
    if count == 1:
        assert links["stalled"] == f"/referrals/{ids[0]}"
    else:
        assert links["stalled"] == "/board#stalled"


# ---- G6: held mail age and overdue ----


def test_held_mail_shows_its_age_and_turns_overdue(conn, settings, kit_rules):
    now = tracker.utcnow()
    senders.hold(
        conn,
        "<o@x.org>",
        "a@x.org",
        "R",
        ["a.pdf"],
        1,
        "",
        now=now - timedelta(hours=3),
    )
    senders.hold(
        conn,
        "<n@x.org>",
        "a@x.org",
        "R",
        ["a.pdf"],
        1,
        "",
        now=now - timedelta(minutes=20),
    )
    overdue = attention.held_overdue(conn, now, 2)
    assert [r["held_at"] for r in overdue] == [tracker.iso(now - timedelta(hours=3))]
    assert attention.held_overdue(conn, now, 4) == []
    item = {i.key: i for i in attention.items(conn, settings, kit_rules, now)}[
        "held_mail"
    ]
    assert item.level == "problem" and "oldest waiting 3 h" in item.text
    assert "1 overdue: past 2 hours" in item.text


def test_held_mail_within_the_limit_is_an_action_not_a_problem(
    conn, settings, kit_rules
):
    now = tracker.utcnow()
    senders.hold(
        conn,
        "<f@x.org>",
        "a@x.org",
        "R",
        ["a.pdf"],
        1,
        "",
        now=now - timedelta(minutes=30),
    )
    item = {i.key: i for i in attention.items(conn, settings, kit_rules, now)}[
        "held_mail"
    ]
    assert item.level == "action" and "oldest waiting 30 min" in item.text
    assert "overdue" not in item.text


def test_coordinators_see_held_mail_linked_to_their_approval_page(
    conn, settings, kit_rules
):
    senders.hold(conn, "<c@x.org>", "a@x.org", "R", ["a.pdf"], 1, "")
    found = attention.for_role(
        attention.items(conn, settings, kit_rules), "coordinator"
    )
    held = {i.key: i for i in found}["held_mail"]
    assert held.endpoint == "held_mail.held"  # G6: coordinators approve at /mail/held


def test_held_mail_is_split_by_role(conn, settings, kit_rules):
    senders.hold(conn, "<v@x.org>", "a@x.org", "R", ["a.pdf"], 1, "")  # verified
    senders.hold(conn, "<u@x.org>", "b@y.org", "R", ["a.pdf"], 0, "no DKIM")
    found = attention.items(conn, settings, kit_rules)
    admin = {i.key: i for i in attention.for_role(found, "admin")}["held_mail"]
    coord = {i.key: i for i in attention.for_role(found, "coordinator")}["held_mail"]
    assert admin.endpoint == "admin.mail" and "2 emails are" in admin.text
    assert coord.endpoint == "held_mail.held" and "1 email is" in coord.text
    assert [i.key for i in attention.for_role(found, "admin")].count("held_mail") == 1


def test_reads_stuck_in_the_queue_raise_a_problem(
    conn, settings, kit_rules, monkeypatch
):
    from kit import readqueue

    monkeypatch.setattr(readqueue, "waiting", lambda conn, now=None: [7])
    item = {i.key: i for i in attention.items(conn, settings, kit_rules)}[
        "read_waiting"
    ]
    assert item.level == "problem" and item.args == (("rid", 7),)
    assert "mail checker may be down" in item.text
