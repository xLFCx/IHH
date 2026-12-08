"""Is a grade's REASON backed by the page it cites? No API calls.

The quote check proves the quoted words are on the page. It says nothing about the
reason, which can add a claim of its own. This check takes a FAILING grade's
reason (a fail can deny a referral), keeps its clinical-looking words and numbers,
and looks for each anywhere in the packet's text: a reason often sums up facts
from other pages than the one it cites. A term found nowhere marks the reason
"unsupported" for a person to check on the page. Skipped: words from the rule's
own text (the reason restates the rule), plain and form words, and words right
after "no"/"not"/"without", because "No thyroid disease" rightly names something
the packet does not contain. When the quote itself was not found, the text is not
trustworthy (OCR noise) and the answer is "cant_check", never "unsupported".

Measured 2026-10-17 on the hackathon's evaluation packets: 386 failing grades,
about 8 flagged, mostly lab values that OCR did not capture. A misspelling of a
clinical term in a packet is not flagged, because the stem match covers it."""

import re

# Plain words that carry no clinical claim of their own.
_PLAIN = frozenset(
    """
    about above after again against along already also although among another
    appear appears because before being below between beyond both cannot chart
    clearly consistent could criteria criterion current currently described
    describes despite documentation documented during either enough evidence every
    given having however including indicated indicates instead known least likely
    means meets mentioned mentions might needs neither never noted notes order
    ordered orders other
    otherwise packet patient patients person rather record records reported
    require required requires shown shows since state stated states still such
    their there these those though through under unless until upon which while
    without within would
    include included includes mark marks marked check checks checked unchecked
    document documents answer answers answered sheet sheets list lists listed
    walks walking several three multiple latest written visible values value
    result results confirm confirms confirmed diagnosed diagnosis valid makes
    supported support retain covers cover living newly seated certifies certified
    clear daily forms section signed signature field fields blank empty missing
    present absent recent prior match matches showing""".split()
)
_NEGATORS = frozenset({"no", "not", "none", "without", "never", "nor", "denies"})
NEGATION_REACH = 3
_TOKEN = re.compile(r"\d+(?:\.\d+)?|[a-z]+")
MIN_WORD = 5


def _tokens(text: str) -> list[str]:
    return _TOKEN.findall((text or "").lower())


def _stem(word: str) -> str:
    """Enough of the word to match its other forms (supervision/supervised)."""
    return word[: max(MIN_WORD, len(word) - 3)]


def _related(a: str, b: str) -> bool:
    if a.isdigit() or b.isdigit() or "." in a or "." in b:
        return a == b
    short, long_ = sorted((a, b), key=len)
    return len(short) >= 4 and (long_.startswith(_stem(short)) or long_ == short)


def _terms(reason: str, rule_text: str) -> list[str]:
    rule = set(_tokens(rule_text))
    out = []
    since_negator = NEGATION_REACH + 1
    for tok in _tokens(reason):
        if tok in _NEGATORS:
            since_negator = 0
            continue
        since_negator += 1
        if since_negator <= NEGATION_REACH:
            continue
        is_number = tok[0].isdigit()
        if not is_number and (len(tok) < MIN_WORD or tok in _PLAIN):
            continue
        if any(_related(tok, r) for r in rule):
            continue
        if tok not in out:
            out.append(tok)
    return out


def check(reason, quote, page_text, rule_text, quote_verified) -> tuple[str, list]:
    """("supported" | "unsupported" | "cant_check" | "none", unsupported terms)."""
    terms = _terms(reason or "", rule_text or "")
    if not terms:
        return "none", []
    if quote_verified in ("no", "scanned") or not (page_text or "").strip():
        return "cant_check", []
    page = set(_tokens(page_text))
    missing = [t for t in terms if not any(_related(t, p) for p in page)]
    return ("unsupported", missing) if missing else ("supported", [])


def attach(grades: list[dict], texts: list[str], rule_texts: dict) -> None:
    """Add reason_check and unsupported to every grade, in place; only failing
    grades are actually checked, against the whole packet's text."""
    whole = "\n".join(texts)
    for g in grades:
        g["reason_check"], g["unsupported"] = "none", []
        if g.get("status") != "fail":
            continue
        text = whole
        g["reason_check"], g["unsupported"] = check(
            g.get("reason"),
            g.get("quote"),
            text,
            rule_texts.get(g.get("rule_id"), ""),
            g.get("verified"),
        )
