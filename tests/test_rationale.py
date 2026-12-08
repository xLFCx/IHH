import json

import pytest

from kit import config, criteria, rationale
from tests.helpers import FakeClient, reply


@pytest.fixture(scope="module")
def crit():
    return criteria.load(config.ROOT / "rules")


def decide(crit, **statuses):
    grades = []
    for rule in crit.rules:
        status = (
            "not_applicable" if rule.kind in ("eligible", "ask", "note") else "pass"
        )
        grades.append({"rule_id": rule.id, "status": statuses.get(rule.id, status)})
    return criteria.decide(crit, grades)


def test_template_for_each_recommendation(crit):
    assert rationale.template(decide(crit)).startswith("Recommend approve")
    deny = rationale.template(decide(crit, **{"CARD-6": "fail"}))
    assert deny.startswith("Recommend deny") and "CARD-6 (applies)" in deny
    info = rationale.template(decide(crit, **{"MH-1": "unknown", "DOC-6": "fail"}))
    assert info.startswith("Ask the hospital")
    assert "1 rule(s) can't be checked" in info and "1 document(s) missing" in info


def test_template_flags_clinical_review(crit):
    text = rationale.template(decide(crit, **{"OTH-2": "fail"}))
    assert text.startswith("Recommend approve")
    assert "Clinical review needed: OTH-2" in text


def test_fixtures_mode_never_calls_the_model(crit, settings):
    client = FakeClient(AssertionError("must not be called"))
    d = decide(crit)
    assert rationale.write(d, settings, client) == rationale.template(d)
    assert client.beta.messages.calls == []


def test_live_mode_uses_the_model_text(crit, make_settings):
    client = FakeClient(reply("The packet meets every rule."))
    s = make_settings(EXTRACT_MODE="live")
    d = decide(crit, **{"CARD-6": "fail"})
    assert rationale.write(d, s, client) == "The packet meets every rule."
    (call,) = client.beta.messages.calls
    assert call["output_config"] == {"effort": "low"}
    sent = json.loads(call["messages"][0]["content"])
    assert sent["recommendation"] == "deny" and sent["deciding"][0]["rule"] == "CARD-6"


def test_live_mode_falls_back_to_the_template(crit, make_settings):
    s = make_settings(EXTRACT_MODE="live")
    d = decide(crit)
    base = rationale.template(d)
    assert rationale.write(d, s, FakeClient(reply("", "refusal"))) == base
    assert rationale.write(d, s, FakeClient(reply("   "))) == base
    assert rationale.write(d, s, None) == base
