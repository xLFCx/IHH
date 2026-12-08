"""G16: a checklist document marked "(if needed)" does not block on its own."""

import json

import pytest

from kit import config, criteria


@pytest.fixture(scope="module")
def crit():
    return criteria.load(config.ROOT / "rules")


def clean(crit, **over):
    grades = []
    for rule in crit.rules:
        status = (
            "not_applicable" if rule.kind in ("eligible", "ask", "note") else "pass"
        )
        if rule.section == "Infection" or rule.id in ("INT-E1", "INT-E3"):
            status = "not_applicable"  # a patient with no infection
        grades.append({"rule_id": rule.id, "status": over.get(rule.id, status)})
    return grades


def test_if_needed_documents_are_the_ones_the_checklist_marks(crit):
    assert {r.id for r in crit.rules if criteria.is_if_needed(r)} == {"DOC-5", "DOC-9"}


@pytest.mark.parametrize("status", ["fail", "unknown"])
def test_progress_notes_if_needed_do_not_block(crit, status):
    d = criteria.decide(crit, clean(crit, **{"DOC-5": status}))
    assert d.recommendation == "approve"
    assert [x.rule.id for x in d.missing_docs] == []
    assert "DOC-5" in [x.rule.id for x in d.other]


def test_cultures_do_not_block_without_an_infection(crit):
    assert (
        criteria.decide(crit, clean(crit, **{"DOC-9": "fail"})).recommendation
        == "approve"
    )


def test_cultures_block_once_an_infection_rule_applies(crit):
    grades = clean(crit, **{"DOC-9": "fail", "ID-2": "pass"})
    d = criteria.decide(crit, grades)
    assert d.recommendation == "needs_info"
    assert [x.rule.id for x in d.missing_docs] == ["DOC-9"]
    grades = clean(crit, **{"DOC-9": "unknown", "INT-E1": "pass"})
    assert criteria.decide(crit, grades).recommendation == "needs_info"


def test_other_missing_documents_still_block(crit):
    d = criteria.decide(crit, clean(crit, **{"DOC-5": "fail", "DOC-6": "fail"}))
    assert d.recommendation == "needs_info"
    assert [x.rule.id for x in d.missing_docs] == ["DOC-6"]


def test_no_sample_changes_its_recommendation(crit):
    """Every saved sample grading decides exactly as before G16: no new approvals."""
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
        grades = json.loads(
            (config.ROOT / "fixtures" / f"{sha}.assess.json").read_text()
        )["grades"]
        got[slug] = criteria.decide(crit, grades).recommendation
    assert got == expected
