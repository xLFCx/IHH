"""How the reason check shows on a referral (label only: it never changes the recommendation)."""

from types import SimpleNamespace

from flask import render_template

from kit import web
from kit.criteria import Decision, Graded


def _grade(rule, check, unsupported=()):
    return Graded(
        rule=rule,
        status="fail",
        page=1,
        quote="Q",
        reason="Has a stage 4 sacral wound.",
        verified="yes",
        reason_check=check,
        unsupported=unsupported,
    )


def _render(settings, kit_rules, recommendation, deciding, other=()):
    decision = Decision(recommendation, tuple(deciding), (), (), (), (), tuple(other))
    view = SimpleNamespace(
        decision=decision, summary="S", referral=SimpleNamespace(page_count=3), gaps={}
    )
    app = web.create_app(settings, kit_rules)
    with app.test_request_context():
        return render_template("_assessment.html", v=view, rid=1)


def test_unsupported_reason_gets_a_warning_badge_and_the_detail(settings, kit_rules):
    rule = kit_rules.criteria.rules[0]
    html = _render(
        settings, kit_rules, "deny", [_grade(rule, "unsupported", ("sacral",))]
    )
    assert "Reason not found in the packet" in html
    assert "Reason mentions sacral" in html and "not found in the packet text" in html


def test_cant_check_gets_the_check_by_eye_badge(settings, kit_rules):
    rule = kit_rules.criteria.rules[0]
    html = _render(settings, kit_rules, "deny", [_grade(rule, "cant_check")])
    assert "Quote not found on the page; check by eye" in html
    assert "Reason not found in the packet" not in html


def test_supported_and_none_show_nothing(settings, kit_rules):
    rules = kit_rules.criteria.rules
    html = _render(
        settings,
        kit_rules,
        "deny",
        [_grade(rules[0], "supported"), _grade(rules[1], "none")],
    )
    for text in (
        "Reason not found in the packet",
        "check by eye",
        "Reason mentions",
        "could not be confirmed",
    ):
        assert text not in html


def test_a_deny_resting_on_unconfirmed_reasons_says_so_in_the_box(settings, kit_rules):
    rules = kit_rules.criteria.rules
    deciding = [
        _grade(rules[0], "unsupported", ("sacral",)),
        _grade(rules[1], "cant_check"),
        _grade(rules[2], "supported"),
    ]
    html = _render(settings, kit_rules, "deny", deciding)
    line = "2 deciding reason(s) could not be confirmed on the page — check before declining."
    assert line in html
    # It sits in the recommendation box, before the rule tables.
    assert html.index(line) < html.index("Rules that decide it")


def test_no_box_line_when_the_unconfirmed_grade_is_not_deciding(settings, kit_rules):
    rules = kit_rules.criteria.rules
    html = _render(
        settings,
        kit_rules,
        "deny",
        [_grade(rules[0], "supported")],
        other=[_grade(rules[1], "unsupported", ("sacral",))],
    )
    assert "could not be confirmed" not in html
