import json

import pytest

from kit import config, criteria
from kit.rules import RuleError

RULES_DIR = config.ROOT / "rules"


@pytest.fixture(scope="module")
def real():
    return criteria.load(RULES_DIR)


def _write(tmp_path, data, gaps="gaps: []\n"):
    (tmp_path / "admission-criteria.json").write_text(json.dumps(data))
    (tmp_path / "criteria_gaps.yaml").write_text(gaps)
    return tmp_path


def _minimal(**over):
    data = {
        "title": "T",
        "source": "S",
        "general": {
            "rule": "one or more",
            "any_of": [{"id": "GEN-1", "text": "Homeless"}],
        },
        "rules": [
            {
                "id": "ADL-1",
                "section": "ADLs",
                "kind": "must",
                "text": "Independent ADLs",
            },
            {"id": "MH-2", "section": "MH", "kind": "exclude", "text": "No SI"},
        ],
        "by_system": [],
        "referral_checklist": {"items": [{"id": "DOC-1", "text": "Referral form"}]},
        "referral_form_screen": {"must_meet_all": [], "not_eligible_if": []},
    }
    data.update(over)
    return data


def test_real_file_loads_every_rule_once(real):
    ids = [r.id for r in real.rules]
    assert len(ids) == len(set(ids))
    # 155 IDs in the file, three of them superseded by the outline.
    assert len(ids) == 152
    assert {"FORM-M6", "FORM-X3", "FORM-X6"}.isdisjoint(ids)
    assert {"GEN-1", "CARD-6", "NEU-X5", "DOC-10", "FORM-X4"} <= set(ids)


def test_real_file_kinds(real):
    by = real.by_id
    assert by["GEN-2"].kind == "any_of"
    assert by["CARD-6"].kind == "exclude"
    assert by["NEU-X5"].kind == "exclude"  # by-system ineligible
    assert by["RSP-E1"].kind == "eligible"
    assert by["INT-E2"].kind == "conditional"  # eligible item marked conditional
    assert by["DOC-6"].kind == "document"
    assert by["FORM-X4"].kind == "exclude"
    assert by["FORM-M1"].kind == "must"
    assert by["DM-Q1"].kind == "ask"


def test_human_review_rules(real):
    flagged = {r.id for r in real.rules if r.human_review}
    assert flagged == {"OTH-2", "NEU-X6"}


def test_gaps_attach_to_rules(real):
    assert any("violence" in note for note in real.gaps["OTH-2"])
    assert real.general_gaps  # the "no re-refer when ready" note


def test_duplicate_id_is_refused(tmp_path):
    data = _minimal()
    data["rules"].append(
        {"id": "ADL-1", "section": "x", "kind": "must", "text": "again"}
    )
    with pytest.raises(RuleError, match="ADL-1"):
        criteria.load(_write(tmp_path, data))


def test_unknown_kind_is_refused(tmp_path):
    data = _minimal()
    data["rules"][0]["kind"] = "maybe"
    with pytest.raises(RuleError, match="kind"):
        criteria.load(_write(tmp_path, data))


def test_gap_naming_unknown_rule_is_refused(tmp_path):
    gaps = "gaps:\n  - rules: [NOPE-1]\n    note: x\n"
    with pytest.raises(RuleError, match="NOPE-1"):
        criteria.load(_write(tmp_path, _minimal(), gaps))


def test_supersede_naming_unknown_rule_is_refused(tmp_path):
    data = _minimal()
    data["referral_form_screen"]["must_meet_all"] = [
        {"id": "FORM-M6", "text": "walk", "superseded_by": "MOB-9"}
    ]
    with pytest.raises(RuleError, match="MOB-9"):
        criteria.load(_write(tmp_path, data))


def test_missing_file_is_refused(tmp_path):
    with pytest.raises(RuleError, match="not found"):
        criteria.load(tmp_path)


# --- deciding -------------------------------------------------------------


@pytest.fixture
def small(tmp_path):
    data = _minimal()
    data["general"]["any_of"].append({"id": "GEN-2", "text": "Lives alone"})
    data["rules"] += [
        {
            "id": "OTH-2",
            "section": "Other",
            "kind": "note",
            "text": "sex offender",
            "human_review": True,
        },
        {
            "id": "OTH-3",
            "section": "Other",
            "kind": "conditional",
            "text": "IV needs home health",
        },
        {"id": "DM-Q1", "section": "DM", "kind": "ask", "text": "Insulin?"},
    ]
    data["by_system"] = [
        {
            "system": "Resp",
            "eligible": [{"id": "RSP-E1", "text": "Pneumonia"}],
            "ineligible": [{"id": "RSP-X1", "text": "Pneumothorax"}],
        }
    ]
    return criteria.load(_write(tmp_path, data))


def g(rule_id, status, page=1, quote="q", reason=""):
    return {
        "rule_id": rule_id,
        "status": status,
        "page": page,
        "quote": quote,
        "reason": reason,
    }


def all_pass(c, **over):
    out = []
    for rule in c.rules:
        status = over.get(rule.id.replace("-", "_"), "pass")
        if (
            rule.kind in ("eligible", "ask", "note")
            and rule.id.replace("-", "_") not in over
        ):
            status = "not_applicable"
        out.append(g(rule.id, status))
    return out


def test_everything_passing_is_approve(small):
    d = criteria.decide(small, all_pass(small))
    assert d.recommendation == "approve"
    assert not d.deciding and not d.unknown and not d.pending and not d.missing_docs
    assert d.review == ()


def test_failed_must_is_deny_and_drives_it(small):
    d = criteria.decide(small, all_pass(small, ADL_1="fail"))
    assert d.recommendation == "deny"
    assert [x.rule.id for x in d.deciding] == ["ADL-1"]


def test_applied_exclusion_is_deny(small):
    d = criteria.decide(small, all_pass(small, RSP_X1="fail"))
    assert d.recommendation == "deny"
    assert d.deciding[0].rule.id == "RSP-X1"


def test_unknown_must_is_needs_info(small):
    d = criteria.decide(small, all_pass(small, MH_2="unknown"))
    assert d.recommendation == "needs_info"
    assert [x.rule.id for x in d.unknown] == ["MH-2"]


def test_unconfirmed_arrangement_is_needs_info_not_deny(small):
    d = criteria.decide(small, all_pass(small, OTH_3="fail"))
    assert d.recommendation == "needs_info"
    assert [x.rule.id for x in d.pending] == ["OTH-3"]


def test_missing_document_is_needs_info(small):
    d = criteria.decide(small, all_pass(small, DOC_1="fail"))
    assert d.recommendation == "needs_info"
    assert [x.rule.id for x in d.missing_docs] == ["DOC-1"]


def test_human_review_never_denies_but_flags(small):
    d = criteria.decide(small, all_pass(small, OTH_2="fail"))
    assert d.recommendation == "approve"
    assert [x.rule.id for x in d.review] == ["OTH-2"]


def test_general_needs_only_one_of(small):
    d = criteria.decide(small, all_pass(small, GEN_1="fail"))
    assert d.recommendation == "approve"
    d = criteria.decide(small, all_pass(small, GEN_1="fail", GEN_2="fail"))
    assert d.recommendation == "deny"
    assert {x.rule.id for x in d.deciding} == {"GEN-1", "GEN-2"}
    d = criteria.decide(small, all_pass(small, GEN_1="fail", GEN_2="unknown"))
    assert d.recommendation == "needs_info"


def test_deny_beats_unknown(small):
    d = criteria.decide(small, all_pass(small, ADL_1="fail", MH_2="unknown"))
    assert d.recommendation == "deny"
    assert [x.rule.id for x in d.unknown] == ["MH-2"]


def test_ungraded_rule_counts_as_unknown(small):
    grades = [x for x in all_pass(small) if x["rule_id"] != "ADL-1"]
    d = criteria.decide(small, grades)
    assert d.recommendation == "needs_info"
    (item,) = d.unknown
    assert item.rule.id == "ADL-1" and item.status == "unknown"
    assert "not graded" in item.reason.lower()


def test_grade_for_rule_no_longer_listed_is_ignored(small):
    d = criteria.decide(small, all_pass(small) + [g("GONE-1", "fail")])
    assert d.recommendation == "approve"


def test_info_rules_never_drive(small):
    # A "fail" on an eligible-list item or a question is not a reason to deny.
    d = criteria.decide(small, all_pass(small, RSP_E1="fail", DM_Q1="unknown"))
    assert d.recommendation == "approve"


def test_missing_items_feed_the_stage_logic(small):
    d = criteria.decide(
        small, all_pass(small, DOC_1="fail", MH_2="unknown", OTH_3="fail")
    )
    kinds = {(m.kind, m.key) for m in criteria.missing_items(d)}
    assert kinds == {
        ("document", "DOC-1"),
        ("unknown", "MH-2"),
        ("arrangement", "OTH-3"),
    }


def test_label_reads_naturally_per_kind(small):
    by = small.by_id
    assert criteria.status_label(by["RSP-X1"], "fail") == "Applies"
    assert criteria.status_label(by["RSP-X1"], "pass") == "Does not apply"
    assert criteria.status_label(by["ADL-1"], "fail") == "Not met"
    assert criteria.status_label(by["DOC-1"], "fail") == "Missing"
    assert criteria.status_label(by["OTH-3"], "fail") == "Not arranged yet"
    assert (
        criteria.status_label(by["ADL-1"], "unknown") == "Can't tell from this packet"
    )
