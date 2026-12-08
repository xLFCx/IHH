"""Load the YAML rule files. Any problem raises RuleError naming the file."""

import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from kit import prompts as prompts_mod
from kit.schema import CONFIDENCE, FIELDS, NEED_TAGS, STAGES, TERMINAL

RESOURCE_KEYS = (
    "name",
    "category",
    "counties",
    "eligibility",
    "phone",
    "url",
    "hours",
    "how_to_access",
    "referral_required",
    "confidence",
    "verified_date",
    "source_url",
    "notes",
    "also",
)


class RuleError(Exception):
    pass


@dataclass(frozen=True)
class Rules:
    criteria: object  # kit.criteria.Criteria
    resources: list
    stages: dict
    prompts: list


class _Map(dict):
    line = None


class _Seq(list):
    line = None


class _Duplicate(Exception):
    def __init__(self, key, line):
        super().__init__(key)
        self.key, self.line = key, line


class _Loader(yaml.SafeLoader):
    """SafeLoader that remembers line numbers and refuses a repeated key.

    Plain YAML keeps the last of two equal keys, so a second `required: []` would
    silently empty a program's requirements."""


def _construct_map(loader, node):
    out = _Map()
    out.line = node.start_mark.line + 1
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=True)
        if isinstance(key, (list, dict)):
            raise _Duplicate(str(key), key_node.start_mark.line + 1)
        if key in out:
            raise _Duplicate(key, key_node.start_mark.line + 1)
        out[key] = loader.construct_object(value_node, deep=True)
    return out


def _construct_seq(loader, node):
    out = _Seq(loader.construct_sequence(node, deep=True))
    out.line = node.start_mark.line + 1
    return out


_Loader.add_constructor("tag:yaml.org,2002:map", _construct_map)
_Loader.add_constructor("tag:yaml.org,2002:seq", _construct_seq)


def _at(obj) -> str:
    line = getattr(obj, "line", None)
    return f" line {line}" if line else ""


def _load(path: Path) -> dict:
    if not path.exists():
        raise RuleError(f"{path.name}: file not found")
    try:
        data = yaml.load(path.read_text(), Loader=_Loader)  # noqa: S506 (SafeLoader subclass)
    except _Duplicate as exc:
        raise RuleError(
            f"{path.name} line {exc.line}: duplicate key {exc.key!r}"
        ) from exc
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" line {mark.line + 1}" if mark else ""
        raise RuleError(
            f"{path.name}{where}: {getattr(exc, 'problem', None) or exc}"
        ) from exc
    if not isinstance(data, dict):
        raise RuleError(
            f"{path.name}: expected a mapping at the top level,"
            f" found {type(data).__name__}"
        )
    return data


def _keys(obj: dict, allowed, fname: str, where: str = "") -> None:
    for key in obj:
        if key not in allowed:
            prefix = f"{where}: " if where else ""
            raise RuleError(
                f"{fname}{_at(obj)}: {prefix}unknown key {key!r};"
                f" allowed: {', '.join(allowed)}"
            )


def _list(
    data: dict, key: str, fname: str, allow_empty: bool = False, where: str = ""
) -> list:
    value = data.get(key)
    if not isinstance(value, list) or (not value and not allow_empty):
        kind = "a list" if allow_empty else "a non-empty list"
        prefix = f"{where}: " if where else ""
        raise RuleError(f"{fname}: {prefix}{key} must be {kind}")
    return value


def _resources(path: Path) -> list:
    fname = path.name
    data = _load(path)
    _keys(data, ("resources",), fname)
    resources = _list(data, "resources", fname)
    for index, entry in enumerate(resources):
        where = f"resources[{index}]"
        if not isinstance(entry, dict):
            raise RuleError(f"{fname}{_at(resources)}: {where} must be a mapping")
        at = _at(entry)
        _keys(entry, RESOURCE_KEYS, fname, where)
        if not isinstance(entry.get("name"), str) or not entry["name"]:
            raise RuleError(f"{fname}{at}: {where}: name must be text")
        if entry.get("category") not in NEED_TAGS:
            raise RuleError(
                f"{fname}{at}: {where}: unknown category {entry.get('category')!r}"
            )
        for county in _list(entry, "counties", fname, where=where):
            if county != "Any" and county not in FIELDS["county"]:
                raise RuleError(f"{fname}{at}: {where}: unknown county {county!r}")
        for key in (
            "eligibility",
            "phone",
            "url",
            "hours",
            "how_to_access",
            "verified_date",
            "source_url",
            "notes",
        ):
            entry[key] = str(entry.get(key) or "")
        # Both urls become links on the referral page, so only web links are allowed.
        for key in ("url", "source_url"):
            if entry[key] and not entry[key].startswith(("https://", "http://")):
                raise RuleError(
                    f"{fname}{at}: {where}: {key} must start with http:// or https://"
                )
        # Never invent a service fact: every entry says where it came from.
        if not entry["source_url"] or not entry["verified_date"]:
            raise RuleError(
                f"{fname}{at}: {where}: source_url and verified_date are required"
            )
        if entry.get("confidence") not in CONFIDENCE:
            raise RuleError(
                f"{fname}{at}: {where}: confidence must be one of"
                f" {', '.join(CONFIDENCE)}"
            )
        if entry.get("referral_required") not in (True, False, None):
            raise RuleError(
                f"{fname}{at}: {where}: referral_required must be true, false or empty"
            )
        # Extra needs this entry also serves, besides its category.
        also = entry.setdefault("also", [])
        if (
            not isinstance(also, list)
            or len(set(also)) != len(also)
            or any(tag not in NEED_TAGS or tag == entry["category"] for tag in also)
        ):
            raise RuleError(
                f"{fname}{at}: {where}: also must be a list of other known need tags"
            )
    return resources


def _stages(path: Path) -> dict:
    fname = path.name
    data = _load(path)
    _keys(
        data, ("thresholds_hours", "clock", "business_hours", "held_mail_hours"), fname
    )
    hours = data.get("thresholds_hours")
    if not isinstance(hours, dict):
        raise RuleError(f"{fname}: thresholds_hours must be a mapping")
    open_stages = [stage for stage in STAGES if stage not in TERMINAL]
    _keys(hours, open_stages, fname, "thresholds_hours")
    out = {}
    for stage in open_stages:
        value = hours.get(stage)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            raise RuleError(
                f"{fname}{_at(hours)}: thresholds_hours.{stage} must be a positive number"
            )
        out[stage] = float(value)
    from kit import clock  # which hours count: wall (default) or business

    try:
        held = data.get("held_mail_hours", clock.HELD_MAIL_HOURS)
        if isinstance(held, bool) or not isinstance(held, (int, float)) or held <= 0:
            raise RuleError(f"{fname}: held_mail_hours must be a positive number")
        return clock.Thresholds(out, clock.parse(data, fname), float(held))
    except clock.ClockError as exc:
        raise RuleError(str(exc)) from exc


PROMPT_KEYS = ("id", "title", "when", "prompt", "verify", "never")
_PROMPT_ID = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")


def _prompts(path: Path) -> list:
    """The staff prompt library. Every prompt must say what to check afterwards and
    what never to include, and may not ask for a fact that identifies the patient."""
    fname = path.name
    data = _load(path)
    _keys(data, ("prompts",), fname)
    entries = _list(data, "prompts", fname)
    seen = set()
    for index, entry in enumerate(entries):
        where = f"prompts[{index}]"
        if not isinstance(entry, dict):
            raise RuleError(f"{fname}{_at(entries)}: {where} must be a mapping")
        at = _at(entry)
        _keys(entry, PROMPT_KEYS, fname, where)
        pid = entry.get("id")
        if not isinstance(pid, str) or not _PROMPT_ID.match(pid):
            raise RuleError(
                f"{fname}{at}: {where}: id must be lowercase words joined by hyphens"
            )
        if pid in seen:
            raise RuleError(f"{fname}{at}: {where}: id {pid!r} is listed twice")
        seen.add(pid)
        for key in ("title", "when", "prompt"):
            if not isinstance(entry.get(key), str) or not entry[key].strip():
                raise RuleError(f"{fname}{at}: {where}: {key} must be text")
        for key in ("verify", "never"):
            items = _list(entry, key, fname, where=where)
            if not all(isinstance(item, str) and item.strip() for item in items):
                raise RuleError(f"{fname}{at}: {where}: {key} must be a list of text")
        for name in prompts_mod.placeholders(entry["prompt"]):
            if name in prompts_mod.IDENTIFIERS:
                raise RuleError(
                    f"{fname}{at}: {where}: {{{name}}} identifies the patient and is"
                    " never placed in a prompt"
                )
            if name not in FIELDS and name not in prompts_mod.COMPUTED:
                raise RuleError(f"{fname}{at}: {where}: unknown placeholder {{{name}}}")
    return entries


def load_rules(rules_dir: Path) -> Rules:
    from kit import criteria as criteria_mod  # it imports this module

    rules_dir = Path(rules_dir)
    return Rules(
        criteria=criteria_mod.load(rules_dir),
        resources=_resources(rules_dir / "resources.yaml"),
        stages=_stages(rules_dir / "stages.yaml"),
        prompts=_prompts(rules_dir / "prompts.yaml"),
    )
