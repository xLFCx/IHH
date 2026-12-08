from kit import config, resources, rules

SHIPPED = rules.load_rules(config.ROOT / "rules").resources


def entry(name, category, counties):
    return {"name": name, "category": category, "counties": counties}


DIRECTORY = [
    entry("Statewide benefits", "benefits", ["Any"]),
    entry("Orange benefits desk", "benefits", ["Orange"]),
    entry("Orange pantry", "food", ["Orange"]),
    entry("Statewide food", "food", ["Any"]),
]


def names(entries):
    return [e["name"] for e in entries]


def test_needs_map_to_county_and_any_county_entries():
    out = resources.match(["benefits", "food"], "Orange", DIRECTORY)
    assert list(out) == ["benefits", "food"]
    assert names(out["benefits"]) == ["Statewide benefits", "Orange benefits desk"]
    assert names(out["food"]) == ["Orange pantry", "Statewide food"]


def test_other_county_gets_only_any_county_entries():
    out = resources.match(["food"], "Riverside", DIRECTORY)
    assert names(out["food"]) == ["Statewide food"]


def test_unstated_county_falls_back_to_any_county_entries():
    out = resources.match(["benefits"], None, DIRECTORY)
    assert names(out["benefits"]) == ["Statewide benefits"]


def test_need_with_no_match_is_kept_with_an_empty_list():
    out = resources.match(["transport"], "Other", DIRECTORY)
    assert out == {"transport": []}


def test_duplicate_needs_are_collapsed_and_no_needs_is_empty():
    assert list(resources.match(["food", "food"], "Orange", DIRECTORY)) == ["food"]
    assert resources.match([], "Orange", DIRECTORY) == {}


def test_shipped_directory_is_the_sourced_orange_county_list():
    assert len(SHIPPED) == 44
    assert all(e["counties"] == ["Orange"] for e in SHIPPED)
    assert all(e["source_url"] and e["verified_date"] for e in SHIPPED)
    assert not any("SAMPLE" in e["name"] or "555-" in e["phone"] for e in SHIPPED)


def test_the_four_needs_rcp_named_all_have_entries():
    out = resources.match(
        ["shelter", "employment", "microenterprise", "family_reunification_travel"],
        "Orange",
        SHIPPED,
    )
    assert all(out[tag] for tag in out), out.keys()
