"""G17: a referral can be withdrawn from any open stage, with a coded reason, who
withdrew it, and the stage it was in. Withdrawn is final and never stalls."""

import html
from datetime import timedelta

import pytest

from kit import outcomes, pipeline, schema, tracker, web


@pytest.fixture
def client(settings, kit_rules):
    app = web.create_app(settings, kit_rules)
    app.config["TESTING"] = True
    return app.test_client()


@pytest.fixture
def rid(conn, settings, kit_rules, sample):
    referral_id, _ = pipeline.ingest_pdf(
        conn, settings, sample("01-clean-orange"), "01-clean-orange.pdf", "upload"
    )
    pipeline.process(conn, settings, kit_rules, referral_id)
    return referral_id


def stage_of(conn, referral_id):
    return conn.execute(
        "SELECT stage FROM referral WHERE id = ?", (referral_id,)
    ).fetchone()[0]


def withdraw(client, referral_id, **fields):
    data = {"stage": "withdrawn", **fields}
    return client.post(f"/referrals/{referral_id}/stage", data=data)


def test_withdrawn_is_a_final_stage_reachable_from_every_open_stage():
    assert "withdrawn" in schema.STAGES and "withdrawn" in schema.TERMINAL
    assert schema.TRANSITIONS["withdrawn"] == ()
    for stage in schema.STAGES:
        if stage not in schema.TERMINAL:
            assert "withdrawn" in schema.TRANSITIONS[stage], stage


def test_withdrawal_without_a_reason_is_refused_and_changes_nothing(client, conn, rid):
    before = stage_of(conn, rid)
    response = withdraw(client, rid, withdrawn_by="hospital")
    assert response.status_code == 400
    assert stage_of(conn, rid) == before
    assert outcomes.latest(conn, rid) is None


def test_withdrawal_without_who_is_refused(client, conn, rid):
    response = withdraw(client, rid, withdraw_reason="patient_declined")
    assert response.status_code == 400
    assert outcomes.latest(conn, rid) is None


def test_an_unknown_reason_code_is_refused(client, conn, rid):
    response = withdraw(client, rid, withdraw_reason="bored", withdrawn_by="rcp")
    assert response.status_code == 400


def test_other_needs_its_text(client, conn, rid):
    response = withdraw(client, rid, withdraw_reason="other", withdrawn_by="rcp")
    assert response.status_code == 400
    response = withdraw(
        client,
        rid,
        withdraw_reason="other",
        withdrawn_by="rcp",
        withdraw_other="Family took him home",
    )
    assert response.status_code == 302


def test_withdrawal_stores_reason_who_and_the_stage_it_left(client, conn, rid):
    before = stage_of(conn, rid)
    response = withdraw(
        client, rid, withdraw_reason="discharged_elsewhere", withdrawn_by="hospital"
    )
    assert response.status_code == 302
    assert stage_of(conn, rid) == "withdrawn"
    saved = outcomes.latest(conn, rid)
    assert saved["stage"] == "withdrawn"
    assert saved["reason_code"] == "discharged_elsewhere"
    assert saved["withdrawn_by"] == "hospital"
    assert saved["from_stage"] == before


def test_nothing_moves_out_of_withdrawn(conn, rid):
    with conn:
        tracker.set_stage(conn, rid, "withdrawn", "test")
    for stage in schema.STAGES:
        with pytest.raises(ValueError):
            tracker.set_stage(conn, rid, stage, "test")


def test_a_withdrawn_referral_never_stalls(conn, rid, kit_rules):
    with conn:
        tracker.set_stage(conn, rid, "withdrawn", "test")
    since = conn.execute(
        "SELECT stage_since FROM referral WHERE id = ?", (rid,)
    ).fetchone()[0]
    later = tracker.utcnow() + timedelta(days=365)
    assert not tracker.is_stalled("withdrawn", since, kit_rules.stages, later)


def test_the_board_shows_a_withdrawn_row(client, conn, rid):
    withdraw(client, rid, withdraw_reason="transport", withdrawn_by="patient")
    page = html.unescape(client.get("/board").get_data(as_text=True))
    assert "<th>Withdrawn</th>" in page


def test_the_form_offers_withdrawal_fields(client, rid):
    page = client.get(f"/referrals/{rid}").get_data(as_text=True)
    assert 'name="withdraw_reason"' in page and 'name="withdrawn_by"' in page
    for code, _ in outcomes.WITHDRAW_REASONS:
        assert f'value="{code}"' in page
    assert '<option value="withdrawn">' in page


def test_summary_counts_withdrawals_by_reason_stage_and_who(client, conn, rid):
    before = stage_of(conn, rid)
    withdraw(client, rid, withdraw_reason="bed", withdrawn_by="rcp")
    summary = outcomes.summary(conn)
    assert summary["withdrawn"] == 1
    assert dict(summary["withdrawn_by_reason"]) == {"bed": 1}
    assert dict(summary["withdrawn_by_stage"]) == {before: 1}
    assert dict(summary["withdrawn_by_who"]) == {"rcp": 1}


def test_status_page_shows_withdrawal_counts_and_no_free_text(client, conn, rid):
    withdraw(
        client,
        rid,
        withdraw_reason="other",
        withdrawn_by="patient",
        withdraw_other="Private detail",
    )
    page = html.unescape(client.get("/admin/status").get_data(as_text=True))
    assert "Withdrawals by reason" in page and "Withdrawals by stage" in page
    assert "Private detail" not in page


def test_declines_and_placements_still_work_as_before(client, conn, rid):
    response = client.post(
        f"/referrals/{rid}/stage",
        data={"stage": "declined", "reason_other": "Client chose another program"},
    )
    assert response.status_code == 302
    saved = outcomes.latest(conn, rid)
    assert saved["stage"] == "declined" and saved["reason_code"] == ""


def test_an_outcome_table_from_before_g17_gains_the_new_columns(conn, rid, client):
    conn.executescript(
        "DROP TABLE IF EXISTS outcome;"
        " CREATE TABLE outcome (id INTEGER PRIMARY KEY, referral_id INTEGER NOT NULL,"
        " stage TEXT NOT NULL, reason_rules_json TEXT NOT NULL DEFAULT '[]',"
        " reason_other TEXT NOT NULL DEFAULT '', program TEXT NOT NULL DEFAULT '',"
        " move_in TEXT NOT NULL DEFAULT '', set_by TEXT NOT NULL, at TEXT NOT NULL);"
    )
    response = withdraw(
        client, rid, withdraw_reason="authorization", withdrawn_by="hospital"
    )
    assert response.status_code == 302
    assert outcomes.latest(conn, rid)["reason_code"] == "authorization"
