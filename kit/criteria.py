"""RCP's admission criteria, one graded rule at a time, and the recommendation that
follows from the grades. The model grades; plain code here decides."""

import json
import re
from dataclasses import dataclass
from pathlib import Path

from kit.rules import RuleError, _load

CRITERIA_FILE = "admission-criteria.json"
GAPS_FILE = "criteria_gaps.yaml"

# any_of = one of the general criteria; eligible = a condition on RCP's eligible list.
KINDS = (
    "must",
    "exclude",
    "document",
    "conditional",
    "ask",
    "note",
    "any_of",
    "eligible",
)
FILE_KINDS = ("must", "exclude", "document", "conditional", "ask", "note")
STATUSES = ("pass", "fail", "unknown", "not_applicable")
RECOMMENDATIONS = ("approve", "deny", "needs_info", "clinical_review")
# G15: a deciding reason the reason check could not confirm on the page.
UNCONFIRMED = ("unsupported", "cant_check")
_ID = re.compile(r"^[A-Z]+(-[A-Z0-9]+)+$")

# What "pass" and "fail" mean for each kind, worded for the coordinator and the model.
MEANING = {
    "must": ("Met", "Not met"),
    "exclude": ("Does not apply", "Applies"),
    "document": ("In the packet", "Missing"),
    "conditional": ("Arranged", "Not arranged yet"),
    "ask": ("Answered", "Not answered"),
    "note": ("Does not apply", "Applies"),
    "any_of": ("Met", "Not met"),
    "eligible": ("Matches", "Does not match"),
}


@dataclass(frozen=True)
class Rule:
    id: str
    kind: str
    section: str
    text: str
    human_review: bool = False


@dataclass(frozen=True)
class Criteria:
    title: str
    source: str
    precedence: str
    rules: tuple[Rule, ...]
    by_id: dict
    gaps: dict  # rule id -> tuple of notes
    general_gaps: tuple[str, ...]


@dataclass(frozen=True)
class Graded:
    rule: Rule
    status: str
    page: int | None
    quote: str | None
    reason: str
    verified: str = "none"  # quotes.check_quote result
    reason_check: str = "none"  # kit.reasons: supported/unsupported/cant_check/none
    unsupported: tuple = ()  # the reason's terms found nowhere in the packet

    @property
    def label(self) -> str:
        return status_label(self.rule, self.status)


@dataclass(frozen=True)
class Decision:
    recommendation: str
    deciding: tuple[Graded, ...]  # failed must / exclusion / general: why it is a deny
    review: tuple[Graded, ...]  # human-review rules that apply: never auto-decided
    unknown: tuple[Graded, ...]  # deciding rules the packet does not settle
    pending: tuple[Graded, ...]  # arrangements not confirmed yet
    missing_docs: tuple[Graded, ...]
    other: tuple[Graded, ...]  # passed, not applicable, questions, eligible list
    # G20: open items when only documents or arrangements are missing (guidance only).
    conditional: tuple[Graded, ...] = ()


@dataclass(frozen=True)
class Missing:
    """Same shape the stage logic and the prompt library already read."""

    kind: str  # document | unknown | arrangement
    key: str
    reason: str


def status_label(rule: Rule, status: str) -> str:
    if status == "unknown":
        return "Can't tell from this packet"
    if status == "not_applicable":
        return "Not applicable"
    yes, no = MEANING[rule.kind]
    return yes if status == "pass" else no


def _text(item, where: str) -> str:
    text = item.get("text") if isinstance(item, dict) else None
    if not isinstance(text, str) or not text.strip():
        raise RuleError(f"{CRITERIA_FILE}: {where}: text must be non-empty")
    return text.strip()


def _flatten(data: dict) -> tuple[list[Rule], list[tuple[str, str]]]:
    rules: list[Rule] = []
    supersedes: list[tuple[str, str]] = []

    def add(item, kind, section, where):
        if not isinstance(item, dict):
            raise RuleError(f"{CRITERIA_FILE}: {where} must be an object")
        rid = item.get("id")
        if not isinstance(rid, str) or not _ID.match(rid):
            raise RuleError(f"{CRITERIA_FILE}: {where}: bad rule id {rid!r}")
        if item.get("superseded_by"):
            for target in str(item["superseded_by"]).split(","):
                supersedes.append((rid, target.strip()))
            return
        rules.append(
            Rule(rid, kind, section, _text(item, rid), bool(item.get("human_review")))
        )

    general = data.get("general") or {}
    for i, item in enumerate(general.get("any_of") or []):
        add(item, "any_of", "General criteria", f"general.any_of[{i}]")
    for i, item in enumerate(data.get("rules") or []):
        kind = item.get("kind") if isinstance(item, dict) else None
        if kind not in FILE_KINDS:
            raise RuleError(
                f"{CRITERIA_FILE}: rules[{i}]: unknown kind {kind!r};"
                f" allowed: {', '.join(FILE_KINDS)}"
            )
        add(item, kind, str(item.get("section") or ""), f"rules[{i}]")
    for system in data.get("by_system") or []:
        name = str(system.get("system") or "")
        for i, item in enumerate(system.get("eligible") or []):
            kind = item.get("kind", "eligible") if isinstance(item, dict) else None
            if kind not in ("eligible", "conditional"):
                raise RuleError(
                    f"{CRITERIA_FILE}: {name} eligible[{i}]: unknown kind {kind!r}"
                )
            add(item, kind, f"{name}: eligible", f"{name} eligible[{i}]")
        for i, item in enumerate(system.get("ineligible") or []):
            add(item, "exclude", f"{name}: ineligible", f"{name} ineligible[{i}]")
    for i, item in enumerate((data.get("referral_checklist") or {}).get("items") or []):
        add(item, "document", "Referral checklist", f"referral_checklist[{i}]")
    screen = data.get("referral_form_screen") or {}
    for i, item in enumerate(screen.get("must_meet_all") or []):
        add(item, "must", "Referral form", f"must_meet_all[{i}]")
    for i, item in enumerate(screen.get("not_eligible_if") or []):
        add(item, "exclude", "Referral form", f"not_eligible_if[{i}]")
    return rules, supersedes


def load(rules_dir: Path) -> Criteria:
    path = Path(rules_dir) / CRITERIA_FILE
    if not path.exists():
        raise RuleError(f"{CRITERIA_FILE}: file not found")
    try:
        data = json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        raise RuleError(f"{CRITERIA_FILE} line {exc.lineno}: {exc.msg}") from exc
    if not isinstance(data, dict):
        raise RuleError(f"{CRITERIA_FILE}: expected an object at the top level")
    rules, supersedes = _flatten(data)
    by_id: dict[str, Rule] = {}
    for rule in rules:
        if rule.id in by_id:
            raise RuleError(f"{CRITERIA_FILE}: rule id {rule.id} is listed twice")
        by_id[rule.id] = rule
    if not rules:
        raise RuleError(f"{CRITERIA_FILE}: no rules found")
    for old, target in supersedes:
        if target not in by_id:
            raise RuleError(
                f"{CRITERIA_FILE}: {old} is superseded by {target}, which is not a rule"
            )
    gaps, general = _gaps(Path(rules_dir) / GAPS_FILE, by_id)
    return Criteria(
        title=str(data.get("title") or ""),
        source=str(data.get("source") or ""),
        precedence=str(data.get("precedence") or ""),
        rules=tuple(rules),
        by_id=by_id,
        gaps=gaps,
        general_gaps=general,
    )


def _gaps(path: Path, by_id: dict) -> tuple[dict, tuple[str, ...]]:
    data = _load(path)
    entries = data.get("gaps")
    if not isinstance(entries, list):
        raise RuleError(f"{GAPS_FILE}: gaps must be a list")
    out: dict[str, list[str]] = {}
    general: list[str] = []
    for i, entry in enumerate(entries):
        if not isinstance(entry, dict) or set(entry) - {"rules", "note"}:
            raise RuleError(f"{GAPS_FILE}: gaps[{i}] needs only rules and note")
        note = entry.get("note")
        ids = entry.get("rules")
        if not isinstance(note, str) or not note.strip() or not isinstance(ids, list):
            raise RuleError(f"{GAPS_FILE}: gaps[{i}]: rules must be a list, note text")
        if not ids:
            general.append(note.strip())
        for rid in ids:
            if rid not in by_id:
                raise RuleError(f"{GAPS_FILE}: gaps[{i}]: unknown rule {rid!r}")
            out.setdefault(rid, []).append(note.strip())
    return {k: tuple(v) for k, v in out.items()}, tuple(general)


def graded(criteria: Criteria, grades: list[dict]) -> list[Graded]:
    """One Graded per current rule, in the criteria's order. A rule with no grade is
    unknown; a grade for a rule that is no longer listed is dropped."""
    given = {g["rule_id"]: g for g in grades if g.get("rule_id") in criteria.by_id}
    out = []
    for rule in criteria.rules:
        g = given.get(rule.id)
        if g is None or g.get("status") not in STATUSES:
            out.append(
                Graded(rule, "unknown", None, None, "Not graded for this packet.")
            )
            continue
        out.append(
            Graded(
                rule,
                g["status"],
                g.get("page"),
                g.get("quote"),
                str(g.get("reason") or ""),
                str(g.get("verified") or "none"),
                str(g.get("reason_check") or "none"),
                tuple(str(t) for t in g.get("unsupported") or ()),
            )
        )
    return out


# G16: what makes an "(if needed)" checklist document needed. A culture is needed
# once an infection rule applies to the patient (anything but not_applicable).
# Progress notes have no such rule, so on their own they never hold a referral.
IF_NEEDED_TRIGGERS = {"DOC-9": ("ID-", "INT-E1", "INT-E3")}


def is_if_needed(rule: Rule) -> bool:
    return rule.kind == "document" and "(if needed)" in rule.text.lower()


def _needed(rule: Rule, items: list[Graded]) -> bool:
    triggers = IF_NEEDED_TRIGGERS.get(rule.id, ())
    return any(
        x.rule.id.startswith(triggers) and x.status != "not_applicable"
        for x in items
        if triggers
    )


def decide(criteria: Criteria, grades: list[dict]) -> Decision:
    items = graded(criteria, grades)
    deciding, review, unknown, pending, missing, other = [], [], [], [], [], []
    general = [x for x in items if x.rule.kind == "any_of"]
    if general and not any(x.status == "pass" for x in general):
        if all(x.status == "fail" for x in general):
            deciding.extend(general)
        else:
            unknown.extend(x for x in general if x.status == "unknown")
    for x in items:
        kind = x.rule.kind
        if kind == "any_of":
            if x not in deciding and x not in unknown:
                other.append(x)
        elif x.rule.human_review and x.status in ("fail", "unknown"):
            (review if x.status == "fail" else other).append(x)
        elif kind in ("must", "exclude") and x.status == "fail":
            deciding.append(x)
        elif kind in ("must", "exclude") and x.status == "unknown":
            unknown.append(x)
        elif kind == "conditional" and x.status in ("fail", "unknown"):
            pending.append(x)
        elif kind == "document" and x.status in ("fail", "unknown"):
            if is_if_needed(x.rule) and not _needed(x.rule, items):
                other.append(x)  # G16: shown, but does not hold the referral
            else:
                missing.append(x)
        else:
            other.append(x)
    conditional: tuple[Graded, ...] = ()
    if deciding and all(x.reason_check in UNCONFIRMED for x in deciding):
        # G15: no deciding reason could be confirmed on the page; a person decides.
        recommendation = "clinical_review"
    elif deciding:
        recommendation = "deny"
    elif unknown or pending or missing:
        recommendation = "needs_info"
        if not unknown:
            conditional = tuple(missing) + tuple(pending)  # G20: nothing clinical open
    else:
        recommendation = "approve"
    return Decision(
        recommendation,
        tuple(deciding),
        tuple(review),
        tuple(unknown),
        tuple(pending),
        tuple(missing),
        tuple(other),
        conditional,
    )


def missing_items(decision: Decision) -> list[Missing]:
    out = [Missing("document", x.rule.id, x.rule.text) for x in decision.missing_docs]
    out += [Missing("unknown", x.rule.id, x.rule.text) for x in decision.unknown]
    out += [Missing("arrangement", x.rule.id, x.rule.text) for x in decision.pending]
    return out
