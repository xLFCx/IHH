import pytest

from kit import schema
from tests.helpers import make_extraction


def test_valid_extraction_is_filled_out_to_every_field():
    out = schema.validate(make_extraction())
    assert [f["name"] for f in out["fields"]] == list(schema.FIELDS)
    vals = schema.values(out["fields"])
    assert vals["county"] == "Orange" and vals["mobility"] is None


def test_null_value_drops_page_and_quote():
    field = {
        "name": "oxygen",
        "value": None,
        "page": 2,
        "quote": "x",
        "confidence": "low",
    }
    out = schema.validate(make_extraction(fields=[field]))
    oxygen = next(f for f in out["fields"] if f["name"] == "oxygen")
    assert oxygen == {
        "name": "oxygen",
        "value": None,
        "page": None,
        "quote": None,
        "confidence": None,
    }


@pytest.mark.parametrize(
    "field,match",
    [
        (
            {
                "name": "shoe_size",
                "value": "9",
                "page": 1,
                "quote": "q",
                "confidence": "high",
            },
            "unknown field",
        ),
        (
            {
                "name": "county",
                "value": "Orange County",
                "page": 1,
                "quote": "q",
                "confidence": "high",
            },
            "not one of",
        ),
        (
            {
                "name": "county",
                "value": "Orange",
                "page": 9,
                "quote": "q",
                "confidence": "high",
            },
            "outside 1..3",
        ),
        (
            {
                "name": "county",
                "value": "Orange",
                "page": 1,
                "quote": "q",
                "confidence": "sure",
            },
            "confidence",
        ),
        (
            {
                "name": "county",
                "value": "   ",
                "page": 1,
                "quote": "q",
                "confidence": "high",
            },
            "empty",
        ),
    ],
)
def test_bad_fields_are_rejected(field, match):
    with pytest.raises(schema.ExtractionError, match=match):
        schema.validate(make_extraction(fields=[field]))


def test_duplicate_field_is_rejected():
    f = {
        "name": "county",
        "value": "Orange",
        "page": 1,
        "quote": "q",
        "confidence": "high",
    }
    with pytest.raises(schema.ExtractionError, match="twice"):
        schema.validate(make_extraction(fields=[f, dict(f)]))


@pytest.mark.parametrize("bad", [None, [], "text", {"page_count": 1}])
def test_wrong_shape_is_rejected_before_indexing(bad):
    with pytest.raises(schema.ExtractionError):
        schema.validate(bad)


def test_bad_document_need_and_instruction_entries():
    with pytest.raises(schema.ExtractionError, match="document type"):
        schema.validate(make_extraction(documents=[{"type": "x_ray", "page": 1}]))
    with pytest.raises(schema.ExtractionError, match="need tag"):
        schema.validate(
            make_extraction(needs=[{"tag": "pets", "page": 1, "quote": "q"}])
        )
    with pytest.raises(schema.ExtractionError, match="outside"):
        schema.validate(
            make_extraction(embedded_instructions=[{"page": 0, "quote": "q"}])
        )


def test_json_schema_lists_every_field_name():
    js = schema.json_schema()
    names = js["properties"]["fields"]["items"]["properties"]["name"]["enum"]
    assert names == list(schema.FIELDS)
    assert js["additionalProperties"] is False


def test_stage_transitions_cover_every_stage():
    assert set(schema.TRANSITIONS) == set(schema.STAGES)
    for stage in schema.TERMINAL:
        assert schema.TRANSITIONS[stage] == ()
