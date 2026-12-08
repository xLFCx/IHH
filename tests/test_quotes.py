from kit import quotes


def field(name, value, page, quote):
    return {
        "name": name,
        "value": value,
        "page": page,
        "quote": quote,
        "confidence": "high",
    }


TEXTS = [
    "Face sheet\nMobility:   uses a\nmanual  WHEELCHAIR at home\nCounty: Orange County",
    "",
]


def test_quote_survives_line_wraps_spacing_and_case():
    f = field("mobility", "wheelchair", 1, "Mobility: uses a manual wheelchair at home")
    assert quotes.verify([f], TEXTS) == {"mobility": "yes"}


def test_wrong_or_missing_quote_is_not_verified():
    wrong = field("county", "Orange", 1, "County: Riverside County")
    none = field("oxygen", "none", 1, None)
    assert quotes.verify([wrong, none], TEXTS) == {"county": "no", "oxygen": "no"}


def test_page_without_a_text_layer_is_reported_as_scanned():
    f = field("oxygen", "portable", 2, "Portable oxygen")
    assert quotes.verify([f], TEXTS) == {"oxygen": "scanned"}


def test_unstated_field_is_none():
    f = {
        "name": "dialysis",
        "value": None,
        "page": None,
        "quote": None,
        "confidence": None,
    }
    assert quotes.verify([f], TEXTS) == {"dialysis": "none"}


def test_quote_survives_hyphen_wraps_dashes_and_colon_spacing():
    texts = [
        "Patient name: Deshawn Okafor-\nReyes\nOxygen:2 L/min – portable unit at home"
    ]
    a = field(
        "patient_name", "Deshawn Okafor-Reyes", 1, "Patient name: Deshawn Okafor-Reyes"
    )
    b = field("oxygen", "portable", 1, "Oxygen: 2 L/min - portable unit at home")
    assert quotes.verify([a, b], texts) == {"patient_name": "yes", "oxygen": "yes"}


def test_very_short_quote_is_not_accepted_as_proof():
    assert quotes.verify([field("sex", "Female", 1, "e")], TEXTS) == {"sex": "no"}


def test_citation_past_the_last_page_is_unverified_not_scanned():
    f = field("oxygen", "none", 40, "Room air, no oxygen needed")
    assert quotes.verify([f], TEXTS) == {"oxygen": "no"}
