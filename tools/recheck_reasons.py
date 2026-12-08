"""Add the reason check (kit.reasons) to referrals graded before it existed.

No API calls: it re-reads each packet's stored OCR text layer and the stored grades.
A DRY RUN unless APPLY=1 is set in the environment:

venv/bin/python -m tools.recheck_reasons            # report only, writes nothing
APPLY=1 venv/bin/python -m tools.recheck_reasons    # write

Touches only referrals whose document has an OCR text layer (*.ocr.pdf), and in
those only the reason_check / unsupported keys of each stored grade. The report
names rule IDs and counts, never packet text."""

import argparse
import copy
import json
import os
import sys
from pathlib import Path

from kit import config, db, pdftext, reasons
from kit import rules as rules_mod

FIELDS = ("reason_check", "unsupported")


def run(conn, rules, apply: bool, out=sys.stdout) -> list[dict]:
    rule_texts = {r.id: r.text for r in rules.criteria.rules}
    rows = conn.execute(
        "SELECT r.id, r.extra_json, d.path FROM referral r"
        " JOIN document d ON d.referral_id = r.id"
        " WHERE d.path LIKE '%.ocr.pdf' ORDER BY r.id"
    ).fetchall()
    print(
        ("APPLY" if apply else "DRY RUN") + f": {len(rows)} OCR'd referral(s)", file=out
    )
    results = []
    for rid, extra_json, path in rows:
        extra = json.loads(extra_json or "{}")
        grades = extra.get("assessment")
        if not isinstance(grades, list) or not Path(path).exists():
            continue
        fresh = copy.deepcopy(grades)
        reasons.attach(fresh, pdftext.page_texts(Path(path)), rule_texts)
        changed = sum(
            1
            for old, new in zip(grades, fresh)
            if any(old.get(f) != new.get(f) for f in FIELDS)
        )
        flagged = [
            g.get("rule_id") for g in fresh if g["reason_check"] == "unsupported"
        ]
        results.append({"id": rid, "changed": changed, "flagged": flagged})
        print(
            f"  referral {rid}: {changed} grade(s) change; unsupported: {flagged or '-'}",
            file=out,
        )
        if apply and changed:
            for old, new in zip(grades, fresh):
                for f in FIELDS:
                    old[f] = new[f]
            with conn:
                conn.execute(
                    "UPDATE referral SET extra_json = ? WHERE id = ?",
                    (json.dumps(extra), rid),
                )
    if not apply:
        print("Nothing written. Re-run with APPLY=1 to write.", file=out)
    return results


def main(argv=None, env=None) -> int:
    argparse.ArgumentParser(description=__doc__.splitlines()[0]).parse_args(argv)
    env = os.environ if env is None else env
    settings = config.load_settings()
    rules = rules_mod.load_rules(settings.rules_dir)
    conn = db.connect(settings.db_path)
    try:
        run(conn, rules, apply=env.get("APPLY") == "1", out=sys.stdout)
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
