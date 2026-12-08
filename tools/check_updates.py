"""Check the app's packages for newer releases and published security advisories.

venv/bin/python -m tools.check_updates

Writes data/updates.json, which /admin/status shows. Changes nothing else.
Exit status: 0 no advisories, 1 at least one installed package has an advisory,
2 the check could not run (no network, advisory database unreachable).
"""

import sys

from kit import config, updates


def main(argv=None) -> int:
    settings = config.load_settings()
    report = updates.run(settings.data_dir)
    if not report["ok"]:
        print(f"update check could not run: {report['error']}", file=sys.stderr)
        return 2
    vulnerable = [p for p in report["packages"] if p["advisories"]]
    newer = [p for p in report["packages"] if p["update"]]
    for p in vulnerable:
        print(f"ADVISORY {p['name']} {p['installed']}: {', '.join(p['advisories'])}")
    for p in newer:
        print(f"update   {p['name']} {p['pinned']} -> {p['latest']}")
    print(
        f"checked {len(report['packages'])} packages: {len(vulnerable)} with advisories,"
        f" {len(newer)} pinned packages have a newer release"
    )
    return 1 if vulnerable else 0


if __name__ == "__main__":
    sys.exit(main())
