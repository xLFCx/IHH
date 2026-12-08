import json
from datetime import datetime, timezone

import pytest

from kit import db, tracker
from tools import seed

NOW = datetime(2026, 10, 17, 9, 0, tzinfo=timezone.utc)


def test_seed_loads_all_packets_with_history(settings, kit_rules):
    ids = seed.seed(settings, kit_rules, NOW)
    assert len(ids) == 9
    conn = db.connect(settings.db_path)
    stages = dict(
        conn.execute(
            "SELECT d.filename, r.stage FROM referral r JOIN document d ON d.referral_id = r.id"
        ).fetchall()
    )
    assert stages == {
        "01-clean-orange.pdf": "accepted",
        "02-messy-la.pdf": "needs_info",
        "03-scanned-orange.pdf": "clinical_review",
        "04-missing-docs-riverside.pdf": "needs_info",
        "05-decline-high-acuity.pdf": "declined",
        "06-family-orange.pdf": "placed",
        "07-out-of-county.pdf": "needs_info",
        "08-injection-orange.pdf": "needs_info",
        "09-clinical-review-orange.pdf": "extracted",
    }
    assert (
        conn.execute("SELECT COUNT(*) FROM referral WHERE error != ''").fetchone()[0]
        == 0
    )
    # The seed's history is laid out in wall-clock hours; NOW is a Saturday, when the
    # shipped business clock (rules/stages.yaml, G7) counts nothing.
    from kit import clock

    wall = clock.Thresholds(dict(kit_rules.stages))
    board = {row["stage"]: row for row in tracker.board(conn, wall, NOW)}
    assert len(board["clinical_review"]["stalled"]) == 1
    assert len(board["needs_info"]["stalled"]) == 1
    latest = conn.execute("SELECT MAX(at) FROM stage_event").fetchone()[0]
    assert latest <= tracker.iso(NOW)
    conn.close()


def test_seed_refuses_to_run_twice(settings, kit_rules):
    seed.seed(settings, kit_rules, NOW)
    with pytest.raises(SystemExit, match="--reset"):
        seed.seed(settings, kit_rules, NOW)


def _snapshot(conn):
    """Every row the refresh must not touch: all other tables in full, plus the
    four referral tables' rows that do not belong to a seed referral."""
    seed_ids = {
        r[0] for r in conn.execute("SELECT id FROM referral WHERE source = 'seed'")
    }
    out = {}
    tables = [
        r[0]
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    ]
    # sqlite_sequence is SQLite's own AUTOINCREMENT counter: adding sample 09 moves
    # it by design, and it holds no data.
    for table in sorted(t for t in tables if t != "sqlite_sequence"):
        rows = [tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]  # noqa: S608
        if table == "referral":
            rows = [r for r in rows if r[0] not in seed_ids]
        elif table in ("document", "field", "stage_event"):
            cols = [c[1] for c in conn.execute(f"PRAGMA table_info({table})")]
            at = cols.index("referral_id")
            rows = [r for r in rows if r[at] not in seed_ids]
        out[table] = rows
    return out


def _old_fog_state(settings, kit_rules, sample):
    """Seed, then make it look like fog before 10/17: sample 01 under its old
    sha, no 09, plus mail, sender, sign-in, question and upload rows."""
    from kit import pipeline

    seed.seed(settings, kit_rules, NOW)
    conn = db.connect(settings.db_path)
    with conn:
        conn.execute(
            "UPDATE document SET sha256 = ? WHERE filename = '01-clean-orange.pdf'",
            ("0" * 64,),
        )
        rid = conn.execute(
            "SELECT referral_id FROM document WHERE filename = ?",
            ("09-clinical-review-orange.pdf",),
        ).fetchone()[0]
        for table in ("field", "stage_event", "document"):
            conn.execute(f"DELETE FROM {table} WHERE referral_id = ?", (rid,))  # noqa: S608
        conn.execute("DELETE FROM referral WHERE id = ?", (rid,))
        conn.execute(
            "INSERT INTO sender_domain VALUES ('hospital.example', 'approved', 'op', '2026-10-17T09:00:00Z')"
        )
        conn.execute(
            "INSERT INTO held_message (message_id, sender, domain, subject, attachments,"
            " verified, held_at) VALUES ('<m1@x>', 'a@hospital.example',"
            " 'hospital.example', 'Referral', '[]', 1, '2026-10-17T09:05:00Z')"
        )
        conn.execute("INSERT INTO rate_event VALUES ('signin', '2026-10-17T09:00:00Z')")
        conn.execute("CREATE TABLE account (login TEXT, hash TEXT)")
        conn.execute("INSERT INTO account VALUES ('coordinator', 'h')")
    upload, _ = pipeline.ingest_pdf(
        conn, settings, sample("02-messy-la")[:-6] + b"\n%%EOF\n", "real.pdf", "email"
    )
    with conn:
        conn.execute(
            "INSERT INTO question (referral_id, asked_by, asked_at, question, answer_json, mode)"
            " VALUES (?, 'op', '2026-10-17T09:10:00Z', 'Oxygen?', '{}', 'saved')",
            (upload,),
        )
    return conn


def test_refresh_samples_updates_only_seed_referrals(settings, kit_rules, sample):
    conn = _old_fog_state(settings, kit_rules, sample)
    before = _snapshot(conn)
    db_inode = settings.db_path.stat().st_ino
    report = seed.refresh_samples(settings, kit_rules, NOW)
    assert report == {
        "replaced": ["01-clean-orange"],
        "added": ["09-clinical-review-orange"],
        "regraded": 7,
    }
    assert _snapshot(conn) == before  # every non-seed row is identical
    assert (
        settings.db_path.stat().st_ino == db_inode
    )  # the database file was never replaced
    index = json.loads((settings.fixtures_dir / "index.json").read_text())
    rows = conn.execute(
        "SELECT d.filename, d.sha256, r.stage, r.extra_json FROM document d"
        " JOIN referral r ON r.id = d.referral_id WHERE r.source = 'seed'"
    ).fetchall()
    assert {f: s for f, s, _, _ in rows} == {f"{k}.pdf": v for k, v in index.items()}
    assert all("assessment" in json.loads(x) for _, _, _, x in rows)
    stages = {f: st for f, _, st, _ in rows}
    assert stages["01-clean-orange.pdf"] == "accepted"  # its history is kept
    assert stages["09-clinical-review-orange.pdf"] == "extracted"
    # Running it again changes nothing.
    again = seed.refresh_samples(settings, kit_rules, NOW)
    assert again == {"replaced": [], "added": [], "regraded": 9}
    conn.close()


def test_refresh_samples_refuses_live_mode(make_settings, kit_rules):
    live = make_settings(EXTRACT_MODE="live")
    with pytest.raises(SystemExit, match="fixtures"):
        seed.refresh_samples(live, kit_rules, NOW)
