"""The history line for a withdrawal says why and who, beside any note staff typed."""

import html

import pytest

from kit import pipeline, web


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


def history(client, rid):
    page = html.unescape(client.get(f"/referrals/{rid}").get_data(as_text=True))
    return page.split("<h2>History</h2>", 1)[1].split("</section>", 1)[0]


def test_the_history_line_names_the_reason_and_who(client, rid):
    client.post(
        f"/referrals/{rid}/stage",
        data={
            "stage": "withdrawn",
            "withdraw_reason": "discharged_elsewhere",
            "withdrawn_by": "hospital",
        },
    )
    assert "Withdrawn · coordinator · Discharged elsewhere, by Hospital" in history(
        client, rid
    )


def test_a_typed_note_is_kept_after_the_reason(client, rid):
    client.post(
        f"/referrals/{rid}/stage",
        data={
            "stage": "withdrawn",
            "withdraw_reason": "transport",
            "withdrawn_by": "patient",
            "blocker": "No ride on Friday",
        },
    )
    assert "Transport, by Patient · No ride on Friday" in history(client, rid)


def test_other_shows_the_typed_reason(client, rid):
    # The referral page is for signed-in staff and already shows typed notes;
    # only the admin summary is counts-only.
    client.post(
        f"/referrals/{rid}/stage",
        data={
            "stage": "withdrawn",
            "withdraw_reason": "other",
            "withdraw_other": "Family took him home",
            "withdrawn_by": "rcp",
        },
    )
    assert "Other: Family took him home, by RCP" in history(client, rid)


def test_other_moves_keep_their_note_unchanged(client, rid, conn):
    client.post(
        f"/referrals/{rid}/stage",
        data={"stage": "clinical_review", "blocker": "With RN"},
    )
    assert "Clinical review · coordinator · With RN" in history(client, rid)
