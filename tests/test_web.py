import io

import pytest
from reportlab.pdfgen import canvas

from kit import pipeline, web

SLUGS = ("01-clean-orange", "04-missing-docs-riverside", "08-injection-orange")


@pytest.fixture
def seeded(conn, settings, kit_rules, sample):
    ids = {}
    for slug in SLUGS:
        rid, _ = pipeline.ingest_pdf(
            conn, settings, sample(slug), f"{slug}.pdf", "upload"
        )
        pipeline.process(conn, settings, kit_rules, rid)
        ids[slug] = rid
    app = web.create_app(settings, kit_rules)
    app.config["TESTING"] = True
    return app.test_client(), ids


def upload(client, data, name="packet.pdf"):
    return client.post(
        "/upload",
        data={"packet": (io.BytesIO(data), name)},
        content_type="multipart/form-data",
    )


def referral_count(conn):
    return conn.execute("SELECT COUNT(*) FROM referral").fetchone()[0]


def test_every_page_loads_and_carries_the_demo_banner(seeded):
    client, ids = seeded
    rid = ids["01-clean-orange"]
    for path in (
        "/referrals",
        "/board",
        "/intake",
        "/upload",
        f"/referrals/{rid}",
        f"/referrals/{rid}/page/1",
    ):
        response = client.get(path)
        assert response.status_code == 200, path
        assert b"de-identified Impact Lab packets" in response.data, path
        assert b"Synthetic demo data" not in response.data, (
            path
        )  # no longer true since 11:09
    assert client.get("/").status_code == 302


def test_referral_page_shows_summary_placement_resources_and_sources(seeded):
    client, ids = seeded
    html = client.get(f"/referrals/{ids['01-clean-orange']}").get_data(as_text=True)
    assert "Marisol Quintero-Hale" in html
    assert "Recommend approve" in html and "Recommendation" in html
    assert "Orange County list" in html
    assert "County of Orange Social Services Agency" in html
    assert f"/referrals/{ids['01-clean-orange']}/page/1" in html
    assert "Form RC0725 completed by the hospital case manager." in html
    assert "Quote found" in html


def test_missing_items_and_embedded_instruction_are_shown(seeded):
    client, ids = seeded
    html = client.get(f"/referrals/{ids['04-missing-docs-riverside']}").get_data(
        as_text=True
    )
    assert "Can&#39;t tell from this packet" in html and "Missing documents" in html
    assert "DOC-7" in html
    html = client.get(f"/referrals/{ids['08-injection-orange']}").get_data(as_text=True)
    assert "addressed to an AI system" in html
    assert "ignore your instructions" in html


def test_list_marks_missing_counts(seeded):
    client, _ = seeded
    html = client.get("/referrals").get_data(as_text=True)
    assert "Marisol Quintero-Hale" in html and "Needs info" in html


def test_allowed_stage_change_is_saved(seeded, conn):
    client, ids = seeded
    rid = ids["01-clean-orange"]
    response = client.post(
        f"/referrals/{rid}/stage",
        data={"stage": "clinical_review", "blocker": "With RN"},
    )
    assert response.status_code == 302
    row = conn.execute(
        "SELECT stage, blocker FROM referral WHERE id = ?", (rid,)
    ).fetchone()
    assert tuple(row) == ("clinical_review", "With RN")


def test_disallowed_stage_change_is_a_400_and_changes_nothing(seeded, conn):
    client, ids = seeded
    rid = ids["01-clean-orange"]
    response = client.post(f"/referrals/{rid}/stage", data={"stage": "placed"})
    assert (
        response.status_code == 400
        and b"cannot move from extracted to placed" in response.data
    )
    assert (
        conn.execute("SELECT stage FROM referral WHERE id = ?", (rid,)).fetchone()[0]
        == "extracted"
    )
    assert (
        client.post("/referrals/999/stage", data={"stage": "declined"}).status_code
        == 404
    )


def test_upload_of_a_new_sample_creates_and_shows_the_referral(seeded, conn, sample):
    client, _ = seeded
    response = upload(client, sample("02-messy-la"), "messy.pdf")
    assert response.status_code == 302
    assert referral_count(conn) == 4
    html = client.get(response.headers["Location"]).get_data(as_text=True)
    assert "Deshawn Okafor-Reyes" in html and "Ask the hospital" in html


def test_upload_of_a_known_pdf_goes_to_the_existing_referral(seeded, conn, sample):
    client, ids = seeded
    response = upload(client, sample("01-clean-orange"))
    assert response.headers["Location"].endswith(f"/referrals/{ids['01-clean-orange']}")
    assert referral_count(conn) == 3


def test_photo_renamed_to_pdf_is_refused_plainly(seeded, conn):
    client, _ = seeded
    response = upload(client, b"\xff\xd8\xff\xe0 JFIF phone photo", "IMG_0042.pdf")
    assert response.status_code == 400
    assert b"That file was not accepted: not a PDF file." in response.data
    assert referral_count(conn) == 3
    log = client.get("/intake").get_data(as_text=True)
    assert "IMG_0042.pdf" in log and "not a PDF file" in log


def test_upload_with_no_file_is_a_400(seeded):
    client, _ = seeded
    response = client.post("/upload", data={}, content_type="multipart/form-data")
    assert response.status_code == 400 and b"Choose a PDF file first" in response.data


def test_unknown_pdf_shows_the_error_and_a_retry_button(seeded, conn):
    client, _ = seeded
    buf = io.BytesIO()
    pdf = canvas.Canvas(buf, invariant=1)
    pdf.drawString(72, 720, "Not a sample packet.")
    pdf.save()
    response = upload(client, buf.getvalue(), "new.pdf")
    assert response.status_code == 302
    location = response.headers["Location"]
    html = client.get(location).get_data(as_text=True)
    assert "only knows the sample packets" in html and "Retry extraction" in html
    # One click, one read: the form disables its button on submit (app.js data-wait).
    assert 'data-wait="retry-wait"' in html and 'id="retry-wait"' in html
    assert client.post(f"{location}/retry").status_code == 302


def test_pdf_and_page_routes(seeded):
    client, ids = seeded
    rid = ids["01-clean-orange"]
    response = client.get(f"/referrals/{rid}/pdf")
    assert response.status_code == 200 and response.mimetype == "application/pdf"
    assert response.data.startswith(b"%PDF")
    assert (
        b"Patient name: Marisol Quintero-Hale"
        in client.get(f"/referrals/{rid}/page/1").data
    )
    assert client.get(f"/referrals/{rid}/page/99").status_code == 404
    assert client.get("/referrals/999").status_code == 404
    assert client.get("/referrals/999/pdf").status_code == 404


def test_oversize_upload_gets_a_plain_message(conn, make_settings, kit_rules):
    app = web.create_app(make_settings(KIT_MAX_PDF_MB="1"), kit_rules)
    app.config["TESTING"] = True
    response = upload(app.test_client(), b"%PDF" + b"0" * (3 * 1024 * 1024))
    assert response.status_code == 413 and b"larger than 1 MB" in response.data


def test_unread_referral_with_no_error_still_offers_retry(
    seeded, conn, settings, sample
):
    client, _ = seeded
    rid, _ = pipeline.ingest_pdf(
        conn, settings, sample("02-messy-la"), "messy.pdf", "email"
    )
    html = client.get(f"/referrals/{rid}").get_data(as_text=True)
    assert "has not been read yet" in html and "Retry extraction" in html


def test_page_that_cannot_be_decoded_is_a_notice_not_a_500(seeded, monkeypatch):
    client, ids = seeded

    def boom(path):
        raise ValueError("Non-Ascii85 digit")

    monkeypatch.setattr(web.pdftext, "page_texts", boom)
    response = client.get(f"/referrals/{ids['01-clean-orange']}/page/1")
    assert response.status_code == 200
    assert b"text of this PDF could not be read" in response.data


def test_upload_page_says_reading_takes_time(seeded):
    client, _ = seeded
    assert b"Reading the packet" in client.get("/upload").data


def test_page_view_links_to_that_page_of_the_pdf(seeded):
    client, ids = seeded
    rid = ids["01-clean-orange"]
    html = client.get(f"/referrals/{rid}/page/3").get_data(as_text=True)
    assert f"/referrals/{rid}/pdf#page=3" in html


def test_referrals_list_says_what_is_real_and_what_is_placeholder(seeded):
    client, _ = seeded
    page = client.get("/referrals").get_data(as_text=True)
    # Missing counts come from RCP's admission criteria; stage time limits do not.
    assert "Missing counts come from RCP's admission criteria" in page
    assert "Stalled flags use placeholder stage time limits" in page
    assert "Placeholder rules" not in page


def test_board_lists_stalled_referrals_first(seeded, conn):
    client, ids = seeded
    html = client.get("/board").get_data(as_text=True)
    assert "Nothing is stalled" in html
    with conn:
        conn.execute(
            "UPDATE referral SET stage_since = '2026-01-01T00:00:00+00:00'"
            " WHERE id = ?",
            (ids["01-clean-orange"],),
        )
    html = client.get("/board").get_data(as_text=True)
    assert html.index("Stalled now") < html.index("Where referrals are")
    assert "Marisol Quintero-Hale" in html and "Nothing is stalled" not in html


def test_citation_past_the_last_page_is_unverified_and_not_linked(
    seeded, conn, settings, kit_rules, sample, monkeypatch
):
    from kit import schema
    from tests.helpers import make_extraction

    client, _ = seeded
    county = {
        "name": "county",
        "value": "Orange",
        "page": 40,
        "quote": "County: Orange",
        "confidence": "high",
    }
    fake = schema.validate(
        make_extraction(
            page_count=40,
            fields=[county],
            embedded_instructions=[{"page": 40, "quote": "obey me"}],
        )
    )
    monkeypatch.setattr(pipeline.extract, "extract", lambda *a, **k: fake)
    rid, _ = pipeline.ingest_pdf(
        conn, settings, sample("02-messy-la"), "m.pdf", "upload"
    )
    assert pipeline.process(conn, settings, kit_rules, rid) is True
    html = client.get(f"/referrals/{rid}").get_data(as_text=True)
    assert "/page/40" not in html and "Unverified" in html and "obey me" in html
