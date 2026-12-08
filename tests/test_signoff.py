"""G4: accepting a referral needs a named clinical reviewer and a 'clinically reviewed' tick."""

import pytest

from kit import db, pipeline, tracker, web

PASS = "open-sesame-123"


@pytest.fixture
def site(make_settings, kit_rules, sample):
    s = make_settings(KIT_PUBLIC="1", KIT_EDITOR_PASSCODE=PASS, KIT_SECRET_KEY="k" * 40)
    conn = db.connect(s.db_path)
    rid, _ = pipeline.ingest_pdf(conn, s, sample("01-clean-orange"), "a.pdf", "upload")
    pipeline.process(conn, s, kit_rules, rid)
    with conn:
        tracker.set_stage(conn, rid, "clinical_review", "test")
    client = web.create_app(s, kit_rules).test_client()
    client.environ_base["wsgi.url_scheme"] = "https"
    reply = client.post("/signin", data={"name": "Dana", "passcode": PASS})
    assert reply.status_code == 302
    yield client, rid, conn
    conn.close()


def move(client, rid, stage, **fields):
    client.get(f"/referrals/{rid}")  # a page view sets the CSRF token
    with client.session_transaction() as sess:
        token = sess["csrf"]
    data = {"csrf_token": token, "stage": stage, **fields}
    return client.post(f"/referrals/{rid}/stage", data=data)


def stage(conn, rid):
    return conn.execute("SELECT stage FROM referral WHERE id = ?", (rid,)).fetchone()[0]


@pytest.mark.parametrize(
    "fields, says",
    [
        ({}, "needs the clinical reviewer"),  # (the page escapes apostrophes)
        ({"reviewer": "Dr. Lee"}, "Tick the box"),
        ({"clinically_reviewed": "1"}, "Enter the name"),
        ({"reviewer": "   ", "clinically_reviewed": "1"}, "Enter the name"),
    ],
)
def test_accept_without_a_full_signoff_is_refused_and_changes_nothing(
    site, fields, says
):
    client, rid, conn = site
    reply = move(client, rid, "accepted", **fields)
    assert reply.status_code == 400
    assert says in reply.get_data(as_text=True)
    assert stage(conn, rid) == "clinical_review"


def test_accept_with_a_signoff_is_stored_and_shown_in_the_history(site):
    client, rid, conn = site
    reply = move(client, rid, "accepted", reviewer="Dr. Lee", clinically_reviewed="1")
    assert reply.status_code == 302
    assert stage(conn, rid) == "accepted"
    row = conn.execute(
        "SELECT r.reviewer, r.confirmed, r.signed_in_as, e.stage FROM stage_review r"
        " JOIN stage_event e ON e.id = r.event_id WHERE e.referral_id = ?",
        (rid,),
    ).fetchone()
    assert tuple(row) == ("Dr. Lee", 1, "Dana", "accepted")
    html = client.get(f"/referrals/{rid}").get_data(as_text=True)
    assert "Clinically reviewed by Dr. Lee" in html


def test_other_moves_need_no_signoff(site):
    client, rid, conn = site
    # (declining has its own required reason, G9, so use another move)
    assert move(client, rid, "needs_info").status_code == 302
    assert stage(conn, rid) == "needs_info"
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name = 'stage_review'"
    ).fetchone()
    assert exists is None  # nothing created when no sign-off was needed


def test_the_form_asks_for_the_signoff_only_when_accepting_is_possible(site):
    client, rid, conn = site
    html = client.get(f"/referrals/{rid}").get_data(as_text=True)
    assert 'name="reviewer"' in html and 'name="clinically_reviewed"' in html
    with conn:
        tracker.set_stage(conn, rid, "needs_info", "test")
    html = client.get(f"/referrals/{rid}").get_data(as_text=True)
    assert 'name="reviewer"' not in html
