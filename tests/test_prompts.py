import shutil

import pytest

from kit import config, db, pipeline, prompts, rules, web


@pytest.fixture
def rules_dir(tmp_path):
    target = tmp_path / "rules"
    shutil.copytree(config.ROOT / "rules", target)
    return target


def write(rules_dir, text):
    (rules_dir / "prompts.yaml").write_text(text)


GOOD = """
prompts:
  - id: missing-items
    title: Ask the hospital for what is missing
    when: The packet is incomplete.
    prompt: |
      Write a short request to {hospital} for: {missing_items}
    verify:
      - Every item you ask for is really missing.
    never:
      - The patient's name.
"""


def test_shipped_prompts_load_with_every_part(kit_rules):
    assert len(kit_rules.prompts) >= 3
    for entry in kit_rules.prompts:
        assert entry["title"] and entry["when"] and entry["prompt"]
        assert entry["verify"] and entry["never"]


def test_a_prompt_file_is_read(rules_dir):
    write(rules_dir, GOOD)
    loaded = rules.load_rules(rules_dir).prompts
    assert [p["id"] for p in loaded] == ["missing-items"]


@pytest.mark.parametrize(
    "bad,why",
    [
        (GOOD.replace("{hospital}", "{patient_name}"), "identif"),
        (GOOD.replace("{hospital}", "{date_of_birth}"), "identif"),
        (GOOD.replace("{hospital}", "{shoe_size}"), "unknown placeholder"),
        (
            GOOD.replace(
                "    verify:\n      - Every item you ask for is really missing.\n", ""
            ),
            "verify",
        ),
        (GOOD.replace("id: missing-items", "id: Missing Items!"), "id"),
        (GOOD + GOOD.split("prompts:\n")[1], "twice"),
        (GOOD.replace("    title:", "    colour: red\n    title:"), "unknown key"),
    ],
)
def test_a_bad_prompt_file_stops_the_start_with_a_reason(rules_dir, bad, why):
    write(rules_dir, bad)
    with pytest.raises(rules.RuleError, match=why):
        rules.load_rules(rules_dir)


@pytest.fixture
def filled(settings, kit_rules, sample):
    conn = db.connect(settings.db_path)
    rid, _ = pipeline.ingest_pdf(
        conn, settings, sample("04-missing-docs-riverside"), "a.pdf", "upload"
    )
    pipeline.process(conn, settings, kit_rules, rid)
    view = pipeline.load_view(conn, kit_rules, rid)
    conn.close()
    return rid, view


def test_filling_uses_the_referrals_facts_and_never_the_name(filled, kit_rules):
    _, view = filled
    values = {f["name"]: f["value"] for f in view["fields"]}
    entry = {
        "prompt": "From {hospital} in {county}. Missing:\n{missing_items}\nO2: {oxygen}"
    }
    text = prompts.fill(entry, view)
    assert values["hospital"] in text and values["county"] in text
    assert "{" not in text and values["patient_name"] not in text
    assert all(m.reason in text for m in view["missing"]) and view["missing"]
    for entry in kit_rules.prompts:
        assert values["patient_name"] not in prompts.fill(entry, view)


def test_an_unstated_fact_reads_not_stated(filled):
    _, view = filled
    view = dict(view, fields=[dict(f, value=None) for f in view["fields"]])
    assert (
        prompts.fill({"prompt": "County: {county}"}, view)
        == "County: [not stated in the packet]"
    )


def test_library_and_filled_pages_need_sign_in(make_settings, kit_rules, sample):
    s = make_settings(
        KIT_PUBLIC="1", KIT_SECRET_KEY="k" * 40, KIT_EDITOR_PASSCODE="open-sesame-123"
    )
    conn = db.connect(s.db_path)
    rid, _ = pipeline.ingest_pdf(conn, s, sample("01-clean-orange"), "a.pdf", "upload")
    pipeline.process(conn, s, kit_rules, rid)
    conn.close()
    client = web.create_app(s, kit_rules).test_client()
    client.environ_base["wsgi.url_scheme"] = "https"
    pid = kit_rules.prompts[0]["id"]
    assert client.get("/prompts").status_code == 403
    assert client.get(f"/referrals/{rid}/prompts/{pid}").status_code == 403
    client.post("/signin", data={"passcode": "open-sesame-123", "name": "Dana"})
    page = client.get("/prompts")
    assert (
        page.status_code == 200 and kit_rules.prompts[0]["title"].encode() in page.data
    )
    assert b"What to check afterwards" in page.data and b"Never include" in page.data
    ready = client.get(f"/referrals/{rid}/prompts/{pid}")
    assert (
        ready.status_code == 200
        and b"data-copy=" in ready.data
        and b"<textarea" in ready.data
    )
    assert client.get(f"/referrals/{rid}/prompts/nope").status_code == 404
    assert client.get(f"/referrals/999/prompts/{pid}").status_code == 404


def test_guide_page_is_public_and_says_the_essentials(settings, kit_rules):
    client = web.create_app(settings, kit_rules).test_client()
    page = client.get("/guide")
    html = page.get_data(as_text=True)
    assert page.status_code == 200
    for phrase in (
        "What this tool does",
        "Check the source",
        "Never put",
        "Unverified",
    ):
        assert phrase in html, phrase
    assert "/guide" in client.get("/board").get_data(as_text=True)
    assert "/prompts" in client.get("/board").get_data(as_text=True)
