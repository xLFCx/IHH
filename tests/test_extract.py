import base64
import json

import pytest

from kit import config, extract, schema
from tests.helpers import FakeClient, make_extraction, reply

INDEX = json.loads((config.ROOT / "fixtures" / "index.json").read_text())
SLUG = "01-clean-orange"
PDF = config.ROOT / "samples" / f"{SLUG}.pdf"


def test_fixtures_mode_returns_the_saved_result(settings):
    data = extract.extract(PDF, INDEX[SLUG], settings)
    assert schema.values(data["fields"])["patient_name"] == "Marisol Quintero-Hale"
    assert data["page_count"] == 11


def test_fixtures_mode_explains_an_unknown_pdf(settings):
    with pytest.raises(schema.ExtractionError, match="only knows the sample packets"):
        extract.extract(PDF, "0" * 64, settings)


def test_corrupt_fixture_is_an_extraction_error(make_settings, tmp_path):
    (tmp_path / "abc.json").write_text("{not json")
    s = make_settings(KIT_FIXTURES_DIR=str(tmp_path))
    with pytest.raises(schema.ExtractionError, match="not valid JSON"):
        extract.extract(PDF, "abc", s)


def test_unknown_mode_is_refused(make_settings):
    with pytest.raises(schema.ExtractionError, match="EXTRACT_MODE"):
        extract.extract(PDF, INDEX[SLUG], make_settings(EXTRACT_MODE="magic"))


def test_live_mode_without_a_key_says_so(make_settings):
    with pytest.raises(schema.ExtractionError, match="ANTHROPIC_API_KEY"):
        extract.extract(PDF, INDEX[SLUG], make_settings(EXTRACT_MODE="live"))


def test_live_request_shape(make_settings):
    client = FakeClient(reply(json.dumps(make_extraction())))
    s = make_settings(EXTRACT_MODE="live")
    data = extract.extract(PDF, INDEX[SLUG], s, client)
    assert schema.values(data["fields"])["county"] == "Orange"
    (call,) = client.beta.messages.calls
    assert call["model"] == "claude-opus-5-5"
    assert call["betas"] == [extract.FALLBACK_BETA] and call["fallbacks"] == "default"
    assert call["output_config"]["format"] == {
        "type": "json_schema",
        "schema": schema.json_schema(),
    }
    for banned in ("thinking", "temperature", "tool_choice"):
        assert banned not in call
    document, text = call["messages"][0]["content"]
    assert document["type"] == "document"
    assert document["source"]["media_type"] == "application/pdf"
    assert base64.standard_b64decode(document["source"]["data"]) == PDF.read_bytes()
    assert text["type"] == "text"
    assert call["messages"][-1]["role"] == "user"


def test_system_prompt_marks_the_packet_as_untrusted_and_lists_allowed_values():
    prompt = extract.system_prompt()
    assert "untrusted" in prompt and "embedded_instructions" in prompt
    assert "oxygen: one of none, portable, continuous_high_flow" in prompt
    assert "Never infer" in prompt


@pytest.mark.parametrize(
    "response,match",
    [
        (reply("", "refusal"), "declined"),
        (reply("{", "max_tokens"), "too much output"),
        (reply("not json"), "invalid JSON"),
        (reply(json.dumps({"page_count": 1})), "missing or the wrong type"),
    ],
)
def test_live_failures_become_extraction_errors(make_settings, response, match):
    s = make_settings(EXTRACT_MODE="live")
    with pytest.raises(schema.ExtractionError, match=match):
        extract.extract(PDF, INDEX[SLUG], s, FakeClient(response))


def test_model_output_outside_the_allowed_values_is_rejected(make_settings):
    bad = make_extraction(
        fields=[
            {
                "name": "county",
                "value": "Orange County",
                "page": 1,
                "quote": "County of residence: Orange County",
                "confidence": "high",
            }
        ]
    )
    s = make_settings(EXTRACT_MODE="live")
    with pytest.raises(schema.ExtractionError, match="not one of"):
        extract.extract(PDF, INDEX[SLUG], s, FakeClient(reply(json.dumps(bad))))


def test_unexpected_stop_reason_is_named(make_settings):
    s = make_settings(EXTRACT_MODE="live")
    client = FakeClient(reply(json.dumps(make_extraction()), "pause_turn"))
    with pytest.raises(schema.ExtractionError, match="stopped early.*pause_turn"):
        extract.extract(PDF, INDEX[SLUG], s, client)


def test_pdf_too_large_for_the_api_is_refused_before_any_call(
    make_settings, monkeypatch
):
    monkeypatch.setattr(extract, "LIVE_MAX_PDF_BYTES", 10)
    client = FakeClient(reply(json.dumps(make_extraction())))
    with pytest.raises(schema.ExtractionError, match="too large to send"):
        extract.extract(PDF, INDEX[SLUG], make_settings(EXTRACT_MODE="live"), client)
    assert client.beta.messages.calls == []


def test_real_client_gives_up_in_minutes_not_tens_of_minutes(make_settings):
    s = make_settings(EXTRACT_MODE="live", ANTHROPIC_API_KEY="test-key-not-real")
    client = extract.make_client(s)
    # No hidden retries: every request the kit sends is one the daily limit counted.
    assert client.timeout == 180 and client.max_retries == 0
