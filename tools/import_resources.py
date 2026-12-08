"""Turn the sourced resource lists into rules/resources.yaml.

venv/bin/python -m tools.import_resources rules/sources/oc-resources.seed.json \
    rules/sources/local-additions.json
    # checks every entry and prints what it would write; changes nothing
... --write
    # replaces rules/resources.yaml, keeping a dated .bak beside it

oc-resources.seed.json is the event repo's file, kept byte for byte. Entries we add
go in local-additions.json, in the same format and held to the same checks.

Values are copied as they are. A blank field stays blank and the page shows it as
unknown. Street addresses are left out: the seed's own notes say a listed address
is often a head office, and survivor-serving sites must never be shown.
"""

import argparse
import copy
import json
import os
import shutil
import sys
import tempfile
from datetime import date
from pathlib import Path

import yaml

from kit import config, rules
from kit.schema import CONFIDENCE, NEED_TAGS

# Seed category -> kit need tag, where the name differs beyond "-" vs "_".
CATEGORY_MAP = {
    "behavioral-health": "behavioral_health",
    "id-documents": "id_documents",
    "transportation": "transport",
    "other": "information_referral",
}
# Seed tag -> an extra need the entry also serves. Only tags that NAME a need are
# listed; population tags (seniors, spanish, couples...) and places are left out,
# except two the op chose on 10/17: "survivors" -> domestic_violence (WISEPlace) and
# "families" -> family_services (Family Coordinated Entry).
# A tag that maps to the entry's own category adds nothing.
SEED_TAG_NEEDS = {
    # shelter
    "emergency-shelter": "shelter",
    "bed-reservation": "shelter",
    "family-shelter": "shelter",
    "shelter-referral": "shelter",
    # housing navigation
    "coordinated-entry": "housing_navigation",
    "coordinated-entry-access-point": "housing_navigation",
    "housing-navigation": "housing_navigation",
    "housing-placement": "housing_navigation",
    "housing-deposits": "housing_navigation",
    "rapid-rehousing": "housing_navigation",
    "permanent-supportive-housing": "housing_navigation",
    "housing-choice-voucher": "housing_navigation",
    # benefits and health coverage
    "calfresh": "benefits",
    "calworks": "benefits",
    "general-relief": "benefits",
    "capi": "benefits",
    "ebt": "benefits",
    "medi-cal": "health_coverage",
    "medi-cal-enrollment": "health_coverage",
    "calaim": "health_coverage",
    # food
    "calfresh-enrollment": "food",
    "calfresh-help": "food",
    "food-pantry": "food",
    "groceries": "food",
    "hot-meal": "food",
    "meals": "food",
    "tefap": "food",
    # ID, transport, phone
    "birth-certificate": "id_documents",
    "california-id": "id_documents",
    "vital-records": "id_documents",
    "bus": "transport",
    "bus-passes": "transport",
    "reduced-fare": "transport",
    "cell-phone": "phone_internet",
    "lifeline": "phone_internet",
    # health and safety
    "mental-health": "behavioral_health",
    "behavioral-health": "behavioral_health",
    "crisis": "behavioral_health",
    "suicide-prevention": "behavioral_health",
    "substance-use": "substance_use_treatment",
    "survivors": "domestic_violence",
    "families": "family_services",
    # work, money, legal, veterans
    "job-search": "employment",
    "resume": "employment",
    "vocational-training": "employment",
    "micro-business": "microenterprise",
    "microloan": "microenterprise",
    "small-business-loan": "microenterprise",
    "expungement": "legal",
    "immigration": "legal",
    "va-benefits": "veterans",
    # daily living and travel home
    "mail": "hygiene_mail_storage",
    "showers": "hygiene_mail_storage",
    "laundry": "hygiene_mail_storage",
    "lockers": "hygiene_mail_storage",
    "reunification": "family_reunification_travel",
    "return-home": "family_reunification_travel",
    "bus-ticket": "family_reunification_travel",
    "information-referral": "information_referral",
}
# The seed lists Orange County services only.
COUNTIES = ["Orange"]
TEXT_OR_BLANK = ("eligibility", "phone", "website", "hours", "how_to_access", "notes")


class ImportProblem(Exception):
    pass


def _tag(category) -> str:
    if not isinstance(category, str):
        raise ImportProblem(f"unknown category {category!r}")
    tag = CATEGORY_MAP.get(category, category.replace("-", "_"))
    if tag not in NEED_TAGS:
        raise ImportProblem(f"unknown category {category!r}")
    return tag


def _web(value) -> bool:
    return isinstance(value, str) and value.startswith(("https://", "http://"))


def _entry(raw) -> dict:
    if not isinstance(raw, dict):
        raise ImportProblem("entry is not a mapping")
    if not _web(raw.get("source_url")):
        raise ImportProblem("source_url must be a web link")
    if not isinstance(raw.get("source_quote"), str) or not raw["source_quote"]:
        raise ImportProblem("source_quote is missing")
    if not isinstance(raw.get("verified_date"), str) or not raw["verified_date"]:
        raise ImportProblem("verified_date is missing")
    if raw.get("confidence") not in CONFIDENCE:
        raise ImportProblem(f"confidence must be one of {', '.join(CONFIDENCE)}")
    if not isinstance(raw.get("name"), str) or not raw["name"]:
        raise ImportProblem("name is missing")
    for key in TEXT_OR_BLANK:
        if raw.get(key) is not None and not isinstance(raw[key], str):
            raise ImportProblem(f"{key} must be text or null")
    if raw.get("website") and not _web(raw["website"]):
        raise ImportProblem("website must be a web link")
    if raw.get("referral_required") not in (True, False, None):
        raise ImportProblem("referral_required must be true, false or null")
    category = _tag(raw.get("category"))
    tags = raw.get("tags") or []
    if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
        raise ImportProblem("tags must be a list of text")
    extra = {SEED_TAG_NEEDS[t] for t in tags if t in SEED_TAG_NEEDS} - {category}
    return {
        "name": raw["name"],
        "category": category,
        "counties": list(COUNTIES),
        "eligibility": raw.get("eligibility"),
        "phone": raw.get("phone"),
        "url": raw.get("website"),
        "hours": raw.get("hours"),
        "how_to_access": raw.get("how_to_access"),
        "referral_required": raw.get("referral_required"),
        "confidence": raw["confidence"],
        "verified_date": raw["verified_date"],
        "source_url": raw["source_url"],
        "notes": raw.get("notes"),
        "also": [tag for tag in NEED_TAGS if tag in extra],
    }


def convert(seed) -> list[dict]:
    """Every entry is checked; one bad entry refuses the whole file."""
    items = seed.get("resources") if isinstance(seed, dict) else None
    if not isinstance(items, list) or not items:
        raise ImportProblem("the seed has no 'resources' list")
    out, seen = [], set()
    for index, raw in enumerate(items):
        rid = raw.get("id") if isinstance(raw, dict) else None
        where = f"resources[{index}] {rid!r}" if rid else f"resources[{index}]"
        if rid in seen:
            raise ImportProblem(f"{where}: duplicate id {rid!r}")
        seen.add(rid)
        try:
            out.append(_entry(raw))
        except ImportProblem as exc:
            raise ImportProblem(f"{where}: {exc}") from None
    return out


def render(entries: list[dict], source_name: str, generated: str) -> str:
    header = (
        f"# GENERATED by tools/import_resources.py from rules/sources/: {source_name}\n"
        f"# (generated {generated}). Edit a source file and re-run the tool;\n"
        "# do not edit this file by hand. A blank value means the source did not say.\n"
        "# Re-verify an entry with the organization before giving it to anyone.\n"
    )
    body = yaml.safe_dump(
        {"resources": entries}, sort_keys=False, allow_unicode=True, width=100
    )
    return header + body


# Fields a correction may replace. Sources, ids and categories stay as published.
CORRECTABLE = ("name", "phone", "hours", "eligibility", "website", "confidence")


def apply_corrections(raw_entries: list[dict], corrections: list) -> list[dict]:
    """Apply sourced corrections (rules/sources/corrections.json) to event-format
    entries by id. Each one names its source and quote; that provenance is added to
    the entry's notes, so the page says what changed and where it came from."""
    out = [copy.deepcopy(e) for e in raw_entries]
    by_id = {e.get("id"): e for e in out}
    for index, fix in enumerate(corrections):
        where = f"corrections[{index}] {fix.get('id')!r}"
        entry = by_id.get(fix.get("id"))
        if entry is None:
            raise ImportProblem(f"{where}: no entry has that id")
        if not _web(fix.get("source_url")):
            raise ImportProblem(f"{where}: source_url must be a web link")
        for key in ("source_quote", "verified_date"):
            if not isinstance(fix.get(key), str) or not fix[key]:
                raise ImportProblem(f"{where}: {key} is missing")
        changes = fix.get("set") or {}
        bad = [k for k in changes if k not in CORRECTABLE]
        if bad:
            raise ImportProblem(f"{where}: {', '.join(bad)} cannot be corrected")
        if not changes and not fix.get("append_notes"):
            raise ImportProblem(f"{where}: nothing to change")
        entry.update(changes)
        note = (
            f"Corrected {fix['verified_date']} from {fix['source_url']}:"
            f' "{fix["source_quote"]}"'
        )
        if fix.get("append_notes"):
            note += f" {fix['append_notes']}"
        entry["notes"] = f"{entry['notes']} {note}" if entry.get("notes") else note
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("seed", type=Path, nargs="+")
    parser.add_argument(
        "--out", type=Path, default=config.ROOT / "rules" / "resources.yaml"
    )
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args(argv)
    raw_entries: list[dict] = []
    fixes: list[tuple[Path, list]] = []
    seen: dict = {}
    for path in args.seed:
        try:
            data = json.loads(path.read_text())
            if isinstance(data, dict) and "corrections" in data:
                fixes.append((path, data["corrections"]))
                continue
            convert(data)  # every entry checked, with this file's own positions
            for raw in data["resources"]:
                if raw.get("id") in seen:
                    raise ImportProblem(
                        f"duplicate id {raw['id']!r} (also in {seen[raw['id']]})"
                    )
                seen[raw.get("id")] = path.name
            raw_entries += data["resources"]
        except (OSError, ValueError, ImportProblem) as exc:
            print(f"STOP: {path}: {exc}", file=sys.stderr)
            return 1
    for path, corrections in fixes:
        try:
            raw_entries = apply_corrections(raw_entries, corrections)
            entries = convert({"resources": raw_entries})
        except ImportProblem as exc:
            print(f"STOP: {path}: {exc}", file=sys.stderr)
            return 1
    entries = convert({"resources": raw_entries})
    text = render(
        entries,
        ", ".join(p.name for p in args.seed),
        ", ".join(
            str(json.loads(p.read_text()).get("generated") or "unknown")
            for p in args.seed
        ),
    )
    # Prove the kit itself accepts the file before anything is replaced.
    fd, tmp = tempfile.mkstemp(
        prefix=".resources-", suffix=".yaml", dir=args.out.parent
    )
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
        loaded = rules._resources(Path(tmp))
        if len(loaded) != len(entries):
            raise rules.RuleError(f"loaded {len(loaded)} of {len(entries)} entries")
        counts: dict[str, int] = {}
        for entry in loaded:
            counts[entry["category"]] = counts.get(entry["category"], 0) + 1
        print(f"{len(loaded)} entries from {', '.join(p.name for p in args.seed)}:")
        for tag in NEED_TAGS:
            print(f"  {tag}: {counts.get(tag, 0)}")
        if not args.write:
            print(f"Nothing written. Add --write to replace {args.out}.")
            return 0
        if args.out.exists():
            stamp = date.today().strftime("%Y%m%d")
            backup = args.out.with_name(f"{args.out.name}.bak.{stamp}-import")
            n = 1
            while backup.exists():
                n += 1
                backup = args.out.with_name(f"{args.out.name}.bak.{stamp}-import-{n}")
            shutil.copy2(args.out, backup)
        os.chmod(tmp, 0o644)
        os.replace(tmp, args.out)
        tmp = None
        print(f"Wrote {args.out}.")
        return 0
    except rules.RuleError as exc:
        print(f"STOP: the kit would refuse the result: {exc}", file=sys.stderr)
        return 1
    finally:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)


if __name__ == "__main__":
    sys.exit(main())
