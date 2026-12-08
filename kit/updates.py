"""Software updates and known security problems, checked by the app itself.

Self-contained on purpose: wherever the app runs, it can tell its admins which of
its packages have a newer release and which installed versions have a published
security advisory, with no outside monitoring system.

What it asks, and of whom (package names and versions only, never patient data):
- PyPI (https://pypi.org/pypi/<name>/json): the latest release of each pinned package;
- OSV.dev (https://api.osv.dev/v1/querybatch): advisories for every installed package
  and version, including the ones the pinned packages pull in.

It never installs or changes anything. Applying an update stays a person's job:
change requirements.txt, run the tests, deploy. The result is saved to
data/updates.json so pages read it without going to the network.

Run it on a schedule (see README, "Updates and security"):
    venv/bin/python -m tools.check_updates
"""

import json
import os
import re
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from importlib import metadata
from pathlib import Path

from kit import config, tracker

PYPI_URL = "https://pypi.org/pypi/{name}/json"
OSV_URL = "https://api.osv.dev/v1/querybatch"
ADVISORY_URL = "https://osv.dev/vulnerability/{id}"
TIMEOUT_SECONDS = 10
STALE_AFTER = timedelta(days=8)  # a weekly schedule plus a day of slack
FILE = "updates.json"
_PIN = re.compile(r"^([A-Za-z0-9_.\-]+)==([^\s;#]+)")


class CheckError(Exception):
    """The check could not finish. The message is shown to admins as is."""


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _newer(candidate: str, current: str) -> bool:
    try:
        from packaging.version import Version

        return Version(candidate) > Version(current)
    except Exception:  # packaging missing or a non-standard version string
        return candidate != current


def pinned(requirements: Path | None = None) -> dict[str, str]:
    """name -> pinned version, from the `name==version` lines of requirements.txt."""
    path = requirements or config.ROOT / "requirements.txt"
    out = {}
    for line in path.read_text().splitlines():
        found = _PIN.match(line.strip())
        if found:
            out[_norm(found.group(1))] = found.group(2)
    return out


def installed() -> dict[str, str]:
    """name -> version of everything installed in the app's environment."""
    out = {}
    for dist in metadata.distributions():
        name = dist.metadata.get("Name")
        if name:
            out[_norm(name)] = dist.version
    return out


def _get_json(url: str, body: dict | None = None, opener=None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", "User-Agent": "kit-update-check"},
        method="POST" if data is not None else "GET",
    )
    open_url = opener or urllib.request.urlopen
    with open_url(request, timeout=TIMEOUT_SECONDS) as reply:
        return json.loads(reply.read().decode())


def latest(name: str, opener=None) -> str | None:
    try:
        return _get_json(PYPI_URL.format(name=name), opener=opener)["info"]["version"]
    except (urllib.error.URLError, OSError, ValueError, KeyError):
        return None


def advisories(packages: dict[str, str], opener=None) -> dict[str, list[str]]:
    """name -> advisory ids for that exact installed version (empty when none)."""
    names = sorted(packages)
    queries = [
        {"package": {"name": n, "ecosystem": "PyPI"}, "version": packages[n]}
        for n in names
    ]
    try:
        reply = _get_json(OSV_URL, {"queries": queries}, opener=opener)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise CheckError(f"could not reach the advisory database ({exc})") from exc
    results = reply.get("results", [])
    if len(results) != len(names):
        raise CheckError("the advisory database gave an incomplete answer")
    return {
        n: sorted(v["id"] for v in (r.get("vulns") or []) if "id" in v)
        for n, r in zip(names, results)
    }


def check(requirements: Path | None = None, opener=None, now=None) -> dict:
    """One full check. Raises CheckError only when advisories cannot be read; a
    missing 'latest' for one package is recorded as unknown, not a failure."""
    now = now or tracker.utcnow()
    pins = pinned(requirements)
    have = installed()
    found = advisories(have, opener=opener)
    packages = []
    for name in sorted(have):
        direct = name in pins
        newest = latest(name, opener=opener) if direct else None
        current = pins.get(name, have[name])
        packages.append(
            {
                "name": name,
                "direct": direct,
                "pinned": pins.get(name),
                "installed": have[name],
                "latest": newest,
                "update": bool(newest and _newer(newest, current)),
                "advisories": found.get(name, []),
            }
        )
    missing = sorted(set(pins) - set(have))
    return {
        "checked_at": tracker.iso(now),
        "ok": True,
        "error": "",
        "packages": packages,
        "not_installed": missing,
    }


def save(report: dict, data_dir: Path) -> Path:
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    target = data_dir / FILE
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(report, indent=1))
    os.replace(tmp, target)  # readers never see half a file
    return target


def run(
    data_dir: Path, requirements: Path | None = None, opener=None, now=None
) -> dict:
    """Check and save. A failed check is saved too, so admins see that it failed
    (and when), instead of an old result that looks current."""
    now = now or tracker.utcnow()
    try:
        report = check(requirements, opener=opener, now=now)
    except CheckError as exc:
        previous = load(data_dir) or {}
        report = {
            "checked_at": tracker.iso(now),
            "ok": False,
            "error": str(exc),
            "packages": previous.get("packages", []),
            "not_installed": previous.get("not_installed", []),
            "last_good": previous.get("checked_at") if previous.get("ok") else "",
        }
    save(report, data_dir)
    return report


def load(data_dir: Path) -> dict | None:
    try:
        return json.loads((Path(data_dir) / FILE).read_text())
    except (OSError, ValueError):
        return None


def summary(report: dict | None, now: datetime) -> dict:
    """What the admin pages need: counts, staleness and the problem packages."""
    if not report:
        return {"ran": False, "stale": True}
    try:
        checked = datetime.fromisoformat(report["checked_at"])
    except (KeyError, ValueError):
        checked = None
    packages = report.get("packages", [])
    vulnerable = [p for p in packages if p.get("advisories")]
    updates = [p for p in packages if p.get("update")]
    return {
        "ran": True,
        "ok": report.get("ok", False),
        "error": report.get("error", ""),
        "checked_at": report.get("checked_at", ""),
        "stale": checked is None or now - checked > STALE_AFTER,
        "vulnerable": vulnerable,
        "updates": updates,
        "not_installed": report.get("not_installed", []),
        "advisory_url": ADVISORY_URL,
    }
