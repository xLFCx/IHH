import json
from types import SimpleNamespace

import anthropic
import httpx2 as httpx
import pytest

from kit import assess, config, criteria
from kit.schema import ExtractionError
from tests.helpers import reply


@pytest.fixture(scope="module")
def crit():
    return criteria.load(config.ROOT / "rules")


class _Stream:
    def __init__(self, response):
        self.response = response

    def __enter__(self):
        if isinstance(self.response, Exception):
            raise self.response
        return self

    def __exit__(self, *exc):
        return False

    def get_final_message(self):
        return self.response


class StreamClient:
    def __init__(self, response):
        self.calls = []
        outer = self

        class _M:
            def stream(self, **kwargs):
                outer.calls.append(kwargs)
                return _Stream(response)

        self.beta = SimpleNamespace(messages=_M())


def grading(**over):
    data = {
        "grades": [
            {
                "rule_id": "CARD-6",
                "status": "fail",
                "page": 2,
                "quote": "labetalol IV push",
                "reason": "IV BP med today",
            },
            {
                "rule_id": "ADL-1",
                "status": "pass",
                "page": 1,
                "quote": None,
                "reason": "",
            },
        ],
        "contradictions": [
            {
                "topic": "Living situation",
                "first": {"page": 1, "quote": "lives with sister"},
                "second": {"page": 3, "quote": "unhoused"},
            }
        ],
    }
    data.update(over)
    return data


def test_schema_lists_every_rule_id(crit):
    schema = assess.json_schema(crit)
    item = schema["properties"]["grades"]["items"]
    assert set(item["properties"]["rule_id"]["enum"]) == set(crit.by_id)
    assert item["properties"]["status"]["enum"] == list(criteria.STATUSES)
    assert item["additionalProperties"] is False


def test_prompt_names_rules_and_redaction_guidance(crit):
    prompt = assess.system_prompt(crit)
    assert "CARD-6" in prompt and "NEU-X5" in prompt and "DOC-10" in prompt
    assert "black" in prompt.lower()  # redaction boxes are not missing data
    assert "untrusted" in prompt.lower()
    assert "not_applicable" in prompt


def test_validate_normalises(crit):
    out = assess.validate(grading(), crit, page_count=3)
    assert [g["rule_id"] for g in out["grades"]] == ["CARD-6", "ADL-1"]
    assert out["contradictions"][0]["second"]["page"] == 3


@pytest.mark.parametrize(
    "bad, why",
    [
        (
            {
                "grades": [
                    {
                        "rule_id": "NOPE-1",
                        "status": "pass",
                        "page": None,
                        "quote": None,
                        "reason": "",
                    }
                ]
            },
            "NOPE-1",
        ),
        (
            {
                "grades": [
                    {
                        "rule_id": "ADL-1",
                        "status": "maybe",
                        "page": None,
                        "quote": None,
                        "reason": "",
                    }
                ]
            },
            "status",
        ),
        (
            {
                "grades": [
                    {
                        "rule_id": "ADL-1",
                        "status": "pass",
                        "page": None,
                        "quote": None,
                        "reason": "",
                    }
                ]
                * 2
            },
            "twice",
        ),
        ({"grades": "x"}, "grades"),
    ],
)
def test_validate_refuses(crit, bad, why):
    with pytest.raises(ExtractionError, match=why):
        assess.validate(grading(**bad), crit, page_count=3)


def test_page_beyond_pdf_is_kept_for_verification_to_flag(crit):
    data = grading(
        grades=[
            {
                "rule_id": "ADL-1",
                "status": "pass",
                "page": 9,
                "quote": "x",
                "reason": "",
            }
        ]
    )
    out = assess.validate(data, crit, page_count=3)
    assert out["grades"][0]["page"] == 9


def test_fixture_mode_reads_saved_grading(crit, make_settings, tmp_path):
    fixtures = tmp_path / "fx"
    fixtures.mkdir()
    (fixtures / "abc.assess.json").write_text(json.dumps(grading()))
    settings = make_settings(KIT_FIXTURES_DIR=str(fixtures))
    out = assess.assess(tmp_path / "x.pdf", "abc", settings, crit, page_count=3)
    assert out["grades"][0]["rule_id"] == "CARD-6"


def test_fixture_mode_without_saved_grading_is_a_plain_error(crit, settings, tmp_path):
    with pytest.raises(ExtractionError, match="No saved grading"):
        assess.assess(tmp_path / "x.pdf", "nope", settings, crit, page_count=3)


def test_every_sample_has_a_saved_grading(crit, settings):
    index = json.loads((settings.fixtures_dir / "index.json").read_text())
    for sha in index.values():
        path = settings.fixtures_dir / f"{sha}.assess.json"
        data = json.loads(path.read_text())
        assess.validate(data, crit, page_count=20)


def test_live_streams_with_schema_and_pdf(crit, make_settings, tmp_path):
    pdf = tmp_path / "p.pdf"
    pdf.write_bytes(b"%PDF-1.4 tiny")
    settings = make_settings(EXTRACT_MODE="live", ANTHROPIC_API_KEY="sk-test")
    client = StreamClient(reply(json.dumps(grading())))
    out = assess.assess(pdf, "sha", settings, crit, page_count=3, client=client)
    assert out["grades"][0]["status"] == "fail"
    (call,) = client.calls
    assert call["output_config"]["format"]["schema"] == assess.json_schema(crit)
    assert call["fallbacks"] == "default"
    assert call["max_tokens"] >= 32000
    document, _text = call["messages"][0]["content"]
    assert document["source"]["media_type"] == "application/pdf"


def test_live_respects_the_daily_limit(crit, make_settings, tmp_path):
    pdf = tmp_path / "p.pdf"
    pdf.write_bytes(b"%PDF-1.4 tiny")
    settings = make_settings(EXTRACT_MODE="live", ANTHROPIC_API_KEY="sk-test")
    client = StreamClient(reply("{}"))
    with pytest.raises(ExtractionError, match="Daily request limit"):
        assess.assess(pdf, "sha", settings, crit, 3, client=client, allow=lambda: False)
    assert client.calls == []


@pytest.mark.parametrize(
    "response, why",
    [
        (reply("{}", stop_reason="max_tokens"), "too much output"),
        (reply("{}", stop_reason="refusal"), "declined"),
        (reply("not json"), "invalid JSON"),
        (
            anthropic.APIConnectionError(
                request=httpx.Request("POST", "https://api.invalid/v1/messages")
            ),
            "Could not reach",
        ),
    ],
)
def test_live_problems_are_plain_messages(crit, make_settings, tmp_path, response, why):
    pdf = tmp_path / "p.pdf"
    pdf.write_bytes(b"%PDF-1.4 tiny")
    settings = make_settings(EXTRACT_MODE="live", ANTHROPIC_API_KEY="sk-test")
    with pytest.raises(ExtractionError, match=why):
        assess.assess(pdf, "sha", settings, crit, 3, client=StreamClient(response))
