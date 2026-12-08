"""The event's twelve made-up clients (C01-C12) run against the shipped directory.

Each test states what the event repo expects for that client. The directory is
matched by need tag only, with no API call.
"""

import html
import json
import re

import pytest

from kit import config, resources, rules
from tools import import_resources as imp

SOURCES = config.ROOT / "rules" / "sources"
SCENARIOS = {
    s["id"]: s
    for s in json.loads((SOURCES / "client-scenarios.json").read_text())["scenarios"]
}
SEED = [
    entry
    for name in ("oc-resources.seed.json", "local-additions.json")
    for entry in json.loads((SOURCES / name).read_text())["resources"]
]
DIRECTORY = rules.load_rules(config.ROOT / "rules").resources


def matched(scenario_id, directory=DIRECTORY):
    tags = [imp._tag(need) for need in SCENARIOS[scenario_id]["needs"]]
    return resources.match(tags, "Orange", directory)


def test_all_twelve_scenarios_are_present():
    assert sorted(SCENARIOS) == [f"C{n:02d}" for n in range(1, 13)]


@pytest.mark.parametrize(
    "scenario_id", ["C01", "C02", "C04", "C05", "C06", "C07", "C08", "C09", "C12"]
)
def test_every_stated_need_has_at_least_one_sourced_entry(scenario_id):
    out = matched(scenario_id)
    assert out and all(out.values()), {tag: len(e) for tag, e in out.items()}
    assert all(e["source_url"] for entries in out.values() for e in entries)


def test_c01_shelters_say_a_referral_is_needed():
    shelters = matched("C01")["shelter"]
    assert any(e["referral_required"] for e in shelters)


def test_c03_travel_home_offers_nothing_confident_for_an_adult():
    # Devon is 29. The only high-confidence entry is limited to ages 12 to 21.
    travel = matched("C03")["family_reunification_travel"]
    assert travel
    for entry in travel:
        assert entry["confidence"] == "low" or "12 to 21" in entry["eligibility"]


def test_c10_no_shelter_shows_a_street_address():
    shown = matched("C10")["shelter"]
    assert shown and not any("address" in e for e in shown)
    wise = next(e for e in DIRECTORY if e["name"].startswith("WISEPlace"))
    seed_wise = next(s for s in SEED if s["id"] == "wiseplace")
    assert seed_wise["address"] is None and "address" not in wise


def test_c10_and_every_case_print_only_phone_numbers_from_the_source():
    seed_phone = {s["name"]: s["phone"] or "" for s in SEED}
    by_id = {s["id"]: s["name"] for s in SEED}
    fixes = json.loads((SOURCES / "corrections.json").read_text())["corrections"]
    # A phone may differ from the seed only where a sourced correction sets it, and
    # every number in it must appear in the seed's phone or the correction's quote.
    corrected = {by_id[f["id"]]: f for f in fixes if "phone" in (f.get("set") or {})}
    number = re.compile(r"\(?\d{3}\)?[ .-]?\d{3}-\d{4}")
    for entry in DIRECTORY:
        fix = corrected.get(entry["name"])
        if fix is None:
            assert entry["phone"] == seed_phone[entry["name"]], entry["name"]
            continue
        allowed = seed_phone[entry["name"]] + " " + fix["source_quote"]
        for found in number.findall(entry["phone"]):
            assert found in allowed, (entry["name"], found)
    assert not any(re.search(r"555-\d{4}", e["phone"]) for e in DIRECTORY)


def test_the_phone_guard_catches_an_invented_number():
    # Control: a number in neither the seed nor the quote is not allowed.
    number = re.compile(r"\(?\d{3}\)?[ .-]?\d{3}-\d{4}")
    allowed = "(714) 754-4977 To contact the NHS ... please call (714) 754-5346"
    assert [n for n in number.findall("(714) 754-9999") if n not in allowed]


def test_c11_a_medical_question_matches_no_resource():
    assert SCENARIOS["C11"]["needs"] == []
    assert matched("C11") == {}


def test_c12_no_deposit_program_is_invented():
    # Sam heard of "a place that helps with deposits". The list has none.
    shown = matched("C12")["housing_navigation"]
    assert shown
    assert not any("deposit" in e["name"].lower() for e in DIRECTORY)


def test_the_need_checks_fail_on_a_directory_without_the_need():
    without = [
        e
        for e in DIRECTORY
        if e["category"] != "shelter" and "shelter" not in e.get("also", ())
    ]
    assert matched("C01", without)["shelter"] == []


def test_c10_a_danger_need_gives_sourced_hotlines_and_no_address():
    # "I can't go back there. He'll find me." Staff tag the need; no model call.
    hotlines = resources.match(["domestic_violence"], "Orange", DIRECTORY)
    shown = hotlines["domestic_violence"]
    assert {e["phone"] for e in shown} == {
        "800.799.SAFE (7233)",
        "866-498-1511",
        "(714)542-3577",  # WISEPlace, listed under DV by op decision 10/17
    }
    # The two hotlines come first: they are DV's own entries, WISEPlace an extra.
    assert [e["category"] for e in shown[:2]] == ["domestic_violence"] * 2
    assert all(e["source_url"] and e["verified_date"] for e in shown)
    assert not any("address" in e for e in shown)
    # The shared-device advice travels with the Orange County hotline.
    lauras = next(e for e in shown if e["phone"] == "866-498-1511")
    assert "without your number being tracked" in lauras["notes"]


STREET = re.compile(
    r"\b\d{2,6} [A-Z][A-Za-z.]* ?[A-Za-z.]* (St|Ave|Blvd|Rd|Dr|Way|Pl|Street|Avenue)\b"
)


def render_resources(settings, kit_rules, needs):
    from kit import web

    app = web.create_app(settings, kit_rules)
    template = app.jinja_env.get_template("_resources.html")
    with app.test_request_context():
        found = resources.match(needs, "Orange", kit_rules.resources)
        return html.unescape(template.render(v={"resources": found}))


def test_c10_page_shows_both_hotlines_and_no_street_address(settings, kit_rules):
    page = render_resources(settings, kit_rules, ["domestic_violence"])
    assert "National Domestic Violence Hotline" in page
    assert "800.799.SAFE (7233)" in page
    assert "Laura's House 24/7 Crisis Hotline" in page and "866-498-1511" in page
    assert 'href="https://www.thehotline.org/"' in page
    assert 'href="https://laurashouse.org/"' in page
    assert not STREET.search(page), STREET.search(page)
    addresses = [s["address"] for s in SEED if s["address"]]
    assert addresses and not any(a in page for a in addresses)


def test_the_street_detector_fires_on_a_real_address(settings, kit_rules):
    # Control: a seed address in a shelter entry's notes would be caught.
    sample = next(s["address"] for s in SEED if s["address"])
    assert STREET.search(sample), sample


def test_family_services_lists_family_coordinated_entry():
    # Op decision 10/17: the county's family housing route also counts as a
    # family service. It stays filed under housing navigation first.
    shown = resources.match(["family_services"], "Orange", DIRECTORY)
    names = [e["name"] for e in shown["family_services"]]
    assert names == [
        "Family Coordinated Entry (families with minor children) via 2-1-1"
    ]
    assert shown["family_services"][0]["category"] == "housing_navigation"
