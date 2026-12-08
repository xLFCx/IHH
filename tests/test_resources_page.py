import pytest

from kit import pipeline, web


@pytest.fixture
def page(conn, settings, kit_rules, sample):
    app = web.create_app(settings, kit_rules)
    app.config["TESTING"] = True
    client = app.test_client()

    def get(slug):
        rid, _ = pipeline.ingest_pdf(
            conn, settings, sample(slug), f"{slug}.pdf", "upload"
        )
        pipeline.process(conn, settings, kit_rules, rid)
        return client.get(f"/referrals/{rid}").get_data(as_text=True)

    return get


def test_each_entry_shows_its_source_and_the_date_it_was_checked(page):
    html = page("01-clean-orange")
    assert "County of Orange Social Services Agency" in html
    assert 'href="https://ssa.ocgov.com/cash-calfresh/calfresh"' in html
    assert "Checked 2026-10-13" in html
    assert ">Source</a>" in html


def test_referral_only_and_low_confidence_are_said_plainly(page):
    html = page("01-clean-orange")
    assert "Referral needed" in html
    assert "Confidence: medium" in html


def test_a_blank_field_reads_unknown_never_empty(page):
    html = page("01-clean-orange")
    # The DMV entry's source gives no phone and no hours.
    dmv = html.split("California DMV no-fee and reduced-fee ID cards", 1)[1]
    dmv = dmv.split("</li>", 1)[0]
    assert "<dt>Phone</dt><dd>unknown</dd>" in dmv
    assert "<dt>Hours</dt><dd>unknown</dd>" in dmv


def test_a_need_with_no_entry_sends_staff_to_ask_not_to_guess(page):
    html = page("02-messy-la")
    assert "Nothing in the directory for this need" in html
    assert "Ask RCP staff" in html
    assert "Entries marked SAMPLE are invented" not in html
