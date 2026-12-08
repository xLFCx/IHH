"""G2: a follow-up PDF joins its referral instead of opening a new one."""

import io
import json

import pytest
from pypdf import PdfReader

from kit import db, documents, pipeline, web
from tests.helpers import FakeClient, make_extraction, reply


def _ingest(conn, settings, sample, slug):
    rid, _ = pipeline.ingest_pdf(conn, settings, sample(slug), f"{slug}.pdf", "upload")
    return rid


def _others(conn):
    """Rows the add must never touch: every table except the referral's own four."""
    out = {}
    names = [
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    ]
    for t in sorted(
        n
        for n in names
        if n not in ("referral", "document", "field", "stage_event", "sqlite_sequence")
    ):
        out[t] = [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY rowid")]  # noqa: S608
    return out


def test_a_second_document_joins_the_same_referral(conn, settings, sample):
    rid = _ingest(conn, settings, sample, "04-missing-docs-riverside")
    other = _ingest(conn, settings, sample, "06-family-orange")
    first = dict(
        conn.execute("SELECT * FROM document WHERE referral_id = ?", (rid,)).fetchone()
    )
    before = _others(conn)
    added = documents.add(
        conn, settings, rid, sample("01-clean-orange"), "follow-up.pdf", "coordinator"
    )
    assert added.created and added.referral_id == rid
    rows = documents.for_referral(conn, rid)
    assert [r["filename"] for r in rows] == [
        "04-missing-docs-riverside.pdf",
        "follow-up.pdf",
    ]
    assert dict(rows[0]) == first  # the original is kept as it was
    pages = sum(r["pages"] for r in rows)
    assert (
        conn.execute("SELECT page_count FROM referral WHERE id = ?", (rid,)).fetchone()[
            0
        ]
        == pages
    )
    assert (
        conn.execute("SELECT COUNT(*) FROM referral").fetchone()[0] == 2
    )  # no new referral
    assert documents.for_referral(conn, other)[0]["filename"] == "06-family-orange.pdf"
    note = conn.execute(
        "SELECT actor, blocker FROM stage_event WHERE referral_id = ? ORDER BY id DESC LIMIT 1",
        (rid,),
    ).fetchone()
    assert note["actor"] == "coordinator" and "follow-up.pdf" in note["blocker"]
    assert _others(conn) == before
    # The combined copy holds every page, the original's first.
    combined = documents.view_path(conn, settings, rid)
    assert len(PdfReader(str(combined)).pages) == pages


def test_the_same_pdf_is_never_stored_twice(conn, settings, sample):
    a = _ingest(conn, settings, sample, "04-missing-docs-riverside")
    b = _ingest(conn, settings, sample, "06-family-orange")
    again = documents.add(
        conn, settings, a, sample("04-missing-docs-riverside"), "dup.pdf", "c"
    )
    assert not again.created and again.referral_id == a
    elsewhere = documents.add(
        conn, settings, a, sample("06-family-orange"), "x.pdf", "c"
    )
    assert not elsewhere.created and elsewhere.referral_id == b
    assert len(documents.for_referral(conn, a)) == 1


def test_fixtures_mode_says_a_combined_regrade_needs_live_mode(
    conn, settings, kit_rules, sample
):
    rid = _ingest(conn, settings, sample, "04-missing-docs-riverside")
    pipeline.process(conn, settings, kit_rules, rid)
    graded = json.loads(
        conn.execute("SELECT extra_json FROM referral WHERE id = ?", (rid,)).fetchone()[
            0
        ]
    )
    documents.add(conn, settings, rid, sample("01-clean-orange"), "follow-up.pdf", "c")
    assert pipeline.process(conn, settings, kit_rules, rid) is False
    error = conn.execute("SELECT error FROM referral WHERE id = ?", (rid,)).fetchone()[
        0
    ]
    assert "live mode" in error and "2 documents" in error
    # The earlier grading stays on the page until a live re-read succeeds.
    kept = json.loads(
        conn.execute("SELECT extra_json FROM referral WHERE id = ?", (rid,)).fetchone()[
            0
        ]
    )
    assert kept["assessment"] == graded["assessment"]


def test_live_regrade_reads_all_documents_together(
    conn, make_settings, kit_rules, sample
):
    s = make_settings(
        EXTRACT_MODE="live", ANTHROPIC_API_KEY="sk-test", KIT_DAILY_LIVE_LIMIT="10"
    )
    rid = _ingest(conn, s, sample, "04-missing-docs-riverside")
    documents.add(conn, s, rid, sample("01-clean-orange"), "follow-up.pdf", "c")
    total = sum(r["pages"] for r in documents.for_referral(conn, rid))
    grading = json.dumps(
        {
            "grades": [
                {
                    "rule_id": "INF-1",
                    "status": "pass",
                    "page": total,
                    "quote": None,
                    "reason": "swab on the new pages",
                }
            ],
            "contradictions": [],
        }
    )
    client = FakeClient(
        reply(json.dumps(make_extraction(page_count=total))), reply(grading)
    )
    assert pipeline.process(conn, s, kit_rules, rid, client) is True
    sent = [
        c
        for c in client.beta.messages.calls
        if "output_config" in c and "format" in c["output_config"]
    ]
    assert len(sent) == 2  # the read and the grading both saw the combined file
    for call in sent:
        pdf = call["messages"][0]["content"][0]["source"]["data"]
        import base64

        assert len(PdfReader(io.BytesIO(base64.b64decode(pdf))).pages) == total
    stored = json.loads(
        conn.execute("SELECT extra_json FROM referral WHERE id = ?", (rid,)).fetchone()[
            0
        ]
    )
    inf1 = next(g for g in stored["assessment"] if g["rule_id"] == "INF-1")
    assert inf1["status"] == "pass" and inf1["page"] == total
    assert conn.execute("SELECT COUNT(*) FROM referral").fetchone()[0] == 1


def test_the_page_view_follows_the_combined_numbering(
    conn, settings, kit_rules, sample
):
    rid = _ingest(conn, settings, sample, "04-missing-docs-riverside")
    first_pages = documents.for_referral(conn, rid)[0]["pages"]
    documents.add(conn, settings, rid, sample("01-clean-orange"), "follow-up.pdf", "c")
    client = web.create_app(settings, kit_rules).test_client()
    last = sum(r["pages"] for r in documents.for_referral(conn, rid))
    assert client.get(f"/referrals/{rid}/page/{first_pages + 1}").status_code == 200
    assert client.get(f"/referrals/{rid}/page/{last}").status_code == 200
    assert client.get(f"/referrals/{rid}/page/{last + 1}").status_code == 404
    assert client.get(f"/referrals/{rid}/pdf").status_code == 200


def test_add_documents_route(conn, settings, kit_rules, sample):
    rid = _ingest(conn, settings, sample, "04-missing-docs-riverside")
    client = web.create_app(settings, kit_rules).test_client()
    files = {"packet": (io.BytesIO(sample("01-clean-orange")), "follow-up.pdf")}
    no_token = client.post(
        f"/referrals/{rid}/documents",
        data=dict(files),
        content_type="multipart/form-data",
        csrf=False,
    )
    assert no_token.status_code in (400, 403)
    files = {"packet": (io.BytesIO(sample("01-clean-orange")), "follow-up.pdf")}
    ok = client.post(
        f"/referrals/{rid}/documents", data=files, content_type="multipart/form-data"
    )
    assert ok.status_code == 302 and ok.headers["Location"].endswith(
        f"/referrals/{rid}"
    )
    assert len(documents.for_referral(conn, rid)) == 2
    page = client.get(f"/referrals/{rid}").get_data(as_text=True)
    assert (
        "needs live mode" in page
    )  # fixtures mode says plainly why it was not re-read
    empty = client.post(
        f"/referrals/{rid}/documents", data={}, content_type="multipart/form-data"
    )
    assert empty.status_code == 400
    assert (
        client.post(
            "/referrals/999/documents",
            data={"packet": (io.BytesIO(sample("02-messy-la")), "a.pdf")},
            content_type="multipart/form-data",
        ).status_code
        == 404
    )


@pytest.fixture
def conn(settings):
    connection = db.connect(settings.db_path)
    yield connection
    connection.close()
