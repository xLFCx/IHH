"""A grade's REASON must be backed by its page, not only its quote."""

from kit import reasons

R07_RULE = "Respiratory condition requiring BiPAP or CPAP for acute need"
R07_QUOTE = "continue bipap when napping and QHS for probable OSA"
R07_PAGE = (
    "Plan: OSA suspected. continue bipap when napping and QHS for probable OSA."
    " Sleep study outpatient."
)


def test_the_golden_case_flags_a_claim_the_page_never_makes():
    status, terms = reasons.check(
        "BiPAP is ordered for hypercapnic respiratory failure and probable OSA",
        R07_QUOTE,
        R07_PAGE,
        R07_RULE,
        "yes",
    )
    assert status == "unsupported"
    assert "hypercapnic" in terms


def test_the_same_reason_is_supported_when_the_page_says_it():
    page = R07_PAGE + " Admitted with hypercapnic respiratory failure, now resolved."
    status, terms = reasons.check(
        "BiPAP is ordered for hypercapnic respiratory failure and probable OSA",
        R07_QUOTE,
        page,
        R07_RULE,
        "yes",
    )
    assert (status, terms) == ("supported", [])


def test_a_paraphrase_with_its_facts_on_the_page_is_supported():
    status, terms = reasons.check(
        "EF 21.5%, below 25%, and he is post-NSTEMI",
        "LVEF (Simpson's) 21.5",
        "Echo: LVEF (Simpson's) 21.5. History: NSTEMI 2024, AVR 2012.",
        "Ineligible after a heart attack with ejection fraction below 25%",
        "yes",
    )
    assert (status, terms) == ("supported", [])


def test_a_number_the_page_does_not_contain_is_unsupported():
    status, terms = reasons.check(
        "Walks only 40 feet with a walker",
        "ambulated with walker",
        "PT: ambulated with walker 400 feet, supervision for safety.",
        "Able to walk 100 feet with or without a device",
        "yes",
    )
    assert status == "unsupported" and terms == ["40"]


def test_words_from_the_rule_itself_are_not_flagged():
    status, _ = reasons.check(
        "Ambulation needs supervision, below modified independence",
        "Supervised ambulation is required",
        "Supervised ambulation is required due to legal blindness.",
        "Ambulates 100 feet at modified independence or better",
        "yes",
    )
    assert status == "supported"


def test_a_quote_ocr_could_not_find_means_the_page_cannot_be_trusted():
    status, terms = reasons.check(
        "EF 21.5%, post-NSTEMI", "LVEF 21.5", "garbled fax noise", "EF rule", "no"
    )
    assert (status, terms) == ("cant_check", [])


def test_no_page_text_means_it_cannot_be_checked():
    for verified in ("scanned", "none"):
        assert reasons.check("Hypercapnic failure", None, "", "rule", verified)[0] in (
            "cant_check",
            "none",
        )


def test_an_empty_reason_has_nothing_to_check():
    assert reasons.check("", "q", "page text", "rule", "yes") == ("none", [])


def test_ocr_spacing_and_case_do_not_cause_false_flags():
    status, _ = reasons.check(
        "Hypercapnic respiratory failure documented",
        "HYPERCAPNIC  RESPIRATORY",
        "Dx:  HYPERCAPNIC   RESPIRATORY\nFAILURE, resolved",
        "rule",
        "yes",
    )
    assert status == "supported"


def test_an_absence_statement_is_not_an_unsupported_claim():
    status, terms = reasons.check(
        "No thyroid disease and not a joint replacement",
        "Past history: hypertension",
        "Past history: hypertension, diabetes.",
        "rule",
        "yes",
    )
    assert (status, terms) == ("none", [])  # nothing claimed, so nothing to check


def test_a_fact_on_another_page_of_the_packet_is_not_flagged():
    grades = [
        {
            "rule_id": "GEN-1",
            "status": "fail",
            "page": 1,
            "quote": "admitted from shelter",
            "reason": "Admitted with sepsis from a shelter",
            "verified": "yes",
        }
    ]
    reasons.attach(grades, ["Intake: admitted from shelter", "Dx: sepsis"], {})
    assert grades[0]["reason_check"] == "supported"


def test_only_failing_grades_are_checked():
    """A fail can deny a referral; pass reasons are mostly 'no X found'."""
    grades = [
        {
            "rule_id": "X",
            "status": "pass",
            "page": 1,
            "quote": "q",
            "reason": "Hypercapnic failure absent",
            "verified": "yes",
        }
    ]
    reasons.attach(grades, ["q"], {})
    assert grades[0]["reason_check"] == "none"


def test_attach_marks_every_grade_with_the_page_it_cites():
    grades = [
        {
            "rule_id": "RSP-X5",
            "status": "fail",
            "page": 1,
            "quote": R07_QUOTE,
            "reason": "BiPAP for hypercapnic respiratory failure",
            "verified": "yes",
        },
        {
            "rule_id": "X",
            "status": "unknown",
            "page": None,
            "quote": None,
            "reason": "Not stated in the packet",
            "verified": "none",
        },
    ]
    reasons.attach(grades, [R07_PAGE], {"RSP-X5": R07_RULE})
    assert grades[0]["reason_check"] == "unsupported"
    assert "hypercapnic" in grades[0]["unsupported"]
    assert grades[1]["reason_check"] in ("none", "cant_check")
    assert grades[1]["unsupported"] == []


def test_the_pipeline_attaches_the_reason_check_beside_the_quote_check():
    from kit import pipeline

    graded = {
        "grades": [
            {
                "rule_id": "RSP-X5",
                "status": "fail",
                "page": 1,
                "quote": R07_QUOTE,
                "reason": "BiPAP for hypercapnic respiratory failure",
            }
        ],
        "contradictions": [],
    }
    pipeline._check_citations(graded, [R07_PAGE], {"RSP-X5": R07_RULE})
    g = graded["grades"][0]
    assert g["verified"] == "yes" and g["reason_check"] == "unsupported"
    assert "hypercapnic" in g["unsupported"]


def test_old_stored_grades_without_a_reason_check_still_load(kit_rules):
    from kit import criteria

    rule = kit_rules.criteria.rules[0]
    old = {"rule_id": rule.id, "status": "fail", "page": 1, "quote": "q", "reason": "r"}
    (first, *_) = criteria.graded(kit_rules.criteria, [old])
    assert (first.reason_check, first.unsupported) == ("none", ())
    new = dict(old, reason_check="unsupported", unsupported=["sacral"])
    (first, *_) = criteria.graded(kit_rules.criteria, [new])
    assert (first.reason_check, first.unsupported) == ("unsupported", ("sacral",))
