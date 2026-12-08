"""The prompt library: vetted prompts staff can reuse, filled from one referral.

The kit never sends these anywhere. It prepares text for a person to read, check
and paste into the AI tool their organisation has approved."""

import re

# Never placed in a prompt, whatever the prompt file says: they identify a person.
IDENTIFIERS = ("patient_name", "date_of_birth", "referring_contact")
# Placeholders that are not single extracted facts.
COMPUTED = ("missing_items", "summary")
PLACEHOLDER = re.compile(r"\{([a-z_]+)\}")
NOT_STATED = "[not stated in the packet]"


def placeholders(text: str) -> list[str]:
    return PLACEHOLDER.findall(text)


def fill(entry: dict, view: dict) -> str:
    """The prompt text with this referral's facts in place of the {placeholders}."""
    values = {f["name"]: f["value"] for f in view["fields"]}
    missing = "\n".join(f"- {m.key}: {m.reason}" for m in view["missing"])

    def swap(match):
        name = match.group(1)
        if name in IDENTIFIERS:
            return "[left out: identifies the patient]"
        if name == "missing_items":
            return missing or "- nothing is missing"
        if name == "summary":
            return view.get("summary") or NOT_STATED
        value = values.get(name)
        return str(value).replace("_", " ") if value else NOT_STATED

    return PLACEHOLDER.sub(swap, entry["prompt"]).strip()
