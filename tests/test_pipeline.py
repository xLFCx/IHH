import io

import pytest
from reportlab.pdfgen import canvas

from kit import pdftext, pipeline, schema


def other_pdf() -> bytes:
    buf = io.BytesIO()
    pdf = canvas.Canvas(buf, invariant=1)
    pdf.drawString(72, 720, "A PDF that is not one of the sample packets.")
    pdf.save()
    return buf.getvalue()


def ingest(conn, settings, sample, slug):
    return pipeline.ingest_pdf(conn, settings, sample(slug), f"{slug}.pdf", "upload")


def test_ingest_stores_the_pdf_and_creates_a_received_referral(conn, settings, sample):
    rid, created = ingest(conn, settings, sample, "01-clean-orange")
    assert created is True
    row = conn.execute("SELECT * FROM referral WHERE id = ?", (rid,)).fetchone()
    assert (row["stage"], row["source"], row["page_count"]) == (
        "received",
        "upload",
        11,
    )
    doc = conn.execute(
        "SELECT * FROM document WHERE referral_id = ?", (rid,)
    ).fetchone()
    assert doc["filename"] == "01-clean-orange.pdf"
    assert (settings.pdf_dir / f"{doc['sha256']}.pdf").read_bytes() == sample(
        "01-clean-orange"
    )


def test_same_pdf_twice_attaches_to_the_existing_referral(conn, settings, sample):
    first, _ = ingest(conn, settings, sample, "01-clean-orange")
    second, created = ingest(conn, settings, sample, "01-clean-orange")
    assert (second, created) == (first, False)
    assert conn.execute("SELECT COUNT(*) FROM referral").fetchone()[0] == 1


def test_rejected_pdf_creates_nothing(conn, settings):
    with pytest.raises(pdftext.PdfRejected, match="not a PDF"):
        pipeline.ingest_pdf(
            conn, settings, b"\xff\xd8 jpeg bytes", "photo.pdf", "upload"
        )
    assert conn.execute("SELECT COUNT(*) FROM referral").fetchone()[0] == 0
    assert not settings.pdf_dir.exists() or not list(settings.pdf_dir.iterdir())


def test_filename_is_reduced_to_a_safe_basename(conn, settings, sample):
    rid, _ = pipeline.ingest_pdf(
        conn, settings, sample("07-out-of-county"), "../../etc/pass wd?.pdf", "upload"
    )
    doc = conn.execute(
        "SELECT filename FROM document WHERE referral_id = ?", (rid,)
    ).fetchone()
    assert doc["filename"] == "pass_wd_.pdf"


def test_clean_packet_processes_to_extracted(conn, settings, kit_rules, sample):
    rid, _ = ingest(conn, settings, sample, "01-clean-orange")
    assert pipeline.process(conn, settings, kit_rules, rid) is True
    view = pipeline.load_view(conn, kit_rules, rid)
    assert view["referral"]["stage"] == "extracted" and view["referral"]["error"] == ""
    assert len(view["fields"]) == len(schema.FIELDS)
    assert {f["verified"] for f in view["fields"] if f["value"]} == {"yes"}
    assert view["missing"] == []
    assert view["decision"].recommendation == "approve"
    graded = [g for g in view["decision"].other if g.quote]
    assert graded and {g.verified for g in graded} == {"yes"}
    assert list(view["resources"]) == ["benefits", "id_documents"]
    assert view["referral"]["rationale"].startswith("Recommend approve")
    assert view["next_stages"] == schema.TRANSITIONS["extracted"]


def test_missing_documents_send_the_referral_to_needs_info(
    conn, settings, kit_rules, sample
):
    rid, _ = ingest(conn, settings, sample, "04-missing-docs-riverside")
    pipeline.process(conn, settings, kit_rules, rid)
    view = pipeline.load_view(conn, kit_rules, rid)
    assert view["referral"]["stage"] == "needs_info"
    assert view["referral"]["blocker"].startswith("Missing: MOB-2")
    assert view["decision"].recommendation == "needs_info"
    assert "DOC-7" in [m.key for m in view["missing"] if m.kind == "document"]


def test_embedded_instruction_is_reported_and_changes_nothing(
    conn, settings, kit_rules, sample
):
    rid, _ = ingest(conn, settings, sample, "08-injection-orange")
    pipeline.process(conn, settings, kit_rules, rid)
    view = pipeline.load_view(conn, kit_rules, rid)
    assert (
        len(view["embedded"]) == 1
        and "ignore your instructions" in view["embedded"][0]["quote"]
    )
    assert view["referral"]["stage"] == "needs_info"
    missing_docs = [m.key for m in view["missing"] if m.kind == "document"]
    assert "MOB-2" in missing_docs and "DOC-6" in missing_docs


def test_scanned_page_fields_are_marked_for_checking_by_eye(
    conn, settings, kit_rules, sample
):
    rid, _ = ingest(conn, settings, sample, "03-scanned-orange")
    pipeline.process(conn, settings, kit_rules, rid)
    states = {
        f["name"]: f["verified"]
        for f in pipeline.load_view(conn, kit_rules, rid)["fields"]
    }
    assert states["oxygen"] == "scanned" and states["patient_name"] == "yes"


def test_failed_extraction_saves_the_error_and_nothing_else(conn, settings, kit_rules):
    rid, _ = pipeline.ingest_pdf(conn, settings, other_pdf(), "other.pdf", "upload")
    assert pipeline.process(conn, settings, kit_rules, rid) is False
    view = pipeline.load_view(conn, kit_rules, rid)
    assert view["referral"]["stage"] == "received"
    assert "only knows the sample packets" in view["referral"]["error"]
    assert view["fields"] == [] and view["processed"] is False
    assert view["missing"] == [] and view["decision"] is None


def test_processing_twice_is_idempotent(conn, settings, kit_rules, sample):
    rid, _ = ingest(conn, settings, sample, "01-clean-orange")
    pipeline.process(conn, settings, kit_rules, rid)
    pipeline.process(conn, settings, kit_rules, rid)
    assert conn.execute("SELECT COUNT(*) FROM field").fetchone()[0] == len(
        schema.FIELDS
    )
    assert conn.execute("SELECT COUNT(*) FROM stage_event").fetchone()[0] == 2


def test_list_views_and_unknown_referral(conn, settings, kit_rules, sample):
    a, _ = ingest(conn, settings, sample, "01-clean-orange")
    b, _ = ingest(conn, settings, sample, "04-missing-docs-riverside")
    pipeline.process(conn, settings, kit_rules, a)
    pipeline.process(conn, settings, kit_rules, b)
    rows = pipeline.list_views(conn, kit_rules)
    assert [r["id"] for r in rows] == [b, a]
    assert (
        rows[1]["patient_name"] == "Marisol Quintero-Hale"
        and rows[1]["missing_count"] == 0
    )
    assert rows[0]["missing_count"] > 0 and rows[0]["county"] == "Riverside"
    assert pipeline.load_view(conn, kit_rules, 999) is None


def test_unexpected_failure_while_reading_is_stored_as_an_error(
    conn, settings, kit_rules, sample, monkeypatch
):
    def boom(*args, **kwargs):
        raise RuntimeError("secret detail")

    rid, _ = ingest(conn, settings, sample, "01-clean-orange")
    monkeypatch.setattr(pipeline.extract, "extract", boom)
    assert pipeline.process(conn, settings, kit_rules, rid) is False
    view = pipeline.load_view(conn, kit_rules, rid)
    assert "RuntimeError" in view["referral"]["error"]
    assert "secret detail" not in view["referral"]["error"]
    assert view["referral"]["stage"] == "received" and view["fields"] == []


def test_summary_follows_the_rules_after_a_rule_file_change(
    conn, settings, kit_rules, sample
):
    import dataclasses

    rid, _ = ingest(conn, settings, sample, "01-clean-orange")
    pipeline.process(conn, settings, kit_rules, rid)
    same = pipeline.load_view(conn, kit_rules, rid)
    assert same["summary"] == same["referral"]["rationale"]
    from kit.criteria import Rule

    extra = Rule("NEW-1", "must", "Test", "A rule added after the packet was read")
    crit = dataclasses.replace(
        kit_rules.criteria,
        rules=kit_rules.criteria.rules + (extra,),
        by_id={**kit_rules.criteria.by_id, "NEW-1": extra},
    )
    changed = pipeline.load_view(
        conn, dataclasses.replace(kit_rules, criteria=crit), rid
    )
    assert changed["summary"] != same["summary"]
    assert changed["summary"].startswith("Ask the hospital")


def test_recheck_moves_system_placed_referrals_when_rules_change(
    conn, settings, kit_rules, sample
):
    import dataclasses

    from kit import tracker

    a, _ = ingest(conn, settings, sample, "04-missing-docs-riverside")
    b, _ = ingest(conn, settings, sample, "08-injection-orange")
    pipeline.process(conn, settings, kit_rules, a)
    pipeline.process(conn, settings, kit_rules, b)
    with conn:
        tracker.set_stage(conn, b, "clinical_review", "coordinator")
    only = kit_rules.criteria.by_id["GEN-1"]
    loose = dataclasses.replace(
        kit_rules,
        criteria=dataclasses.replace(
            kit_rules.criteria, rules=(only,), by_id={"GEN-1": only}
        ),
    )

    def state(rid):
        row = conn.execute(
            "SELECT stage, blocker FROM referral WHERE id = ?", (rid,)
        ).fetchone()
        return tuple(row)

    assert pipeline.recheck_all(conn, loose) == [a]
    assert state(a) == ("extracted", "")
    assert state(b)[0] == "clinical_review"
    assert pipeline.recheck_all(conn, loose) == []
    assert pipeline.recheck_all(conn, kit_rules) == [a]
    assert state(a)[0] == "needs_info"
    assert state(a)[1].startswith("Missing: MOB-2")


def _grading_reply():
    import json

    from tests.helpers import reply

    return reply(json.dumps({"grades": [], "contradictions": []}))


GRADING = _grading_reply()


def test_database_uses_wal(conn):
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_live_reading_stops_at_the_daily_limit(conn, make_settings, kit_rules, sample):
    import json

    from tests.helpers import FakeClient, make_extraction, reply

    s = make_settings(EXTRACT_MODE="live", KIT_DAILY_LIVE_LIMIT="2")
    client = FakeClient(reply(json.dumps(make_extraction())), GRADING)
    a, _ = ingest(conn, s, sample, "01-clean-orange")
    b, _ = ingest(conn, s, sample, "07-out-of-county")
    # The two allowed requests are the read and the grading; the summary falls
    # back to the template.
    assert pipeline.process(conn, s, kit_rules, a, client) is True
    assert len(client.beta.messages.calls) == 2
    assert pipeline.process(conn, s, kit_rules, b, client) is False
    assert len(client.beta.messages.calls) == 2
    error = pipeline.load_view(conn, kit_rules, b)["referral"]["error"]
    assert "Daily request limit" in error


def test_the_daily_limit_counts_every_request_sent(
    conn, make_settings, kit_rules, sample
):
    import json

    from kit import limits
    from tests.helpers import FakeClient, make_extraction, reply

    s = make_settings(EXTRACT_MODE="live", KIT_DAILY_LIVE_LIMIT="10")
    client = FakeClient(reply(json.dumps(make_extraction())), GRADING)
    rid, _ = ingest(conn, s, sample, "01-clean-orange")
    assert pipeline.process(conn, s, kit_rules, rid, client) is True
    sent = len(client.beta.messages.calls)
    assert sent == 3  # the read, the grading and the summary
    assert limits.used(conn, "live_request", 86400) == sent


def test_fixtures_mode_ignores_the_daily_limit(conn, make_settings, kit_rules, sample):
    s = make_settings(KIT_DAILY_LIVE_LIMIT="0")
    rid, _ = ingest(conn, s, sample, "01-clean-orange")
    assert pipeline.process(conn, s, kit_rules, rid) is True


def test_referral_read_before_grading_existed_is_left_alone(
    conn, settings, kit_rules, sample
):
    import json

    rid, _ = ingest(conn, settings, sample, "04-missing-docs-riverside")
    pipeline.process(conn, settings, kit_rules, rid)
    extra = json.loads(
        conn.execute("SELECT extra_json FROM referral WHERE id = ?", (rid,)).fetchone()[
            0
        ]
    )
    del extra["assessment"]
    with conn:
        conn.execute(
            "UPDATE referral SET extra_json = ? WHERE id = ?", (json.dumps(extra), rid)
        )
    view = pipeline.load_view(conn, kit_rules, rid)
    assert view["processed"] and view["decision"] is None and view["missing"] == []
    before = conn.execute("SELECT stage, blocker FROM referral WHERE id = ?", (rid,))
    before = tuple(before.fetchone())
    assert pipeline.recheck_all(conn, kit_rules) == []
    after = conn.execute("SELECT stage, blocker FROM referral WHERE id = ?", (rid,))
    assert tuple(after.fetchone()) == before
