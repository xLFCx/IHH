"""G19 + G22: the missing-items request text and the hospital contact log."""

from datetime import datetime, timezone

import pytest

from kit import followup, pipeline, web
from kit.criteria import Missing
from kit.timefmt import PACIFIC


def _referral(conn, settings, kit_rules, sample, slug):
    rid, _ = pipeline.ingest_pdf(conn, settings, sample(slug), f"{slug}.pdf", "upload")
    pipeline.process(conn, settings, kit_rules, rid)
    return rid


def test_request_text_names_the_referral_date_and_rule_ids_only():
    missing = [
        Missing("document", "INF-1", "MRSA swab, documented negative"),
        Missing("unknown", "MH-2", "No suicidal ideation"),
        Missing("arrangement", "OTH-3", "Home health for the IV line"),
    ]
    day = datetime(2026, 10, 17, 14, 0, tzinfo=PACIFIC)
    text = followup.request_text(12, missing, today=day)
    assert text.startswith(
        "Referral #12: items we need to finish our review (October 17, 2026)"
    )
    assert "Please send:\n- MRSA swab, documented negative (INF-1)" in text
    assert "(the packet does not say):\n- No suicidal ideation (MH-2)" in text
    assert "arranged before discharge:\n- Home health for the IV line (OTH-3)" in text
    assert "leaves out patient details" in text


def test_needs_info_referral_shows_the_request_without_patient_details(
    conn, settings, kit_rules, sample
):
    rid = _referral(conn, settings, kit_rules, sample, "04-missing-docs-riverside")
    page = (
        web.create_app(settings, kit_rules)
        .test_client()
        .get(f"/referrals/{rid}")
        .get_data(as_text=True)
    )
    start = page.index('id="missing-request-text"')
    text = page[start : page.index("</textarea>", start)]
    assert f"Referral #{rid}" in text and "(DOC-7)" in text
    assert (
        "Anneliese" not in text and "Riverside" not in text
    )  # the sample's name and county
    assert 'data-copy="missing-request-text"' in page


def test_an_approved_referral_has_no_request(conn, settings, kit_rules, sample):
    rid = _referral(conn, settings, kit_rules, sample, "01-clean-orange")
    page = (
        web.create_app(settings, kit_rules)
        .test_client()
        .get(f"/referrals/{rid}")
        .get_data(as_text=True)
    )
    assert 'id="missing-request"' not in page
    assert 'id="contact-log"' in page and "none recorded" in page


def test_logging_a_contact(conn, settings, kit_rules, sample):
    rid = _referral(conn, settings, kit_rules, sample, "04-missing-docs-riverside")
    client = web.create_app(settings, kit_rules).test_client()
    ok = client.post(
        f"/referrals/{rid}/contacts",
        data={
            "method": "phone",
            "contact": "RN case manager",
            "note": "asked for swabs",
        },
    )
    assert ok.status_code == 302 and ok.headers["Location"].endswith(
        f"/referrals/{rid}#contact-log"
    )
    (row,) = followup.contacts(conn, rid)
    assert (row["method"], row["contact"], row["note"]) == (
        "phone",
        "RN case manager",
        "asked for swabs",
    )
    assert datetime.fromisoformat(row["at"]).tzinfo is not None
    page = client.get(f"/referrals/{rid}").get_data(as_text=True)
    assert (
        "Last contact:" in page
        and "with RN case manager" in page
        and "asked for swabs" in page
    )
    assert followup.last_contact_by_referral(conn) == {rid: row["at"]}


@pytest.mark.parametrize(
    "form, why",
    [
        ({"method": "carrier pigeon"}, "How must be one of"),
        ({"method": "email", "contact": "x" * 81}, "longer than 80"),
        ({"method": "fax", "note": "y" * 301}, "longer than 300"),
    ],
)
def test_bad_contacts_are_refused(conn, settings, kit_rules, sample, form, why):
    rid = _referral(conn, settings, kit_rules, sample, "04-missing-docs-riverside")
    client = web.create_app(settings, kit_rules).test_client()
    r = client.post(f"/referrals/{rid}/contacts", data=form)
    assert r.status_code == 400 and why in r.get_data(as_text=True)
    assert followup.contacts(conn, rid) == []


def test_contact_route_needs_csrf_and_a_real_referral(
    conn, settings, kit_rules, sample
):
    rid = _referral(conn, settings, kit_rules, sample, "04-missing-docs-riverside")
    client = web.create_app(settings, kit_rules).test_client()
    assert client.post(
        f"/referrals/{rid}/contacts", data={"method": "phone"}, csrf=False
    ).status_code in (400, 403)
    assert (
        client.post("/referrals/999/contacts", data={"method": "phone"}).status_code
        == 404
    )
    assert followup.contacts(conn, rid) == []


def test_latest_contact_wins(conn, settings, kit_rules, sample):
    rid = _referral(conn, settings, kit_rules, sample, "04-missing-docs-riverside")
    early = datetime(2026, 10, 17, 16, 0, tzinfo=timezone.utc)
    late = datetime(2026, 10, 17, 18, 0, tzinfo=timezone.utc)
    followup.add_contact(conn, rid, "a", "email", "", "", now=late)
    followup.add_contact(conn, rid, "b", "phone", "", "", now=early)
    assert followup.contacts(conn, rid)[0]["by"] == "a"
    assert followup.last_contact_by_referral(conn)[rid].startswith("2026-10-17T18:00")
