"""G15: a deny whose every deciding reason is unconfirmed becomes clinical review.
G20: a needs-info with only documents or arrangements open notes a conditional accept."""

import json

import pytest

from kit import config, criteria, rationale


@pytest.fixture(scope="module")
def crit():
    return criteria.load(config.ROOT / "rules")


def grades(crit, **over):
    """Every rule passing (info kinds n/a, no infection), then the overrides.
    An override is a status, or (status, reason_check)."""
    out = []
    for rule in crit.rules:
        status = (
            "not_applicable" if rule.kind in ("eligible", "ask", "note") else "pass"
        )
        if rule.section == "Infection" or rule.id in ("INT-E1", "INT-E3"):
            status = "not_applicable"
        g = {"rule_id": rule.id, "status": status}
        value = over.get(rule.id.replace("-", "_"))
        if isinstance(value, tuple):
            g["status"], g["reason_check"] = value
        elif value:
            g["status"] = value
        out.append(g)
    return out


@pytest.mark.parametrize("check", ["unsupported", "cant_check"])
def test_a_deny_on_only_unconfirmed_reasons_is_clinical_review(crit, check):
    d = criteria.decide(crit, grades(crit, CARD_5=("fail", check)))
    assert d.recommendation == "clinical_review"
    assert [x.rule.id for x in d.deciding] == ["CARD-5"]  # still listed as the reason
    assert "could not be confirmed" in rationale.template(d)


def test_one_confirmed_deciding_reason_keeps_the_deny(crit):
    d = criteria.decide(
        crit, grades(crit, CARD_5=("fail", "cant_check"), NEU_X5=("fail", "supported"))
    )
    assert d.recommendation == "deny"


def test_a_reason_with_nothing_to_check_counts_as_confirmed(crit):
    # "none" = no clinical term in the reason to check: that is not a failed check.
    assert (
        criteria.decide(crit, grades(crit, NEU_X5=("fail", "none"))).recommendation
        == "deny"
    )
    assert criteria.decide(crit, grades(crit, NEU_X5="fail")).recommendation == "deny"


def test_only_documents_open_offers_a_conditional_accept(crit):
    d = criteria.decide(crit, grades(crit, DOC_6="fail", OTH_3="unknown"))
    assert d.recommendation == "needs_info"  # unchanged: guidance only
    assert [x.rule.id for x in d.conditional] == ["DOC-6", "OTH-3"]
    assert "Conditional accept possible, pending: DOC-6, OTH-3" in rationale.template(d)


def test_a_clinical_question_rules_out_the_conditional_note(crit):
    d = criteria.decide(crit, grades(crit, DOC_6="fail", MH_2="unknown"))
    assert d.recommendation == "needs_info" and d.conditional == ()


def test_no_note_on_approve_or_deny(crit):
    assert criteria.decide(crit, grades(crit)).conditional == ()
    assert (
        criteria.decide(crit, grades(crit, NEU_X5="fail", DOC_6="fail")).conditional
        == ()
    )


def test_live_summary_payload_handles_the_new_recommendation(crit, make_settings):
    from tests.helpers import FakeClient, reply

    d = criteria.decide(crit, grades(crit, CARD_5=("fail", "unsupported")))
    client = FakeClient(reply("summary"))
    assert rationale.write(d, make_settings(EXTRACT_MODE="live"), client) == "summary"
    sent = json.loads(client.beta.messages.calls[0]["messages"][0]["content"])
    assert sent["recommendation"] == "send for clinical review"


def test_every_sample_decides_as_before(crit):
    """The saved sample gradings carry no reason checks, so G15 cannot touch them;
    G20 only adds a note. Recommendations stay exactly as they were."""
    expected = {
        "01-clean-orange": "approve",
        "02-messy-la": "needs_info",
        "03-scanned-orange": "needs_info",
        "04-missing-docs-riverside": "needs_info",
        "05-decline-high-acuity": "deny",
        "06-family-orange": "needs_info",
        "07-out-of-county": "needs_info",
        "08-injection-orange": "needs_info",
        "09-clinical-review-orange": "approve",
    }
    index = json.loads((config.ROOT / "fixtures" / "index.json").read_text())
    got = {}
    for slug, sha in index.items():
        g = json.loads((config.ROOT / "fixtures" / f"{sha}.assess.json").read_text())[
            "grades"
        ]
        got[slug] = criteria.decide(crit, g).recommendation
    assert got == expected
