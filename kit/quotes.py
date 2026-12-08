"""Check that an extracted quote really appears on the page it cites."""

import re

SCANNED_MAX_CHARS = 20
# A quote shorter than this proves nothing: "e" is on every page.
MIN_QUOTE_CHARS = 4
_DASHES = str.maketrans({c: "-" for c in "‐‑‒–—−"})


def normalize(text: str) -> str:
    return " ".join(text.lower().split())


def _squash(text: str) -> str:
    """Compare on letters and punctuation only: a PDF text layer wraps lines, breaks
    words at hyphens, and spaces colons and dashes differently from the page image."""
    return re.sub(r"[\s\-]+", "", text.lower().translate(_DASHES))


def verify(fields: list[dict], texts: list[str]) -> dict[str, str]:
    """yes = quote found; no = not found; scanned = page has no text layer; none = unstated."""
    out: dict[str, str] = {}
    for field in fields:
        name, page = field["name"], field["page"]
        if field["value"] is None:
            out[name] = "none"
            continue
        if not page or page > len(texts):
            # A page the PDF does not have: the citation itself is wrong.
            out[name] = "no"
            continue
        raw = texts[page - 1]
        quote = _squash(field["quote"] or "")
        if len(normalize(raw)) <= SCANNED_MAX_CHARS:
            out[name] = "scanned"
        elif len(quote) >= MIN_QUOTE_CHARS and quote in _squash(raw):
            out[name] = "yes"
        else:
            out[name] = "no"
    return out
