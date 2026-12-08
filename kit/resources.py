"""Match a referral's needs to directory entries by category (or an extra need the
entry also serves) and county. An entry whose category is the need comes before
one that only lists it as an extra."""


def match(
    needs: list[str], county: str | None, resources: list[dict]
) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for tag in dict.fromkeys(needs):
        found = [
            entry
            for entry in resources
            if (entry["category"] == tag or tag in entry.get("also", ()))
            and (
                "Any" in entry["counties"]
                or (county is not None and county in entry["counties"])
            )
        ]
        out[tag] = sorted(found, key=lambda entry: entry["category"] != tag)
    return out
