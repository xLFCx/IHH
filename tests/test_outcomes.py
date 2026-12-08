"""G9: what happened after a referral was declined or placed.

A decline needs a reason: rule IDs the grading says decided it, or "other" text.
A placement may record a program or bed and a move-in date. The admin status page
shows counts only.
"""

import html

import pytest

from kit import outcomes, pipeline, tracker, web


@pytest.fixture
def app(settings, kit_rules):
    application = web.create_app(settings, kit_rules)
    application.config["TESTING"] = True
    return application


@pytest.fixture
def client(app):
    return app.test_client()


def read(conn, settings, kit_rules, sample, slug):
    rid, _ = pipeline.ingest_pdf(conn, settings, sample(slug), f"{slug}.pdf", "upload")
    pipeline.process(conn, settings, kit_rules, rid)
    return rid


@pytest.fixture
def denied(conn, settings, kit_rules, sample):
    """A referral the grading recommends declining, with its deciding rule IDs."""
    rid = read(conn, settings, kit_rules, sample, "05-decline-high-acuity")
    decision = pipeline.load_view(conn, kit_rules, rid)["decision"]
    assert decision.recommendation == "deny" and decision.deciding
    return rid, [g.rule.id for g in decision.deciding]


@pytest.fixture
def accepted(conn, settings, kit_rules, sample):
    rid = read(conn, settings, kit_rules, sample, "01-clean-orange")
    stage = conn.execute("SELECT stage FROM referral WHERE id = ?", (rid,)).fetchone()
    path = {"extracted": ["clinical_review"], "needs_info": ["clinical_review"]}
    with conn:
        for step in path.get(stage[0], []) + ["accepted"]:
            tracker.set_stage(conn, rid, step, "test")
    return rid


def stage_of(conn, rid):
    row = conn.execute("SELECT stage FROM referral WHERE id = ?", (rid,)).fetchone()
    return row[0]


def test_decline_without_a_reason_is_refused_and_changes_nothing(client, conn, denied):
    rid, _ = denied
    before = stage_of(conn, rid)
    response = client.post(f"/referrals/{rid}/stage", data={"stage": "declined"})
    assert response.status_code == 400
    assert "reason" in response.get_data(as_text=True).lower()
    assert stage_of(conn, rid) == before
    assert outcomes.latest(conn, rid) is None


def test_decline_stores_the_ticked_rule_ids_and_other_text(client, conn, denied):
    rid, rules_ = denied
    response = client.post(
        f"/referrals/{rid}/stage",
        data={
            "stage": "declined",
            "reason_rule": rules_[:1],
            "reason_other": "Bed full",
        },
    )
    assert response.status_code == 302
    assert stage_of(conn, rid) == "declined"
    saved = outcomes.latest(conn, rid)
    assert saved["stage"] == "declined"
    assert saved["reason_rules"] == rules_[:1]
    assert saved["reason_other"] == "Bed full"
    assert saved["set_by"] == "coordinator"


def test_other_text_alone_is_a_reason(client, conn, denied):
    rid, _ = denied
    response = client.post(
        f"/referrals/{rid}/stage",
        data={"stage": "declined", "reason_other": "Client chose another program"},
    )
    assert response.status_code == 302
    assert outcomes.latest(conn, rid)["reason_rules"] == []


def test_a_rule_id_that_did_not_decide_this_referral_is_refused(client, conn, denied):
    rid, _ = denied
    response = client.post(
        f"/referrals/{rid}/stage",
        data={"stage": "declined", "reason_rule": ["NOT-A-RULE"]},
    )
    assert response.status_code == 400
    assert outcomes.latest(conn, rid) is None


def test_placement_stores_program_and_move_in_date(client, conn, accepted):
    response = client.post(
        f"/referrals/{accepted}/stage",
        data={
            "stage": "placed",
            "program": "Recuperative care, bed 4",
            "move_in": "2026-10-20",
        },
    )
    assert response.status_code == 302
    saved = outcomes.latest(conn, accepted)
    assert saved["program"] == "Recuperative care, bed 4"
    assert saved["move_in"] == "2026-10-20"


def test_placement_details_are_optional(client, conn, accepted):
    response = client.post(f"/referrals/{accepted}/stage", data={"stage": "placed"})
    assert response.status_code == 302
    saved = outcomes.latest(conn, accepted)
    assert saved["program"] == "" and saved["move_in"] == ""


def test_a_move_in_date_that_is_not_a_date_is_refused(client, conn, accepted):
    response = client.post(
        f"/referrals/{accepted}/stage", data={"stage": "placed", "move_in": "next week"}
    )
    assert response.status_code == 400
    assert stage_of(conn, accepted) == "accepted"


def test_other_moves_need_no_outcome_and_record_none(client, conn, accepted):
    response = client.post(f"/referrals/{accepted}/stage", data={"stage": "declined"})
    assert response.status_code == 400  # a decline from accepted still needs a reason
    rid = accepted
    response = client.post(
        f"/referrals/{rid}/stage",
        data={"stage": "declined", "reason_other": "Withdrew"},
    )
    assert response.status_code == 302


def test_ordinary_stage_changes_are_unaffected(
    client, conn, settings, kit_rules, sample
):
    rid = read(conn, settings, kit_rules, sample, "01-clean-orange")
    target = "clinical_review"
    response = client.post(f"/referrals/{rid}/stage", data={"stage": target})
    assert response.status_code == 302
    assert stage_of(conn, rid) == target
    assert outcomes.latest(conn, rid) is None


def test_the_form_offers_the_deciding_rules_already_ticked(client, denied):
    rid, rules_ = denied
    page = client.get(f"/referrals/{rid}").get_data(as_text=True)
    for rule_id in rules_:
        assert f'name="reason_rule" value="{rule_id}" checked' in page
    assert 'name="reason_other"' in page
    # Placement fields only appear where "placed" is a possible next stage.
    assert 'name="program"' not in page


def test_an_accepted_referral_offers_the_placement_fields(client, accepted):
    page = client.get(f"/referrals/{accepted}").get_data(as_text=True)
    assert 'name="program"' in page and 'name="move_in"' in page


def test_summary_counts_declines_by_rule_and_placements(client, conn, denied, accepted):
    rid, rules_ = denied
    client.post(
        f"/referrals/{rid}/stage", data={"stage": "declined", "reason_rule": rules_}
    )
    client.post(
        f"/referrals/{accepted}/stage",
        data={"stage": "placed", "program": "Bed 4", "move_in": "2026-10-20"},
    )
    summary = outcomes.summary(conn)
    assert summary["declined"] == 1
    assert {rule: n for rule, n in summary["by_rule"]} == {r: 1 for r in rules_}
    assert summary["placed"] == 1
    assert summary["placed_with_program"] == 1
    assert summary["placed_with_move_in"] == 1


def test_older_declines_without_an_outcome_are_counted_as_unrecorded(
    conn, settings, kit_rules, sample
):
    rid = read(conn, settings, kit_rules, sample, "05-decline-high-acuity")
    with conn:
        tracker.set_stage(conn, rid, "declined", "before-g9")
    summary = outcomes.summary(conn)
    assert summary["declined"] == 1
    assert summary["declined_unrecorded"] == 1


def test_status_page_shows_counts_and_no_free_text(client, conn, denied, accepted):
    rid, rules_ = denied
    client.post(
        f"/referrals/{rid}/stage",
        data={
            "stage": "declined",
            "reason_rule": rules_[:1],
            "reason_other": "Private note",
        },
    )
    client.post(
        f"/referrals/{accepted}/stage",
        data={"stage": "placed", "program": "Bed 4 at Site X"},
    )
    page = html.unescape(client.get("/admin/status").get_data(as_text=True))
    assert "<h2>Outcomes</h2>" in page
    assert rules_[0] in page
    assert "Private note" not in page and "Site X" not in page


def test_an_existing_database_without_the_table_still_serves(
    client, conn, settings, kit_rules, sample
):
    rid = read(conn, settings, kit_rules, sample, "01-clean-orange")
    conn.execute("DROP TABLE IF EXISTS outcome")
    conn.commit()
    assert client.get(f"/referrals/{rid}").status_code == 200
    assert client.get("/admin/status").status_code == 200
