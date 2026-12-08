import shutil

import pytest

from kit import config, rules, schema


@pytest.fixture
def rules_copy(tmp_path):
    dest = tmp_path / "rules"
    shutil.copytree(config.ROOT / "rules", dest)
    return dest


def test_shipped_rules_load():
    loaded = rules.load_rules(config.ROOT / "rules")
    assert "CARD-6" in loaded.criteria.by_id
    assert loaded.criteria.rules[0].id == "GEN-1"
    assert set(loaded.stages) == set(schema.STAGES) - set(schema.TERMINAL)
    assert {r["category"] for r in loaded.resources} <= set(schema.NEED_TAGS)


@pytest.mark.parametrize("name", ["admission-criteria.json", "criteria_gaps.yaml"])
def test_missing_file_names_the_file(rules_copy, name):
    (rules_copy / name).unlink()
    with pytest.raises(rules.RuleError, match=f"{name}: file not found"):
        rules.load_rules(rules_copy)


def test_empty_file_is_an_error_not_no_rules(rules_copy):
    (rules_copy / "criteria_gaps.yaml").write_text("")
    with pytest.raises(rules.RuleError, match="criteria_gaps.yaml: expected a mapping"):
        rules.load_rules(rules_copy)


def test_criteria_without_rules_is_an_error(rules_copy):
    (rules_copy / "admission-criteria.json").write_text("{}")
    (rules_copy / "criteria_gaps.yaml").write_text("gaps: []\n")
    with pytest.raises(rules.RuleError, match="no rules found"):
        rules.load_rules(rules_copy)


def test_yaml_syntax_error_reports_file_and_line(rules_copy):
    (rules_copy / "stages.yaml").write_text("thresholds_hours:\n  received: [4\n")
    with pytest.raises(rules.RuleError, match=r"stages.yaml line \d+"):
        rules.load_rules(rules_copy)


def test_criteria_json_syntax_error_reports_line(rules_copy):
    (rules_copy / "admission-criteria.json").write_text('{\n  "rules": [\n')
    with pytest.raises(rules.RuleError, match=r"admission-criteria.json line \d+"):
        rules.load_rules(rules_copy)


def test_gap_for_unknown_rule_is_rejected(rules_copy):
    edit(rules_copy, "criteria_gaps.yaml", "rules: [OTH-2]", "rules: [OTH-22]")
    with pytest.raises(rules.RuleError, match="criteria_gaps.yaml.*OTH-22"):
        rules.load_rules(rules_copy)


def test_missing_stage_threshold_is_rejected(rules_copy):
    (rules_copy / "stages.yaml").write_text("thresholds_hours:\n  received: 4\n")
    with pytest.raises(rules.RuleError, match="stages.yaml.*extracted"):
        rules.load_rules(rules_copy)


def test_resource_with_bad_category_is_rejected(rules_copy):
    path = rules_copy / "resources.yaml"
    path.write_text(path.read_text().replace("category: food", "category: meals", 1))
    with pytest.raises(rules.RuleError, match="resources.yaml.*meals"):
        rules.load_rules(rules_copy)


def edit(rules_copy, name, old, new):
    path = rules_copy / name
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new, 1))


def test_duplicate_key_is_rejected_with_its_line(rules_copy):
    # Inside thresholds_hours itself: appending at the end of the file would land in
    # whatever section happens to come last.
    edit(rules_copy, "stages.yaml", "  received: 4\n", "  received: 4\n  received: 9\n")
    with pytest.raises(
        rules.RuleError, match=r"stages.yaml line \d+: duplicate key 'received'"
    ):
        rules.load_rules(rules_copy)


@pytest.mark.parametrize(
    "name,old,new,match",
    [
        (
            "criteria_gaps.yaml",
            "  - rules: [OTH-2]",
            "  - rules: [OTH-2]\n    notes: x",
            "criteria_gaps.yaml.*needs only rules and note",
        ),
        (
            "admission-criteria.json",
            '"kind": "must"',
            '"kind": "should"',
            "admission-criteria.json.*unknown kind 'should'",
        ),
        (
            "admission-criteria.json",
            '{"id": "ADL-2"',
            '{"id": "ADL-1"',
            "admission-criteria.json.*ADL-1 is listed twice",
        ),
        (
            "stages.yaml",
            "  received: 4",
            "  received: 4\n  recieved: 4",
            "stages.yaml.*unknown key 'recieved'",
        ),
        (
            "resources.yaml",
            "url: https://211oc.org/",
            'url: "javascript:alert(1)"',
            r"resources.yaml line \d+.*url must start with http",
        ),
        (
            "resources.yaml",
            "  source_url: https://211oc.org/frequently-asked-questions/",
            '  source_url: ""',
            r"resources.yaml line \d+.*source_url and verified_date are required",
        ),
        (
            "resources.yaml",
            "  confidence: high",
            "  confidence: certain",
            r"resources.yaml line \d+.*confidence must be one of",
        ),
        (
            "resources.yaml",
            "  referral_required: false",
            "  referral_required: maybe",
            r"resources.yaml line \d+.*referral_required must be",
        ),
        (
            "admission-criteria.json",
            '"superseded_by": "OTH-2"',
            '"superseded_by": "OTH-9"',
            "admission-criteria.json.*superseded by OTH-9",
        ),
    ],
)
def test_silent_rule_mistakes_are_now_errors(rules_copy, name, old, new, match):
    edit(rules_copy, name, old, new)
    with pytest.raises(rules.RuleError, match=match):
        rules.load_rules(rules_copy)
