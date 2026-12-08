"""Load the sample packets with back-dated history so the board has something to show.

venv/bin/python -m tools.seed            # refuses if referrals already exist
venv/bin/python -m tools.seed --reset    # deletes data/kit.db and data/pdfs first
venv/bin/python -m tools.seed --refresh-samples  # update seeded samples in place;
                                                # nothing else is touched
"""

import argparse
import hashlib
import json
import shutil
from datetime import timedelta

from kit import config, db, pdftext, pipeline, tracker
from kit import rules as rules_mod

# slug -> (stage, hours after arrival, blocker)
MOVES = {
    "01-clean-orange": [("clinical_review", 1, ""), ("accepted", 3, "")],
    "03-scanned-orange": [("clinical_review", 2, "Waiting on nurse reviewer")],
    "05-decline-high-acuity": [("declined", 2, "Needs a higher level of care")],
    "06-family-orange": [
        ("clinical_review", 1, ""),
        ("accepted", 4, ""),
        ("placed", 20, ""),
    ],
}


def seed(settings, rules, now=None) -> list[int]:
    now = now or tracker.utcnow()
    conn = db.connect(settings.db_path)
    try:
        if conn.execute("SELECT COUNT(*) FROM referral").fetchone()[0]:
            raise SystemExit(
                "The database already has referrals. Run with --reset to start over."
            )
        index = json.loads((settings.fixtures_dir / "index.json").read_text())
        ids = []
        for position, slug in enumerate(sorted(index)):
            arrived = now - timedelta(hours=60 - position * 7)
            data = (settings.samples_dir / f"{slug}.pdf").read_bytes()
            rid, _ = pipeline.ingest_pdf(
                conn, settings, data, f"{slug}.pdf", "seed", now=arrived
            )
            pipeline.process(
                conn, settings, rules, rid, now=arrived + timedelta(minutes=2)
            )
            for stage, hours, blocker in MOVES.get(slug, []):
                with conn:
                    tracker.set_stage(
                        conn,
                        rid,
                        stage,
                        "seed",
                        blocker,
                        arrived + timedelta(hours=hours),
                    )
            ids.append(rid)
        return ids
    finally:
        conn.close()


def refresh_samples(settings, rules, now=None) -> dict:
    """Bring the seeded sample referrals up to date with samples/ and fixtures/,
    in place, on a database that also holds real work.

    Only referrals whose source is "seed" are touched: a changed sample PDF replaces
    that referral's stored PDF and sha (history kept), a missing sample is added with
    its usual history, and every seeded referral is read and graded again. No other
    row or table is written and the database file is never deleted or replaced."""
    if settings.extract_mode != "fixtures":
        raise SystemExit(
            "refresh-samples runs only with EXTRACT_MODE=fixtures: in live mode it"
            " would send every sample packet to the API"
        )
    now = now or tracker.utcnow()
    index = json.loads((settings.fixtures_dir / "index.json").read_text())
    conn = db.connect(settings.db_path)
    report: dict = {"replaced": [], "added": [], "regraded": 0}
    try:
        for position, slug in enumerate(sorted(index)):
            data = (settings.samples_dir / f"{slug}.pdf").read_bytes()
            sha = hashlib.sha256(data).hexdigest()
            row = conn.execute(
                "SELECT d.referral_id, d.sha256 FROM document d JOIN referral r"
                " ON r.id = d.referral_id WHERE r.source = 'seed' AND d.filename = ?",
                (f"{slug}.pdf",),
            ).fetchone()
            if row is None:
                arrived = now - timedelta(hours=60 - position * 7)
                rid, created = pipeline.ingest_pdf(
                    conn, settings, data, f"{slug}.pdf", "seed", now=arrived
                )
                if not created:
                    print(f"{slug}: this PDF is already referral {rid}, left alone")
                    continue
                pipeline.process(
                    conn, settings, rules, rid, now=arrived + timedelta(minutes=2)
                )
                for stage, hours, blocker in MOVES.get(slug, []):
                    with conn:
                        tracker.set_stage(
                            conn,
                            rid,
                            stage,
                            "seed",
                            blocker,
                            arrived + timedelta(hours=hours),
                        )
                report["added"].append(slug)
                continue
            rid = row["referral_id"]
            if row["sha256"] != sha:
                taken = conn.execute(
                    "SELECT referral_id FROM document WHERE sha256 = ?", (sha,)
                ).fetchone()
                if taken:
                    print(
                        f"{slug}: the new PDF is already referral {taken[0]}, left alone"
                    )
                    continue
                pages = pdftext.inspect(
                    data, settings.max_pdf_bytes, settings.max_pdf_pages
                )
                settings.pdf_dir.mkdir(parents=True, exist_ok=True)
                path = settings.pdf_dir / f"{sha}.pdf"
                path.write_bytes(data)
                with conn:
                    conn.execute(
                        "UPDATE document SET sha256 = ?, path = ?, pages = ?"
                        " WHERE referral_id = ?",
                        (sha, str(path), pages, rid),
                    )
                    conn.execute(
                        "UPDATE referral SET page_count = ? WHERE id = ?", (pages, rid)
                    )
                report["replaced"].append(slug)
            else:
                report["regraded"] += 1
            pipeline.process(conn, settings, rules, rid, now=now)
        return report
    finally:
        conn.close()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Seed the kit with the sample packets."
    )
    parser.add_argument(
        "--reset",
        action="store_true",
        help="delete the kit database and stored PDFs first",
    )
    parser.add_argument(
        "--refresh-samples",
        action="store_true",
        help="update the seeded sample referrals in place; touches nothing else",
    )
    args = parser.parse_args(argv)
    try:
        settings = config.load_settings()
    except config.ConfigError as exc:
        print(f"Cannot start: {exc}")
        return 2
    if args.refresh_samples:
        if args.reset:
            print("--refresh-samples and --reset cannot be combined")
            return 2
        report = refresh_samples(settings, rules_mod.load_rules(settings.rules_dir))
        print(
            f"replaced {report['replaced'] or 'none'}, added {report['added'] or 'none'},"
            f" re-graded {report['regraded']} unchanged sample(s) in {settings.db_path}"
        )
        return 0
    if args.reset:
        settings.db_path.unlink(missing_ok=True)
        shutil.rmtree(settings.pdf_dir, ignore_errors=True)
    ids = seed(settings, rules_mod.load_rules(settings.rules_dir))
    print(f"seeded {len(ids)} referrals into {settings.db_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
