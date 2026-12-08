"""Quality checks that run on this machine, with no AI involved.

Two jobs:
  privacy_scan(text)    - before anything is sent: does it look like real identifying information?
  check_draft(...)      - after the draft comes back: is every sentence backed by the jottings?

These checks are deliberately simple and explainable. They catch the failure LVNs named
("a note with my name on it that says something that did not happen"), and they never
change the draft themselves: they only flag it for the LVN.
"""

import re

# --- privacy -----------------------------------------------------------------------------

# Patterns that are never part of a shift jotting about an invented client. Any hit blocks the send.
_BLOCKING = [
    ("a Social Security number", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    (
        "a phone number",
        re.compile(r"(?<!\d)(?:\(\d{3}\)\s*|\b\d{3}[-.\s])\d{3}[-.\s]\d{4}\b"),
    ),
    ("an email address", re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")),
    (
        "a full date with a year (like a birth date)",
        re.compile(
            r"\b\d{1,2}[/-]\d{1,2}[/-](?:19|20)?\d{2}\b(?!\s*(?:mmhg|mm))", re.I
        ),
    ),
    ("a record or ID number (7+ digits)", re.compile(r"(?<![\d.])\d{7,}(?![\d.])")),
    (
        "a record number label",
        re.compile(
            r"\b(?:MRN|medical record|DOB|date of birth|SSN|CIN|medi-?cal\s*#)\b", re.I
        ),
    ),
    (
        "a street address",
        re.compile(
            r"\b\d{2,5}\s+(?:[A-Z][a-z]+\s+){1,3}(?:St|Street|Ave|Avenue|Blvd|Rd|Road|Dr|Drive|Ln|Lane|Way|Ct)\b"
        ),
    ),
]

# Two capitalised words in a row may be a person's name. This warns rather than blocks,
# because jottings also contain things like "Wound Clinic".
_NAME_LIKE = re.compile(r"\b([A-Z][a-z]{2,})\s+([A-Z][a-z]{2,})\b")
_NOT_NAMES = {
    "wound",
    "clinic",
    "primary",
    "care",
    "home",
    "health",
    "lung",
    "urgent",
    "emergency",
    "room",
    "plan",
    "social",
    "security",
    "medical",
    "assistant",
    "case",
    "manager",
    "blood",
    "sugar",
    "pressure",
    "left",
    "right",
    "dr",
    "nurse",
    "front",
    "desk",
    "orange",
    "county",
}


def privacy_scan(text, client_label=""):
    """Return {"blocking": [...], "warnings": [...]}; each item is {"what", "match"}."""
    blocking = []
    for what, pattern in _BLOCKING:
        for m in pattern.finditer(text):
            blocking.append({"what": what, "match": m.group(0)})
    known = {w.lower() for w in re.findall(r"[A-Za-z]+", client_label)}
    warnings = []
    for m in _NAME_LIKE.finditer(text):
        words = {m.group(1).lower(), m.group(2).lower()}
        if words & _NOT_NAMES or words <= known:
            continue
        warnings.append(
            {"what": "something that may be a person's name", "match": m.group(0)}
        )
    return {"blocking": blocking, "warnings": warnings}


# --- draft checks ------------------------------------------------------------------------

_NUMBER = re.compile(r"\d+(?:[./:]\d+)*")
# Clients take their own medications. A note saying staff gave one is a red flag unless the
# jottings say so.
_STAFF_GAVE_MED = re.compile(
    r"\b(administered|gave|given|injected|dosed|applied)\b", re.I
)


def _norm(s):
    s = s.lower()
    s = s.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    s = s.replace("–", "-").replace("—", "-")
    return re.sub(r"\s+", " ", s).strip()


def jotting_lines(jottings):
    return [line.strip() for line in jottings.splitlines() if line.strip()]


def check_sentence(sentence, jottings, goal_ids):
    """Return the list of problems with one draft sentence (empty list = no problem found)."""
    problems = []
    text = sentence.get("text", "")
    evidence = [e for e in sentence.get("evidence", []) if e.strip()]
    norm_jot = _norm(jottings)

    if not evidence:
        problems.append(
            {
                "kind": "no_source",
                "detail": "No jotting is given as the source for this sentence.",
            }
        )
    missing = [e for e in evidence if _norm(e) not in norm_jot]
    for e in missing:
        problems.append(
            {
                "kind": "quote_not_found",
                "detail": f'The source quote "{e}" is not in your jottings.',
            }
        )

    found = [e for e in evidence if e not in missing]
    evidence_numbers = set(_NUMBER.findall(" ".join(found)))
    for n in _NUMBER.findall(text):
        if n not in evidence_numbers:
            problems.append(
                {
                    "kind": "number_not_in_source",
                    "detail": f'"{n}" does not appear in the jottings this sentence cites.',
                }
            )

    m = _STAFF_GAVE_MED.search(text)
    if m and not _STAFF_GAVE_MED.search(" ".join(found)):
        problems.append(
            {
                "kind": "staff_gave_med",
                "detail": f'Says "{m.group(0)}", but the jottings do not. Clients take their own '
                "medications; check who did what.",
            }
        )

    for g in sentence.get("goal_ids", []):
        if g not in goal_ids:
            problems.append(
                {
                    "kind": "unknown_goal",
                    "detail": f'Goal "{g}" is not in this care plan.',
                }
            )
    return problems


def check_draft(draft, jottings, goals):
    """Annotate a draft with problems, uncovered jottings and goals with no evidence today.

    draft = {"sections": [{"name", "sentences": [{"text", "evidence", "goal_ids"}]}], "unclear": [...]}
    """
    goal_ids = {g["id"] for g in goals}
    used_evidence = []
    flagged = 0
    total = 0
    goals_touched = set()
    for section in draft.get("sections", []):
        for s in section.get("sentences", []):
            total += 1
            s["problems"] = check_sentence(s, jottings, goal_ids)
            if s["problems"]:
                flagged += 1
            used_evidence += [_norm(e) for e in s.get("evidence", [])]
            goals_touched |= {g for g in s.get("goal_ids", []) if g in goal_ids}

    left_out = []
    for line in jotting_lines(jottings):
        nl = _norm(line)
        if not any(e and (e in nl or nl in e) for e in used_evidence):
            left_out.append(line)

    return {
        "draft": draft,
        "summary": {"sentences": total, "flagged": flagged},
        "left_out": left_out,
        "goals_without_evidence": [g for g in goals if g["id"] not in goals_touched],
    }
