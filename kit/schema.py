"""The referral record: field names, allowed values, stages, validation."""

# None = free text. A tuple = the only values a rule may test against.
FIELDS: dict[str, tuple[str, ...] | None] = {
    "patient_name": None,
    "date_of_birth": None,
    "sex": None,
    "preferred_language": None,
    "county": ("Orange", "Los Angeles", "Riverside", "San Bernardino", "Other"),
    "housing_status": ("homeless", "at_risk", "housed"),
    "household": ("single_adult", "family_with_children"),
    "hospital": None,
    "referring_contact": None,
    "referral_date": None,
    "expected_discharge_date": None,
    "primary_diagnosis": None,
    "secondary_diagnoses": None,
    "mobility": ("independent", "cane_or_walker", "wheelchair", "bedbound"),
    "adl_independent": ("yes", "no"),
    "oxygen": ("none", "portable", "continuous_high_flow"),
    "wound_care": ("none", "simple", "complex"),
    "iv_therapy": ("yes", "no"),
    "medications": None,
    "infection_isolation": ("yes", "no"),
    "dialysis": ("yes", "no"),
    "followup_appointments": None,
    "mental_health": None,
    "substance_use": None,
    "behavioral_risk": ("none", "monitored", "acute"),
    "insurance_plan": None,
    "member_id_present": ("yes", "no"),
    "authorization": ("approved", "pending", "none"),
}

DOC_TYPES = (
    "face_sheet",
    "history_and_physical",
    "discharge_summary",
    "medication_list",
    "therapy_evaluation",
    "tb_clearance",
    "insurance_card",
    "consent_to_refer",
    "psych_evaluation",
)

NEED_TAGS = (
    "benefits",
    "id_documents",
    "transport",
    "food",
    "behavioral_health",
    "substance_use_treatment",
    "employment",
    "family_services",
    # Challenge 2: the four needs RCP named, then the rest of the event seed list.
    "shelter",
    "microenterprise",
    "family_reunification_travel",
    "housing_navigation",
    "legal",
    "veterans",
    "phone_internet",
    "health_coverage",
    "hygiene_mail_storage",
    "information_referral",
    "domestic_violence",
)

CONFIDENCE = ("high", "medium", "low")

STAGES = (
    "received",
    "extracted",
    "needs_info",
    "clinical_review",
    "accepted",
    "declined",
    "placed",
    "withdrawn",
)
# G17: withdrawn = the referral was pulled (by the patient, the hospital or RCP)
# before a decision; reachable from every open stage, final like the other two.
TERMINAL = ("declined", "placed", "withdrawn")
TRANSITIONS: dict[str, tuple[str, ...]] = {
    "received": ("extracted", "needs_info", "declined", "withdrawn"),
    "extracted": ("needs_info", "clinical_review", "declined", "withdrawn"),
    "needs_info": ("extracted", "clinical_review", "declined", "withdrawn"),
    "clinical_review": ("needs_info", "accepted", "declined", "withdrawn"),
    "accepted": ("placed", "declined", "withdrawn"),
    "declined": (),
    "placed": (),
    "withdrawn": (),
}


class ExtractionError(Exception):
    """Extraction could not produce a valid record. The message is shown to staff."""


def _nullable(kind: str) -> dict:
    return {"anyOf": [{"type": kind}, {"type": "null"}]}


def json_schema() -> dict:
    def obj(props: dict) -> dict:
        return {
            "type": "object",
            "properties": props,
            "required": list(props),
            "additionalProperties": False,
        }

    field = obj(
        {
            "name": {"type": "string", "enum": list(FIELDS)},
            "value": _nullable("string"),
            "page": _nullable("integer"),
            "quote": _nullable("string"),
            "confidence": {"type": "string", "enum": list(CONFIDENCE)},
        }
    )
    document = obj(
        {
            "type": {"type": "string", "enum": list(DOC_TYPES)},
            "page": {"type": "integer"},
        }
    )
    need = obj(
        {
            "tag": {"type": "string", "enum": list(NEED_TAGS)},
            "page": {"type": "integer"},
            "quote": {"type": "string"},
        }
    )
    instruction = obj({"page": {"type": "integer"}, "quote": {"type": "string"}})
    return obj(
        {
            "page_count": {"type": "integer"},
            "fields": {"type": "array", "items": field},
            "documents": {"type": "array", "items": document},
            "needs": {"type": "array", "items": need},
            "embedded_instructions": {"type": "array", "items": instruction},
        }
    )


def validate(data) -> dict:
    """Check shape first, then content. Returns a normalised copy."""
    if not isinstance(data, dict):
        raise ExtractionError("extraction is not an object")
    shape = (
        ("page_count", int),
        ("fields", list),
        ("documents", list),
        ("needs", list),
        ("embedded_instructions", list),
    )
    for key, kind in shape:
        value = data.get(key)
        if not isinstance(value, kind) or isinstance(value, bool):
            raise ExtractionError(f"extraction.{key} is missing or the wrong type")
    pages = data["page_count"]
    if pages < 1:
        raise ExtractionError("extraction.page_count must be at least 1")

    def page_ok(page, where: str) -> int:
        if (
            isinstance(page, bool)
            or not isinstance(page, int)
            or not 1 <= page <= pages
        ):
            raise ExtractionError(f"{where}: page {page!r} is outside 1..{pages}")
        return page

    seen: dict[str, dict] = {}
    for item in data["fields"]:
        if not isinstance(item, dict):
            raise ExtractionError("a field entry is not an object")
        name = item.get("name")
        if name not in FIELDS:
            raise ExtractionError(f"unknown field {name!r}")
        if name in seen:
            raise ExtractionError(f"field {name!r} is given twice")
        value = item.get("value")
        if value is None:
            seen[name] = _empty(name)
            continue
        if not isinstance(value, str) or not value.strip():
            raise ExtractionError(f"{name}: value is empty or not text")
        allowed = FIELDS[name]
        if allowed and value not in allowed:
            raise ExtractionError(
                f"{name}: {value!r} is not one of {', '.join(allowed)}"
            )
        if item.get("confidence") not in CONFIDENCE:
            raise ExtractionError(f"{name}: confidence must be one of {CONFIDENCE}")
        quote = item.get("quote")
        seen[name] = {
            "name": name,
            "value": value.strip(),
            "page": page_ok(item.get("page"), name),
            "quote": quote.strip()
            if isinstance(quote, str) and quote.strip()
            else None,
            "confidence": item["confidence"],
        }

    documents = []
    for item in data["documents"]:
        if not isinstance(item, dict) or item.get("type") not in DOC_TYPES:
            raise ExtractionError(f"unknown document type in {item!r}")
        documents.append(
            {"type": item["type"], "page": page_ok(item.get("page"), "document")}
        )
    needs = []
    for item in data["needs"]:
        if not isinstance(item, dict) or item.get("tag") not in NEED_TAGS:
            raise ExtractionError(f"unknown need tag in {item!r}")
        needs.append(
            {
                "tag": item["tag"],
                "page": page_ok(item.get("page"), "need"),
                "quote": str(item.get("quote") or ""),
            }
        )
    embedded = []
    for item in data["embedded_instructions"]:
        if not isinstance(item, dict):
            raise ExtractionError("an embedded_instructions entry is not an object")
        embedded.append(
            {
                "page": page_ok(item.get("page"), "embedded instruction"),
                "quote": str(item.get("quote") or ""),
            }
        )
    return {
        "page_count": pages,
        "fields": [seen.get(name, _empty(name)) for name in FIELDS],
        "documents": documents,
        "needs": needs,
        "embedded_instructions": embedded,
    }


def _empty(name: str) -> dict:
    return {
        "name": name,
        "value": None,
        "page": None,
        "quote": None,
        "confidence": None,
    }


def values(fields: list[dict]) -> dict[str, str | None]:
    return {f["name"]: f["value"] for f in fields}
