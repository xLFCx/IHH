import copy
import json

import pytest

from kit import config, rules
from tools import import_resources as imp

SEED_PATH = config.ROOT / "rules" / "sources" / "oc-resources.seed.json"

ENTRY = {
    "id": "211-orange-county",
    "name": "211 Orange County (211OC) helpline",
    "organization": "Orange County United Way",
    "category": "other",
    "tags": ["helpline"],
    "description": "Helpline.",
    "services": ["Information and referral by phone"],
    "eligibility": None,
    "population": ["anyone"],
    "how_to_access": "mixed",
    "referral_required": False,
    "phone": "2-1-1 or 888-600-4357 (toll-free)",
    "address": None,
    "city": None,
    "hours": None,
    "languages": None,
    "cost": "Free",
    "website": "https://211oc.org/",
    "source_url": "https://211oc.org/frequently-asked-questions/",
    "source_quote": "Callers seeking assistance can dial 2-1-1",
    "verified_date": "2026-10-13",
    "confidence": "high",
    "notes": "Two numbers were found.",
}


def seed(*entries):
    return {"generated": "2026-10-13", "disclaimer": "x", "resources": list(entries)}


def with_(**changes):
    entry = copy.deepcopy(ENTRY)
    entry.update(changes)
    return entry


@pytest.mark.parametrize(
    "seed_category,tag",
    [
        ("other", "information_referral"),
        ("behavioral-health", "behavioral_health"),
        ("id-documents", "id_documents"),
        ("transportation", "transport"),
        ("shelter", "shelter"),
        ("family-reunification-travel", "family_reunification_travel"),
    ],
)
def test_seed_category_maps_to_a_kit_need_tag(seed_category, tag):
    [out] = imp.convert(seed(with_(category=seed_category)))
    assert out["category"] == tag


def test_values_are_copied_verbatim_and_unknown_stays_unknown():
    [out] = imp.convert(seed(ENTRY))
    assert out["phone"] == "2-1-1 or 888-600-4357 (toll-free)"
    assert out["url"] == "https://211oc.org/"
    assert out["eligibility"] is None and out["hours"] is None
    assert out["referral_required"] is False
    assert out["source_url"] == ENTRY["source_url"]
    assert out["verified_date"] == "2026-10-13" and out["confidence"] == "high"
    assert out["counties"] == ["Orange"]


def test_address_is_never_carried_over():
    [out] = imp.convert(seed(with_(address="1 Main St")))
    assert "address" not in out and "1 Main St" not in json.dumps(out)


@pytest.mark.parametrize(
    "changes,match",
    [
        ({"source_url": None}, r"resources\[1\] 'bad'.*source_url"),
        ({"source_url": "ftp://x"}, r"resources\[1\] 'bad'.*source_url"),
        ({"source_quote": ""}, r"resources\[1\] 'bad'.*source_quote"),
        ({"verified_date": None}, r"resources\[1\] 'bad'.*verified_date"),
        ({"confidence": "sure"}, r"resources\[1\] 'bad'.*confidence"),
        ({"category": "meals"}, r"resources\[1\] 'bad'.*unknown category 'meals'"),
        ({"phone": 2110}, r"resources\[1\] 'bad'.*phone"),
    ],
)
def test_an_entry_that_breaks_the_rules_refuses_the_whole_file(changes, match):
    with pytest.raises(imp.ImportProblem, match=match):
        imp.convert(seed(ENTRY, with_(id="bad", **changes)))


def test_duplicate_id_is_refused():
    with pytest.raises(imp.ImportProblem, match="duplicate id '211-orange-county'"):
        imp.convert(seed(ENTRY, ENTRY))


def test_rendered_file_loads_through_the_kit_loader(tmp_path):
    entries = imp.convert(seed(ENTRY, with_(id="b", category="shelter", name="B")))
    path = tmp_path / "resources.yaml"
    path.write_text(imp.render(entries, "oc-resources.seed.json", "2026-10-13"))
    loaded = rules._resources(path)
    assert [e["name"] for e in loaded] == [ENTRY["name"], "B"]
    assert loaded[0]["eligibility"] == "" and loaded[0]["phone"] == ENTRY["phone"]
    assert loaded[0]["confidence"] == "high"


def test_the_event_seed_converts_all_forty_entries(tmp_path):
    data = json.loads(SEED_PATH.read_text())
    entries = imp.convert(data)
    assert len(entries) == len(data["resources"]) == 40
    path = tmp_path / "resources.yaml"
    path.write_text(imp.render(entries, SEED_PATH.name, data["generated"]))
    assert len(rules._resources(path)) == 40


def test_without_write_nothing_is_changed(tmp_path, capsys):
    out = tmp_path / "resources.yaml"
    out.write_text("before\n")
    assert imp.main([str(SEED_PATH), "--out", str(out)]) == 0
    assert out.read_text() == "before\n"
    assert "40 entries" in capsys.readouterr().out
    assert list(tmp_path.iterdir()) == [out]


def test_write_replaces_the_file_and_keeps_a_dated_backup(tmp_path):
    out = tmp_path / "resources.yaml"
    out.write_text("before\n")
    assert imp.main([str(SEED_PATH), "--out", str(out), "--write"]) == 0
    assert len(rules._resources(out)) == 40
    [backup] = [p for p in tmp_path.iterdir() if p != out]
    assert backup.name.startswith("resources.yaml.bak.")
    assert backup.read_text() == "before\n"


def test_a_bad_seed_writes_nothing(tmp_path, capsys):
    bad = tmp_path / "seed.json"
    bad.write_text(json.dumps(seed(with_(source_url=None))))
    out = tmp_path / "resources.yaml"
    out.write_text("before\n")
    assert imp.main([str(bad), "--out", str(out), "--write"]) == 1
    assert out.read_text() == "before\n"
    assert "source_url" in capsys.readouterr().err


ADDITIONS_PATH = SEED_PATH.with_name("local-additions.json")


def test_several_source_files_are_imported_together(tmp_path, capsys):
    out = tmp_path / "resources.yaml"
    args = [str(SEED_PATH), str(ADDITIONS_PATH), "--out", str(out), "--write"]
    assert imp.main(args) == 0
    loaded = rules._resources(out)
    assert len(loaded) == 44
    assert "domestic_violence: 2" in capsys.readouterr().out
    text = out.read_text()
    assert "oc-resources.seed.json" in text and "local-additions.json" in text


def test_an_id_repeated_across_files_is_refused(tmp_path, capsys):
    other = tmp_path / "other.json"
    other.write_text(json.dumps(seed(ENTRY)))
    out = tmp_path / "resources.yaml"
    assert imp.main([str(SEED_PATH), str(other), "--out", str(out)]) == 1
    assert "duplicate id '211-orange-county'" in capsys.readouterr().err


CORRECTIONS_PATH = SEED_PATH.with_name("corrections.json")


def correction(**changes):
    base = {
        "id": "211-orange-county",
        "set": {"phone": "2-1-1"},
        "source_url": "https://example.org/page",
        "source_quote": "Call 2-1-1",
        "verified_date": "2026-10-17",
    }
    base.update(changes)
    return base


def test_a_correction_replaces_a_field_and_says_where_it_came_from():
    [out] = imp.apply_corrections(
        [copy.deepcopy(ENTRY)],
        [correction(append_notes="Phone checked again.")],
    )
    assert out["phone"] == "2-1-1"
    assert "Corrected 2026-10-17" in out["notes"]
    assert "https://example.org/page" in out["notes"]
    assert '"Call 2-1-1"' in out["notes"]
    assert "Phone checked again." in out["notes"]
    assert out["notes"].startswith(ENTRY["notes"])


@pytest.mark.parametrize(
    "changes,match",
    [
        ({"id": "no-such-entry"}, "no-such-entry.*no entry"),
        ({"set": {"source_url": "https://x"}}, "cannot be corrected"),
        ({"source_quote": ""}, "source_quote"),
        ({"source_url": "ftp://x"}, "source_url"),
        ({"verified_date": ""}, "verified_date"),
        ({"set": {}}, "nothing to change"),
    ],
)
def test_a_bad_correction_is_refused(changes, match):
    with pytest.raises(imp.ImportProblem, match=match):
        imp.apply_corrections([copy.deepcopy(ENTRY)], [correction(**changes)])


def test_the_shipped_corrections_apply_to_the_shipped_directory():
    directory = {
        e["name"]: e for e in rules.load_rules(config.ROOT / "rules").resources
    }
    wardrobes = directory["Working Wardrobes: Rebuilding Careers Program"]
    assert "1701 E. Edinger Ave., Building J2" in wardrobes["notes"]
    accelerator = directory["Business Accelerator Program (six-week no-cost course)"]
    assert "November 17-December 22, 2026" in accelerator["hours"]
    reconnect = directory[
        "Reconnection Program (help returning to your home community)"
    ]
    assert "(714) 754-5346" in reconnect["phone"]
    assert "754-4977" in reconnect["phone"] and "unconfirmed" in reconnect["phone"]
    assert reconnect["confidence"] == "low"
