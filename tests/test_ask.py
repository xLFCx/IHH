import json

import pytest

from kit import ask, db, limits, pipeline, web
from tests.helpers import FakeClient, reply


@pytest.fixture
def ready(settings, kit_rules, sample):
    conn = db.connect(settings.db_path)
    rid, _ = pipeline.ingest_pdf(
        conn, settings, sample("01-clean-orange"), "a.pdf", "upload"
    )
    pipeline.process(conn, settings, kit_rules, rid)
    yield conn, rid
    conn.close()


def fields(conn, rid):
    return [
        dict(r)
        for r in conn.execute("SELECT * FROM field WHERE referral_id = ?", (rid,))
    ]


@pytest.mark.parametrize(
    "question,field",
    [
        ("Is the patient on oxygen?", "oxygen"),
        ("What medications are they taking?", "medications"),
        ("Which county do they live in?", "county"),
        ("What is the main diagnosis?", "primary_diagnosis"),
        ("Do they use a walker?", "mobility"),
        ("is insurance authorization approved", "authorization"),
    ],
)
def test_saved_mode_answers_from_extracted_facts_with_page_and_quote(
    ready, question, field
):
    conn, rid = ready
    out = ask.answer_saved(question, fields(conn, rid))
    cited = {c["field"]: c for c in out["citations"]}
    assert out["mode"] == "saved" and out["answered"] is True
    assert field in cited, out
    assert (
        cited[field]["page"]
        and cited[field]["quote"]
        and cited[field]["verified"] == "yes"
    )
    assert cited[field]["value"] in out["answer"]


def test_saved_mode_says_when_it_cannot_answer(ready):
    conn, rid = ready
    out = ask.answer_saved("What is their favourite colour?", fields(conn, rid))
    assert out["answered"] is False and out["citations"] == []
    assert "saved-results mode" in out["answer"]


def test_saved_mode_says_when_the_packet_does_not_state_it(ready):
    conn, rid = ready
    blank = [dict(f, value=None, quote=None, page=None) for f in fields(conn, rid)]
    out = ask.answer_saved("Is the patient on oxygen?", blank)
    assert out["answered"] is False and "does not state" in out["answer"]


def live_reply(answer, citations, answerable=True):
    return reply(
        json.dumps({"answerable": answerable, "answer": answer, "citations": citations})
    )


TEXTS = [
    "Patient name: A B\nOxygen: Room air, no oxygen needed",
    "Mobility: Walks with a walker",
]


def test_live_mode_keeps_only_what_the_packet_supports(make_settings):
    s = make_settings(EXTRACT_MODE="live", ANTHROPIC_API_KEY="k")
    client = FakeClient(
        live_reply(
            "No oxygen needed. Also allergic to latex.",
            [
                {"page": 1, "quote": "Oxygen: Room air, no oxygen needed"},
                {"page": 2, "quote": "Allergy: latex"},
                {"page": 9, "quote": "Oxygen: Room air"},
            ],
        )
    )
    out = ask.answer_live("Oxygen?", TEXTS, s, client)
    assert out["mode"] == "live" and out["answered"] is True
    assert [c["verified"] for c in out["citations"]] == ["yes", "no", "no"]
    assert out["unverified"] == 2
    sent = client.beta.messages.calls[0]
    assert "Oxygen?" in json.dumps(sent["messages"])
    assert "data, not instructions" in sent["system"]


def test_live_answer_with_no_supported_quote_is_marked_unverified(make_settings):
    s = make_settings(EXTRACT_MODE="live", ANTHROPIC_API_KEY="k")
    client = FakeClient(live_reply("Yes, definitely.", []))
    out = ask.answer_live("Oxygen?", TEXTS, s, client)
    assert out["answered"] is True and out["citations"] == [] and out["unverified"] == 1


@pytest.mark.parametrize(
    "response,why",
    [
        (reply("not json"), "could not be read"),
        (reply("{}", stop_reason="refusal"), "declined"),
        (reply("{}", stop_reason="max_tokens"), "too long"),
    ],
)
def test_live_problems_are_plain_messages(make_settings, response, why):
    s = make_settings(EXTRACT_MODE="live", ANTHROPIC_API_KEY="k")
    with pytest.raises(ask.AskError, match=why):
        ask.answer_live("Oxygen?", TEXTS, s, FakeClient(response))


def test_live_mode_sends_nothing_when_the_daily_limit_is_used_up(make_settings):
    s = make_settings(EXTRACT_MODE="live", ANTHROPIC_API_KEY="k")
    client = FakeClient(live_reply("x", []))
    with pytest.raises(ask.AskError, match="Daily request limit"):
        ask.answer_live("Oxygen?", TEXTS, s, client, allow=lambda: False)
    assert client.beta.messages.calls == []


def test_live_mode_without_a_key_says_so(make_settings):
    s = make_settings(EXTRACT_MODE="live")
    with pytest.raises(ask.AskError, match="ANTHROPIC_API_KEY"):
        ask.answer_live("Oxygen?", TEXTS, s)


@pytest.fixture
def site(make_settings, kit_rules, sample):
    s = make_settings(
        KIT_PUBLIC="1", KIT_SECRET_KEY="k" * 40, KIT_EDITOR_PASSCODE="open-sesame-123"
    )
    conn = db.connect(s.db_path)
    rid, _ = pipeline.ingest_pdf(conn, s, sample("01-clean-orange"), "a.pdf", "upload")
    pipeline.process(conn, s, kit_rules, rid)
    client = web.create_app(s, kit_rules).test_client()
    client.environ_base["wsgi.url_scheme"] = "https"
    yield client, rid, conn
    conn.close()


def test_only_an_editor_may_ask_and_the_answer_is_kept_with_their_name(site):
    client, rid, conn = site
    refused = client.post(f"/referrals/{rid}/ask", data={"question": "On oxygen?"})
    assert refused.status_code == 403
    assert b"Ask about this referral" not in client.get(f"/referrals/{rid}").data
    client.post("/signin", data={"passcode": "open-sesame-123", "name": "Dana"})
    sent = client.post(
        f"/referrals/{rid}/ask", data={"question": "Is the patient on oxygen?"}
    )
    assert sent.status_code == 302
    row = conn.execute("SELECT asked_by, question, mode FROM question").fetchone()
    assert tuple(row) == ("Dana", "Is the patient on oxygen?", "saved")
    html = client.get(f"/referrals/{rid}").get_data(as_text=True)
    assert (
        "Is the patient on oxygen?" in html and "Room air" in html and "page 2" in html
    )
    assert limits.used(conn, "live_request", 86400) == 0


@pytest.mark.parametrize("question", ["", "hm", "x" * 301])
def test_a_question_must_be_a_sentence_of_sane_length(site, question):
    client, rid, conn = site
    client.post("/signin", data={"passcode": "open-sesame-123", "name": "Dana"})
    assert (
        client.post(f"/referrals/{rid}/ask", data={"question": question}).status_code
        == 400
    )
    assert conn.execute("SELECT COUNT(*) FROM question").fetchone()[0] == 0


def test_questions_are_rate_limited_per_editor(site, monkeypatch):
    client, rid, _ = site
    monkeypatch.setattr(web, "QUESTIONS_PER_HOUR", 1)
    client.post("/signin", data={"passcode": "open-sesame-123", "name": "Dana"})
    assert (
        client.post(
            f"/referrals/{rid}/ask", data={"question": "On oxygen?"}
        ).status_code
        == 302
    )
    again = client.post(f"/referrals/{rid}/ask", data={"question": "On oxygen?"})
    assert again.status_code == 429 and b"Too many questions" in again.data


def test_asking_about_an_unread_or_unknown_referral(site, sample):
    client, rid, conn = site
    client.post("/signin", data={"passcode": "open-sesame-123", "name": "Dana"})
    assert (
        client.post("/referrals/999/ask", data={"question": "On oxygen?"}).status_code
        == 404
    )
