"""A short plain-language summary of the recommendation. It never changes it."""

import json

import anthropic

from kit.extract import FALLBACK_BETA, make_client

_SYSTEM = (
    "Rewrite the summary you are given in plain language for an intake coordinator, in"
    " at most three sentences. Use only the facts given. Do not add, remove or change"
    " the recommendation, any rule ID, status or count, and do not give medical advice."
)


_WORDS = {
    "approve": "approve",
    "deny": "deny",
    "needs_info": "ask for more information",
    "clinical_review": "send for clinical review",
}


def _ids(items) -> str:
    shown = [f"{x.rule.id} ({x.label.lower()})" for x in items[:5]]
    more = len(items) - len(shown)
    return ", ".join(shown) + (f" and {more} more" if more > 0 else "")


def template(decision) -> str:
    """The recommendation in one or two plain sentences, from the grades alone."""
    if decision.recommendation == "clinical_review":
        text = (
            "Send for clinical review: the deny reasons could not be confirmed on the"
            f" page. Rules: {_ids(decision.deciding)}."
        )
    elif decision.recommendation == "deny":
        text = f"Recommend deny. Deciding rules: {_ids(decision.deciding)}."
    elif decision.recommendation == "needs_info":
        parts = []
        if decision.unknown:
            parts.append(
                f"{len(decision.unknown)} rule(s) can't be checked from this packet"
            )
        if decision.pending:
            parts.append(f"{len(decision.pending)} arrangement(s) not confirmed")
        if decision.missing_docs:
            parts.append(f"{len(decision.missing_docs)} document(s) missing")
        text = "Ask the hospital before deciding: " + "; ".join(parts) + "."
        if decision.conditional:
            pending = ", ".join(x.rule.id for x in decision.conditional)
            text += f" Conditional accept possible, pending: {pending}."
    else:
        text = "Recommend approve. No rule fails and none is left open."
    if decision.review:
        text += f" Clinical review needed: {_ids(decision.review)}."
    return text


def write(decision, settings, client=None, allow=None) -> str:
    base = template(decision)
    if settings.extract_mode != "live":
        return base
    if client is None:
        if not settings.api_key:
            return base
        client = make_client(settings)

    def rows(items):
        return [
            {"rule": x.rule.id, "text": x.rule.text, "status": x.label} for x in items
        ]

    payload = {
        "summary": base,
        "recommendation": _WORDS[decision.recommendation],
        "deciding": rows(decision.deciding),
        "clinical_review": rows(decision.review),
        "cannot_tell": rows(decision.unknown),
        "not_arranged": rows(decision.pending),
        "missing_documents": rows(decision.missing_docs),
    }
    if allow is not None and not allow():
        return base  # daily request limit used up: the plain summary stands
    try:
        response = client.beta.messages.create(
            model=settings.extract_model,
            max_tokens=1024,
            betas=[FALLBACK_BETA],
            fallbacks="default",
            output_config={"effort": "low"},
            system=_SYSTEM,
            messages=[{"role": "user", "content": json.dumps(payload)}],
        )
    except anthropic.APIError:
        return base
    if response.stop_reason != "end_turn":
        return base
    text = next((block.text for block in response.content if block.type == "text"), "")
    return text.strip() or base
