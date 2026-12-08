import json
import re
from html import unescape

import pytest

from kit import limits, shiftnote, web
from kit import shiftnote_qc as qc
from tests.helpers import FakeClient, reply


def load(name):
    from kit import config

    return json.loads((config.ROOT / "rules" / "shiftnote" / name).read_text())


CLIENTS = {c["id"]: c for c in load("clients.json")["clients"]}
SAMPLES = load("sample_drafts.json")
GOALS = CLIENTS["rosa"]["goals"]
ROSA = CLIENTS["rosa"]["sample_jottings"]


# --- the checks ----------------------------------------------------------------------


def sentence(text, evidence, goal_ids=()):
    return {"text": text, "evidence": list(evidence), "goal_ids": list(goal_ids)}


def kinds(problems):
    return {p["kind"] for p in problems}


def test_a_sentence_backed_by_the_jottings_passes():
    s = sentence(
        "At 0730 her blood sugar was 212.", ["0730 FSBS 212 before bkfst"], ["G1"]
    )
    assert qc.check_sentence(s, ROSA, {"G1", "G2", "G3"}) == []


def test_a_quote_that_is_not_in_the_jottings_is_caught():
    s = sentence("The wound is healing well.", ["wound healing well"])
    assert kinds(qc.check_sentence(s, ROSA, set())) == {"quote_not_found"}


def test_a_sentence_with_no_source_is_caught():
    assert kinds(
        qc.check_sentence(sentence("She is doing well.", []), ROSA, set())
    ) == {"no_source"}


def test_a_number_the_jottings_do_not_give_is_caught():
    s = sentence("Blood sugar at 1130 was 148.", ["1130 FSBS"])
    problems = qc.check_sentence(s, ROSA, set())
    assert kinds(problems) == {"number_not_in_source"}
    assert "148" in problems[0]["detail"]


def test_a_number_from_a_line_the_sentence_does_not_cite_is_still_caught():
    # 212 is in the jottings, but not in the line this sentence cites.
    s = sentence("Blood sugar at 1130 was 212.", ["1130 FSBS ?? she forgot to check"])
    assert kinds(qc.check_sentence(s, ROSA, set())) == {"number_not_in_source"}


def test_saying_staff_gave_a_medication_is_caught():
    s = sentence("Staff administered metformin.", ["took own metformin w/ bkfst"])
    assert kinds(qc.check_sentence(s, ROSA, set())) == {"staff_gave_med"}


def test_a_goal_that_is_not_in_the_care_plan_is_caught():
    s = sentence("She logged it.", ["logged it"], ["G9"])
    assert kinds(qc.check_sentence(s, ROSA, {"G1"})) == {"unknown_goal"}


def test_quotes_match_despite_case_spacing_and_curly_quotes():
    s = sentence("She logged it.", ["R  CHECKED herself,\nlogged it"])
    assert qc.check_sentence(s, ROSA, set()) == []
    s = sentence("She forgot.", ["she forgot to check"])
    assert qc.check_sentence(s, "she forgot to check", set()) == []


def test_jottings_left_out_and_goals_without_evidence_are_listed():
    draft = {
        "sections": [
            {
                "name": "Observations",
                "sentences": [
                    sentence("Dressing dry.", ["L foot dressing dry/intact"], ["G2"])
                ],
            }
        ],
        "unclear": [],
    }
    checked = qc.check_draft(draft, ROSA, GOALS)
    assert len(checked["left_out"]) == len(ROSA.splitlines()) - 1
    assert [g["id"] for g in checked["goals_without_evidence"]] == ["G1", "G3"]


@pytest.mark.parametrize("cid", sorted(CLIENTS))
def test_every_sample_draft_is_fully_backed_by_its_jottings(cid):
    checked = qc.check_draft(
        SAMPLES[cid]["good"], CLIENTS[cid]["sample_jottings"], CLIENTS[cid]["goals"]
    )
    flagged = [
        (s["text"], s["problems"])
        for sec in checked["draft"]["sections"]
        for s in sec["sentences"]
        if s["problems"]
    ]
    assert flagged == []
    assert checked["left_out"] == []
    assert checked["summary"]["sentences"] >= 5


@pytest.mark.parametrize("cid", sorted(CLIENTS))
def test_every_mistakes_draft_is_caught_on_each_planted_mistake(cid):
    bad = SAMPLES[cid]["with_mistakes"]
    checked = qc.check_draft(
        bad, CLIENTS[cid]["sample_jottings"], CLIENTS[cid]["goals"]
    )
    found = set()
    for sec in checked["draft"]["sections"]:
        for s in sec["sentences"]:
            found |= kinds(s["problems"])
    assert {"number_not_in_source", "quote_not_found", "staff_gave_med"} <= found
    assert checked["left_out"], "a mistakes draft also drops a jotting"


def test_sample_sections_match_the_note_format():
    names = [s["name"] for s in load("note_format.json")["sections"]]
    for cid in CLIENTS:
        for kind, draft in SAMPLES[cid].items():
            assert [s["name"] for s in draft["sections"]] == names, (cid, kind)


# --- privacy --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "ssn 123-45-6789",
        "called her at (714) 555-0199",
        "her cell 714-555-0199",
        "email jo.smith@example.com",
        "DOB 3/14/1961",
        "born 03-14-61",
        "chart 48213377",
        "MRN on file",
        "lives at 1420 West Chapman Ave",
    ],
)
def test_identifiers_block_the_send(text):
    assert qc.privacy_scan(text)["blocking"]


@pytest.mark.parametrize("cid", sorted(CLIENTS))
def test_sample_jottings_raise_no_privacy_flag(cid):
    scan = qc.privacy_scan(CLIENTS[cid]["sample_jottings"], CLIENTS[cid]["label"])
    assert scan == {"blocking": [], "warnings": []}


def test_vitals_times_and_scores_are_not_mistaken_for_identifiers():
    text = "BP 148/92, T 98.4, O2 sat 93%, pain 3/10, 0730 FSBS 212, walked 8 min"
    assert qc.privacy_scan(text)["blocking"] == []


def test_a_possible_name_warns_but_a_clinic_does_not():
    assert qc.privacy_scan("talked to Maria Gonzalez")["warnings"]
    assert qc.privacy_scan("called Wound Clinic")["warnings"] == []


# --- the pages ------------------------------------------------------------------------


@pytest.fixture
def site(make_settings, kit_rules):
    def build(**env):
        s = make_settings(**env)
        client = web.create_app(s, kit_rules).test_client()
        client.environ_base["wsgi.url_scheme"] = "https"
        html = client.get("/shift-note").get_data(as_text=True)
        token = re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)
        return client, token, s

    return build


def post_draft(client, token, cid="rosa", jottings=None, **extra):
    data = {
        "csrf_token": token,
        "client": cid,
        "jottings": CLIENTS[cid]["sample_jottings"] if jottings is None else jottings,
        "invented": "1",
    }
    data.update(extra)
    return client.post("/shift-note/draft", data=data)


def review_fields(html):
    """The review form's fields, as a browser would submit them."""
    form = html.split('class="shiftnote-review"', 1)[1].split("</form>", 1)[0]
    data = {}
    for m in re.finditer(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', form):
        data[m.group(1)] = unescape(m.group(2))
    for m in re.finditer(
        r'<textarea[^>]*name="([^"]+)"[^>]*>(.*?)</textarea>', form, re.S
    ):
        data[m.group(1)] = unescape(m.group(2))
    for m in re.finditer(r'name="(s\d+_decision)" value="(\w+)" checked', form):
        data[m.group(1)] = m.group(2)
    return data


def test_the_page_is_in_the_nav_and_says_sample_mode(site):
    client, _, _ = site()
    html = client.get("/referrals").get_data(as_text=True)
    assert 'href="/shift-note"' in html
    page = client.get("/shift-note").get_data(as_text=True)
    assert "Sample mode" in page and "Invented clients only" in page
    assert "How it keeps you safe" in page and "Your words are never saved" in page
    assert "Nothing is saved" not in page  # finishing a note now keeps a count


def test_sample_jottings_fill_the_form(site):
    client, _, _ = site()
    html = client.get("/shift-note?client=dale&sample=1").get_data(as_text=True)
    assert "am vitals: T 98.4" in html


@pytest.mark.parametrize("cid", sorted(CLIENTS))
def test_sample_jottings_are_drafted_and_checked(site, cid):
    client, token, _ = site()
    r = post_draft(client, token, cid)
    html = r.get_data(as_text=True)
    assert r.status_code == 200
    assert "not by AI" in html and "match your jottings" in html
    assert "need a look" not in html
    # Each keep/remove pair is a named group, so a screen reader knows which sentence it is.
    n = html.count('<fieldset class="shiftnote-decision">')
    assert n >= 5
    assert html.count("<legend>Sentence ") == n
    assert f"<legend>Sentence 1 of {n}: keep or remove?</legend>" in html
    assert 'aria-describedby="s0_source"' in html


def test_windows_line_endings_still_match_the_sample(site):
    client, token, _ = site()
    r = post_draft(client, token, jottings=ROSA.replace("\n", "\r\n"))
    assert r.status_code == 200


def test_other_jottings_are_not_drafted_while_live_mode_is_off(site, monkeypatch):
    def no_call(*a, **k):
        raise AssertionError("no API call in sample mode")

    monkeypatch.setattr(shiftnote, "make_client", no_call)
    client, token, _ = site(ANTHROPIC_API_KEY="sk-test")
    r = post_draft(client, token, jottings="BP 120/80, took own meds")
    assert r.status_code == 409
    assert "Live AI drafting is off" in r.get_data(as_text=True)


def test_the_invented_client_box_must_be_ticked(site):
    client, token, _ = site()
    r = post_draft(client, token, invented="")
    assert r.status_code == 400
    assert "confirm the client is invented" in r.get_data(as_text=True)


def test_identifying_information_is_refused_before_anything_is_sent(site, monkeypatch):
    calls = []
    monkeypatch.setattr(shiftnote, "make_client", lambda s: calls.append(s))
    client, token, _ = site(EXTRACT_MODE="live", ANTHROPIC_API_KEY="sk-test")
    r = post_draft(client, token, jottings="pt DOB 3/14/1961 BP 140/90")
    html = r.get_data(as_text=True)
    assert r.status_code == 422
    assert "Nothing was sent" in html and "3/14/1961" in html
    assert calls == []


def test_a_possible_name_needs_confirming(site):
    client, token, _ = site()
    r = post_draft(client, token, jottings=ROSA + "\ntalked to Maria Gonzalez")
    assert r.status_code == 422
    assert "Maria Gonzalez" in r.get_data(as_text=True)


def test_the_mistakes_demo_shows_what_the_checks_catch(site):
    client, token, _ = site()
    r = client.post(
        "/shift-note/mistakes", data={"csrf_token": token, "client": "rosa"}
    )
    html = r.get_data(as_text=True)
    assert r.status_code == 200
    assert "need a look" in html and "planted" in html
    assert "does not appear in the jottings" in html
    assert "Not in the draft" in html


def test_finish_with_every_sentence_kept_gives_a_note_to_copy(site):
    client, token, _ = site()
    data = review_fields(post_draft(client, token).get_data(as_text=True))
    data["csrf_token"] = token
    r = client.post("/shift-note/finish", data=data)
    html = r.get_data(as_text=True)
    assert r.status_code == 200
    note = re.search(r'<textarea id="note"[^>]*>(.*?)</textarea>', html, re.S).group(1)
    assert note.startswith("Observations: At 0730, Rosa M. checked")
    assert "Coordination: Staff called the wound clinic" in note
    assert 'data-copy="note"' in html
    assert '<label for="note">' in html


def test_a_flagged_sentence_cannot_be_kept_without_a_fix_or_a_check(site):
    client, token, _ = site()
    r = client.post(
        "/shift-note/mistakes", data={"csrf_token": token, "client": "rosa"}
    )
    data = review_fields(r.get_data(as_text=True))
    data["csrf_token"] = token
    n = int(data["count"])
    for i in range(n):
        data[f"s{i}_decision"] = "keep"
    refused = client.post("/shift-note/finish", data=data)
    assert refused.status_code == 400
    assert "still has a problem" in refused.get_data(as_text=True)

    for i in range(n):
        data[f"s{i}_confirm"] = "1"
    assert client.post("/shift-note/finish", data=data).status_code == 200


def test_removed_sentences_are_left_out_of_the_note(site):
    client, token, _ = site()
    r = client.post(
        "/shift-note/mistakes", data={"csrf_token": token, "client": "rosa"}
    )
    data = review_fields(r.get_data(as_text=True))
    data["csrf_token"] = token
    for i in range(int(data["count"])):
        bad = "148" in data[f"s{i}_text"] or "healing well" in data[f"s{i}_text"]
        data[f"s{i}_decision"] = "remove" if bad else "keep"
        if "administered" in data[f"s{i}_text"]:
            data[f"s{i}_text"] = "Staff observed Rosa M. take her own metformin."
    r = client.post("/shift-note/finish", data=data)
    html = r.get_data(as_text=True)
    assert r.status_code == 200
    assert "148" not in html.split('id="note"')[1].split("</textarea>")[0]
    assert "removed 2" in html


def test_an_edit_that_adds_an_unsupported_number_is_flagged_again(site):
    client, token, _ = site()
    data = review_fields(post_draft(client, token).get_data(as_text=True))
    data["csrf_token"] = token
    data["s0_text"] = "At 0730 her blood sugar was 250."
    r = client.post("/shift-note/finish", data=data)
    assert r.status_code == 400
    assert "250" in r.get_data(as_text=True)


def test_every_sentence_needs_a_decision(site):
    client, token, _ = site()
    data = review_fields(post_draft(client, token).get_data(as_text=True))
    data["csrf_token"] = token
    del data["s0_decision"]
    r = client.post("/shift-note/finish", data=data)
    assert r.status_code == 400
    assert "keep or remove" in r.get_data(as_text=True)


# --- live mode (off for the demo; tested with a fake client) ---------------------------


def live_draft_json():
    return json.dumps(SAMPLES["dale"]["good"])


def test_live_mode_drafts_through_claude_with_the_schema(site, monkeypatch):
    fake = FakeClient(reply(live_draft_json()))
    monkeypatch.setattr(shiftnote, "make_client", lambda s: fake)
    client, token, s = site(EXTRACT_MODE="live", ANTHROPIC_API_KEY="sk-test")
    r = post_draft(client, token, "dale", jottings="am vitals: T 98.4, HR 88")
    assert r.status_code == 200
    assert "Drafted by AI" in r.get_data(as_text=True)
    call = fake.beta.messages.calls[0]
    assert call["output_config"]["format"]["type"] == "json_schema"
    assert (
        "<jottings>\nam vitals: T 98.4, HR 88\n</jottings>"
        in call["messages"][0]["content"]
    )
    from kit import db

    assert limits.used(db.connect(s.db_path), "live_request", 86400) == 1


def test_live_mode_on_a_public_site_needs_sign_in_first(site, monkeypatch):
    monkeypatch.setattr(shiftnote, "make_client", lambda s: pytest.fail("no call"))
    client, token, _ = site(
        EXTRACT_MODE="live",
        ANTHROPIC_API_KEY="sk-test",
        KIT_PUBLIC="1",
        KIT_SECRET_KEY="k" * 40,
        KIT_EDITOR_PASSCODE="open-sesame-123",
    )
    r = post_draft(client, token, jottings="BP 120/80, took own meds")
    assert r.status_code == 403  # the sign-in gate answers before live mode is reached
    assert 'action="/signin"' in r.get_data(as_text=True)


@pytest.mark.parametrize(
    "response, why",
    [
        (reply("", stop_reason="refusal"), "declined"),
        (reply("{", stop_reason="max_tokens"), "cut off"),
        (reply("not json"), "could not be read"),
    ],
)
def test_live_problems_are_plain_messages(site, monkeypatch, response, why):
    monkeypatch.setattr(shiftnote, "make_client", lambda s: FakeClient(response))
    client, token, _ = site(EXTRACT_MODE="live", ANTHROPIC_API_KEY="sk-test")
    r = post_draft(client, token, jottings="BP 120/80, took own meds")
    assert r.status_code == 503
    assert why in r.get_data(as_text=True)


def test_tidy_keeps_the_format_order_and_drops_unknown_sections():
    fmt = load("note_format.json")
    raw = {
        "sections": [
            {"name": "Teaching", "sentences": [sentence("Taught.", ["x"])]},
            {"name": "Made up", "sentences": [sentence("Dropped.", ["x"])]},
            {"name": "Observations", "sentences": [sentence("  ", ["x"])]},
        ],
        "unclear": [{"jotting": "x", "question": ""}],
    }
    out = shiftnote.tidy(raw, fmt)
    assert [s["name"] for s in out["sections"]] == [s["name"] for s in fmt["sections"]]
    texts = [x["text"] for s in out["sections"] for x in s["sentences"]]
    assert texts == ["Taught."] and out["unclear"] == []


# --- G10: a content-free count of each finished note ---------------------------------

PLANTED = "Planted sentence zq7x: Rosa walked to the moon at 0730."


def _finish_rosa_mistakes(client, token, plant=False):
    """Finish the planted-mistakes draft: remove the two invented sentences, rewrite the
    'administered' one, keep the rest."""
    r = client.post(
        "/shift-note/mistakes", data={"csrf_token": token, "client": "rosa"}
    )
    data = review_fields(r.get_data(as_text=True))
    data["csrf_token"] = token
    for i in range(int(data["count"])):
        text = data[f"s{i}_text"]
        bad = "148" in text or "healing well" in text
        data[f"s{i}_decision"] = "remove" if bad else "keep"
        if "administered" in text:
            data[f"s{i}_text"] = "Staff observed Rosa M. take her own metformin."
        if plant and text.startswith("At 0730"):
            data[f"s{i}_text"] = PLANTED
            data[f"s{i}_confirm"] = "1"
    return client.post("/shift-note/finish", data=data)


def usage_rows(s):
    from kit import db

    conn = db.connect(s.db_path)
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS shiftnote_usage (id INTEGER PRIMARY KEY)"
        )
        return [dict(r) for r in conn.execute("SELECT * FROM shiftnote_usage")]
    finally:
        conn.close()


def test_finishing_a_note_records_counts(site):
    client, token, s = site()
    r = _finish_rosa_mistakes(client, token)
    assert r.status_code == 200
    rows = usage_rows(s)
    assert len(rows) == 1
    row = rows[0]
    assert row["mode"] == "mistakes" and row["login"] is None
    assert (row["kept"], row["removed"], row["edited"], row["confirmed"]) == (
        4,
        2,
        1,
        0,
    )
    assert row["flag_invented_number"] == 1
    assert row["flag_missing_quote"] == 1
    assert row["flag_staff_gave_med"] == 1
    assert row["flag_other"] == 0
    assert row["left_out_jottings"] == 2


def test_a_clean_sample_note_counts_no_flags_and_no_edits(site):
    client, token, s = site()
    data = review_fields(post_draft(client, token, "dale").get_data(as_text=True))
    data["csrf_token"] = token
    assert client.post("/shift-note/finish", data=data).status_code == 200
    (row,) = usage_rows(s)
    assert row["mode"] == "sample"
    assert (row["kept"], row["removed"], row["edited"]) == (5, 0, 0)
    flags = [row[k] for k in row if k.startswith("flag_")] + [row["left_out_jottings"]]
    assert flags == [0, 0, 0, 0, 0]


def test_a_refused_finish_records_nothing(site):
    client, token, s = site()
    r = client.post(
        "/shift-note/mistakes", data={"csrf_token": token, "client": "rosa"}
    )
    data = review_fields(r.get_data(as_text=True))
    data["csrf_token"] = token
    for i in range(int(data["count"])):
        data[f"s{i}_decision"] = "keep"
    assert client.post("/shift-note/finish", data=data).status_code == 400
    assert usage_rows(s) == []


def test_no_note_text_jottings_or_client_name_is_ever_written(site):
    client, token, s = site()
    r = _finish_rosa_mistakes(client, token, plant=True)
    assert r.status_code == 200
    assert PLANTED in r.get_data(as_text=True)  # it really was in the finished note
    assert len(usage_rows(s)) == 1
    stored = b"".join(
        p.read_bytes()
        for p in s.db_path.parent.glob(s.db_path.name + "*")
        if p.is_file()
    )
    # Positive control: the byte search can see what this feature does write.
    assert b"mistakes" in stored
    for secret in (
        PLANTED,
        "zq7x",
        "Staff observed Rosa M. take her own metformin.",
        "Rosa M.",
        "took own metformin w/ bkfst",
        "1130 FSBS ?? she forgot to check",
    ):
        assert secret.encode() not in stored, secret


def test_the_finish_page_says_what_is_recorded(site):
    client, token, _ = site()
    html = _finish_rosa_mistakes(client, token).get_data(as_text=True)
    assert "keeps a count, not the note" in html
    assert "This page does not save it" not in html


def test_status_page_shows_shift_note_totals(make_settings, kit_rules):
    from kit import auth

    admin = auth.account_line("dana", "Dana", "admin", "open-sesame-123")
    s = make_settings(KIT_PUBLIC="1", KIT_SECRET_KEY="k" * 40, KIT_ACCOUNTS=admin)
    client = web.create_app(s, kit_rules).test_client()
    client.environ_base["wsgi.url_scheme"] = "https"
    page = client.get("/signin").get_data(as_text=True)
    token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
    signed = client.post(
        "/signin",
        data={"csrf_token": token, "passcode": "open-sesame-123", "name": "dana"},
    )
    assert signed.status_code == 302
    empty = client.get("/admin/status").get_data(as_text=True)
    assert "Shift notes" in empty and "No shift note has been finished yet" in empty

    html = client.get("/shift-note").get_data(as_text=True)
    token = re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)
    assert _finish_rosa_mistakes(client, token).status_code == 200
    (row,) = usage_rows(s)
    assert row["login"] == "Dana"
    page = client.get("/admin/status").get_data(as_text=True)
    section = page.split("<h2>Shift notes</h2>", 1)[1].split("<h2>", 1)[0]
    assert "bad-draft demo 1" in section
    assert "4 / 2 / 1" in section
    assert "Rosa" not in section
