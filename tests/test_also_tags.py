"""A directory entry can serve more than one need, but only where the seed's own
tags say so, through one explicit table in tools/import_resources.py."""

import copy

import pytest

from kit import config, resources, rules
from tools import import_resources as imp
from tests.test_import_resources import ENTRY, seed


def with_tags(category, tags):
    entry = copy.deepcopy(ENTRY)
    entry.update(category=category, tags=tags)
    return entry


def test_a_mapped_seed_tag_adds_a_need():
    [out] = imp.convert(seed(with_tags("other", ["coordinated-entry", "helpline"])))
    assert out["category"] == "information_referral"
    assert out["also"] == ["housing_navigation"]


def test_a_tag_naming_the_entrys_own_category_adds_nothing():
    [out] = imp.convert(
        seed(with_tags("shelter", ["emergency-shelter", "bed-reservation"]))
    )
    assert out["also"] == []


def test_unmapped_tags_add_nothing():
    [out] = imp.convert(seed(with_tags("legal", ["seniors", "low-income", "spanish"])))
    assert out["also"] == []


def test_every_mapping_points_at_a_known_need():
    assert set(imp.SEED_TAG_NEEDS.values()) <= set(rules.NEED_TAGS)


def test_an_entry_is_found_under_its_extra_needs_too():
    directory = [
        {
            "name": "Hub",
            "category": "hygiene_mail_storage",
            "counties": ["Orange"],
            "also": ["housing_navigation"],
        },
        {"name": "Pantry", "category": "food", "counties": ["Orange"]},
    ]
    out = resources.match(["housing_navigation", "food"], "Orange", directory)
    assert [e["name"] for e in out["housing_navigation"]] == ["Hub"]
    assert [e["name"] for e in out["food"]] == ["Pantry"]


@pytest.mark.parametrize("also", [["meals"], "food", ["food", "food"]])
def test_the_loader_refuses_a_bad_also_list(tmp_path, also):
    entries = imp.convert(seed(ENTRY))
    entries[0]["also"] = also
    path = tmp_path / "resources.yaml"
    path.write_text(imp.render(entries, "x.json", "2026-10-17"))
    with pytest.raises(rules.RuleError, match="also"):
        rules._resources(path)


def test_the_shipped_directory_uses_extra_needs():
    shipped = rules.load_rules(config.ROOT / "rules").resources
    found = resources.match(["housing_navigation"], "Orange", shipped)
    names = [e["name"] for e in found["housing_navigation"]]
    assert "211 Orange County (211OC) helpline" in names
