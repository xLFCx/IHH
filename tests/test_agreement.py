import re

import pytest

from kit import auth, db, pipeline, tracker, web

PASS = "open-sesame-123"
TICK = "The patient agreed to recuperative care and heard the house rules."


@pytest.fixture
def site(make_settings, kit_rules, sample):
    account = auth.account_line("dana", "Dana", "coordinator", PASS)
    s = make_settings(KIT_PUBLIC="1", KIT_SECRET_KEY="k" * 40, KIT_ACCOUNTS=account)
    conn = db.connect(s.db_path)
    rid, _ = pipeline.ingest_pdf(conn, s, sample("01-clean-orange"), "a.pdf", "upload")
    pipeline.process(conn, s, kit_rules, rid)
    if conn.execute("SELECT stage FROM referral WHERE id = ?", (rid,)).fetchone()[
        0
    ] != ("extracted"):
        tracker.set_stage(conn, rid, "extracted", "test", "")
    tracker.set_stage(conn, rid, "clinical_review", "test", "")
    conn.commit()
    client = web.create_app(s, kit_rules).test_client()
    client.environ_base["wsgi.url_scheme"] = "https"
    yield client, rid, conn
    conn.close()


def token(client, path="/signin"):
    page = client.get(path).get_data(as_text=True)
    return re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)


def signin(client):
    r = client.post(
        "/signin", data={"csrf_token": token(client), "name": "dana", "passcode": PASS}
    )
    assert r.status_code == 302


def rows(conn, rid):
    # Read only: a probe must never create the app's tables.
    found = conn.execute(
        "SELECT name FROM sqlite_master WHERE name = 'patient_agreement'"
    ).fetchone()
    if not found:
        return []
    return [
        tuple(r)
        for r in conn.execute(
            "SELECT agreed, set_by FROM patient_agreement WHERE referral_id = ?"
            " ORDER BY id",
            (rid,),
        )
    ]


def move(client, rid, stage, **extra):
    data = {"csrf_token": token(client, f"/referrals/{rid}"), "stage": stage}
    data.update(extra)
    return client.post(f"/referrals/{rid}/stage", data=data)


def test_the_tick_shows_on_the_referral_page_with_a_soft_warning(site):
    client, rid, _ = site
    signin(client)
    html = client.get(f"/referrals/{rid}").get_data(as_text=True)
    form = html.split('action="/referrals/%d/stage"' % rid, 1)[1].split("</form>", 1)[0]
    assert TICK in form and 'name="agreement_field" value="1"' in form
    assert "Not recorded yet" in form
    assert (
        "Before accepting" in form
    )  # accepted is a next stage and nothing is recorded
    assert 'href="/house-rules"' in form and "House rules sheet: RCP to supply" in form


def test_saving_with_the_tick_records_who_and_shows_it_in_the_history(site):
    client, rid, conn = site
    signin(client)
    r = move(client, rid, "needs_info", agreement_field="1", patient_agreed="1")
    assert r.status_code == 302
    assert rows(conn, rid) == [(1, "Dana")]
    html = client.get(f"/referrals/{rid}").get_data(as_text=True)
    assert "Recorded by Dana" in html
    history = html.split("<h2>History</h2>", 1)[1]
    assert "Patient agreed to recuperative care and heard the house rules · Dana" in (
        history
    )


def test_saving_again_without_a_change_adds_nothing_and_unticking_is_kept(site):
    client, rid, conn = site
    signin(client)
    move(client, rid, "needs_info", agreement_field="1", patient_agreed="1")
    move(client, rid, "clinical_review", agreement_field="1", patient_agreed="1")
    assert rows(conn, rid) == [(1, "Dana")]
    move(client, rid, "needs_info", agreement_field="1")  # box unticked
    assert rows(conn, rid) == [(1, "Dana"), (0, "Dana")]
    html = client.get(f"/referrals/{rid}").get_data(as_text=True)
    assert "Patient agreement marked as not given · Dana" in html


def test_a_refused_save_records_nothing(site):
    client, rid, conn = site
    signin(client)
    # Accepting without the clinical sign-off is refused by G4; the tick must not stick.
    r = move(client, rid, "accepted", agreement_field="1", patient_agreed="1")
    assert r.status_code == 400
    assert rows(conn, rid) == []


def test_accepting_without_the_agreement_still_works(site):
    client, rid, conn = site
    signin(client)
    r = move(
        client,
        rid,
        "accepted",
        agreement_field="1",
        reviewer="Dr Lee",
        clinically_reviewed="1",
    )
    assert r.status_code == 302
    stage = conn.execute("SELECT stage FROM referral WHERE id = ?", (rid,)).fetchone()
    assert stage[0] == "accepted"
    assert rows(conn, rid) == []


def test_a_form_without_the_box_never_records(site):
    client, rid, conn = site
    signin(client)
    assert move(client, rid, "needs_info", patient_agreed="1").status_code == 302
    assert rows(conn, rid) == []


def test_only_an_editor_can_save(site):
    client, rid, conn = site
    r = client.post(
        f"/referrals/{rid}/stage",
        data={
            "csrf_token": token(client),
            "stage": "needs_info",
            "agreement_field": "1",
        },
    )
    assert r.status_code == 403
    assert rows(conn, rid) == []


def test_the_house_rules_page_invents_nothing(site):
    client, _, _ = site
    assert client.get("/house-rules").status_code == 403  # referral area: sign in first
    signin(client)
    html = client.get("/house-rules").get_data(as_text=True)
    main = html.split("<main", 1)[1]
    assert "House rules sheet: RCP to supply" in main
    assert "Nothing here has been written in their place" in main
    assert "<ol" not in main and "<ul" not in main  # no made-up list of rules
