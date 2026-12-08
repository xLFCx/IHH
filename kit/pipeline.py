"""Ingest a PDF, run it through the steps, and assemble what a page shows."""

import hashlib
import json
import logging
import re
from pathlib import Path

from kit import (
    assess,
    criteria,
    extract,
    limits,
    pdftext,
    quotes,
    rationale,
    reasons,
    resources,
)
from kit import documents as doc_files  # load_view has a local `documents`
from kit import needs as needs_mod
from kit import schema, tracker

log = logging.getLogger(__name__)


def _safe_name(filename: str) -> str:
    base = Path(filename or "").name or "packet.pdf"
    return re.sub(r"[^A-Za-z0-9._-]", "_", base)[:120]


def ingest_pdf(conn, settings, data, filename, source, sender="", subject="", now=None):
    """Store an acceptable PDF as a new referral. Returns (referral_id, created)."""
    pages = pdftext.inspect(data, settings.max_pdf_bytes, settings.max_pdf_pages)
    sha = hashlib.sha256(data).hexdigest()
    existing = conn.execute(
        "SELECT referral_id FROM document WHERE sha256 = ?", (sha,)
    ).fetchone()
    if existing:
        return existing["referral_id"], False
    settings.pdf_dir.mkdir(parents=True, exist_ok=True)
    path = settings.pdf_dir / f"{sha}.pdf"
    path.write_bytes(data)
    with conn:
        referral_id = tracker.create_referral(conn, source, sender, subject, now)
        conn.execute(
            "INSERT INTO document (referral_id, sha256, filename, path, pages)"
            " VALUES (?, ?, ?, ?, ?)",
            (referral_id, sha, _safe_name(filename), str(path), pages),
        )
        conn.execute(
            "UPDATE referral SET page_count = ? WHERE id = ?", (pages, referral_id)
        )
    log.info("referral %s: stored %s page PDF from %s", referral_id, pages, source)
    return referral_id, True


def process(conn, settings, rules, referral_id, client=None, now=None) -> bool:
    """Extract and store. All or nothing: a failure records only the error."""
    if not doc_files.for_referral(conn, referral_id):
        raise LookupError(f"no document for referral {referral_id}")

    def allow() -> bool:
        """One unit per request sent to the API, counted across all workers."""
        return limits.allow(conn, "live_request", settings.daily_live_limit, 86400)

    try:
        # Scanned packets get a text layer first, so quotes can be checked. A
        # referral with follow-up documents is read as one combined PDF.
        path, key = doc_files.reading_copy(conn, settings, referral_id)
        data = extract.extract(path, key, settings, client, allow)
        texts = pdftext.page_texts(path)
        verified = quotes.verify(data["fields"], texts)
        graded = assess.assess(
            path,
            key,
            settings,
            rules.criteria,
            data["page_count"],
            client,
            allow,
        )
        _check_citations(graded, texts, {r.id: r.text for r in rules.criteria.rules})
    except Exception as exc:
        # Anything at all must leave a visible error and a Retry button, never a
        # referral stuck in "received" with nothing to explain it.
        if isinstance(exc, schema.ExtractionError):
            message = str(exc)
        else:
            message = (
                "Unexpected problem reading this packet"
                f" ({type(exc).__name__}). Retry, or check the PDF."
            )
        with conn:
            conn.execute(
                "UPDATE referral SET error = ? WHERE id = ?", (message, referral_id)
            )
        log.warning(
            "referral %s: extraction failed (%s)", referral_id, type(exc).__name__
        )
        return False
    decision = criteria.decide(rules.criteria, graded["grades"])
    missing = criteria.missing_items(decision)
    summary = rationale.write(decision, settings, client, allow)
    extra = {key: data[key] for key in ("documents", "needs", "embedded_instructions")}
    extra["assessment"] = graded["grades"]
    extra["contradictions"] = graded["contradictions"]
    # What the stored summary was worded from, so a later rule change is noticed.
    extra["rationale_basis"] = rationale.template(decision)
    with conn:
        conn.execute("DELETE FROM field WHERE referral_id = ?", (referral_id,))
        conn.executemany(
            "INSERT INTO field (referral_id, name, value, page, quote, confidence, verified)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    referral_id,
                    f["name"],
                    f["value"],
                    f["page"],
                    f["quote"],
                    f["confidence"],
                    verified[f["name"]],
                )
                for f in data["fields"]
            ],
        )
        conn.execute(
            "UPDATE referral SET error = '', extra_json = ?, rationale = ? WHERE id = ?",
            (json.dumps(extra), summary, referral_id),
        )
        stage = conn.execute(
            "SELECT stage FROM referral WHERE id = ?", (referral_id,)
        ).fetchone()["stage"]
        if stage == "received":
            if missing:
                blocker = _blocker(missing)
                tracker.set_stage(
                    conn, referral_id, "needs_info", "system", blocker, now
                )
            else:
                tracker.set_stage(conn, referral_id, "extracted", "system", "", now)
    log.info("referral %s: extracted, %s item(s) missing", referral_id, len(missing))
    return True


def _check_citations(
    graded: dict, texts: list[str], rule_texts: dict | None = None
) -> None:
    """Mark each grade and contradiction quote found / not found / scanned page,
    then whether each failing grade's REASON is backed by the packet's text."""
    sides = [s for c in graded["contradictions"] for s in (c["first"], c["second"])]
    cited = [
        {
            "name": str(i),
            "value": item["quote"],
            "page": item["page"],
            "quote": item["quote"],
        }
        for i, item in enumerate(graded["grades"] + sides)
    ]
    result = quotes.verify(cited, texts)
    for i, item in enumerate(graded["grades"] + sides):
        item["verified"] = result[str(i)]
    reasons.attach(graded["grades"], texts, rule_texts or {})


def _blocker(missing: list) -> str:
    return "Missing: " + ", ".join(m.key for m in missing[:6]) if missing else ""


def recheck_all(conn, rules, now=None) -> list[int]:
    """Re-apply the current rules to referrals the system last placed.

    Reading a packet puts it in `extracted` or `needs_info` by the rules of that
    moment. When the rule files change, that automatic choice may no longer hold.
    A referral a person has moved since is left alone. No model call is made."""
    changed = []
    rows = conn.execute(
        "SELECT id, stage, blocker FROM referral"
        " WHERE stage IN ('extracted', 'needs_info') ORDER BY id"
    ).fetchall()
    for row in rows:
        last = conn.execute(
            "SELECT actor FROM stage_event WHERE referral_id = ?"
            " ORDER BY id DESC LIMIT 1",
            (row["id"],),
        ).fetchone()
        view = load_view(conn, rules, row["id"], now)
        if last is None or last["actor"] != "system" or not view["decision"]:
            continue
        blocker = _blocker(view["missing"])
        target = "needs_info" if view["missing"] else "extracted"
        with conn:
            if target != row["stage"]:
                tracker.set_stage(conn, row["id"], target, "system", blocker, now)
            elif blocker != row["blocker"]:
                conn.execute(
                    "UPDATE referral SET blocker = ? WHERE id = ?", (blocker, row["id"])
                )
            else:
                continue
        changed.append(row["id"])
    return changed


def load_view(conn, rules, referral_id, now=None) -> dict | None:
    referral = conn.execute(
        "SELECT * FROM referral WHERE id = ?", (referral_id,)
    ).fetchone()
    if referral is None:
        return None
    now = now or tracker.utcnow()
    from kit import stage_limits  # admin-set stall limits (G7)

    rules = stage_limits.apply(conn, rules)
    fields = [
        dict(row)
        for row in conn.execute(
            "SELECT * FROM field WHERE referral_id = ? ORDER BY rowid", (referral_id,)
        )
    ]
    extra = json.loads(referral["extra_json"])
    documents = extra.get("documents", [])
    needs = extra.get("needs", [])
    # Staff may set the need tags by hand; their newest set replaces the packet's.
    need_tags = needs_mod.effective(conn, referral_id, [n["tag"] for n in needs])
    values = {f["name"]: f["value"] for f in fields}
    processed = bool(fields)
    # A referral read before rule grading existed has no grades: show it as not
    # graded rather than as "every rule unknown".
    decision = (
        criteria.decide(rules.criteria, extra["assessment"])
        if processed and "assessment" in extra
        else None
    )
    missing = criteria.missing_items(decision) if decision else []
    # The stored summary describes the rules as they were when the packet was read.
    # If the rule files have changed since, show the plain summary of today's result.
    current = rationale.template(decision) if decision else ""
    stored = referral["rationale"]
    summary = stored if extra.get("rationale_basis") == current else current
    return {
        "referral": referral,
        "document": conn.execute(
            "SELECT * FROM document WHERE referral_id = ? ORDER BY id",
            (referral_id,),
        ).fetchone(),
        "files": doc_files.for_referral(conn, referral_id),
        "fields": fields,
        "processed": processed,
        "documents": documents,
        "needs": needs,
        "embedded": extra.get("embedded_instructions", []),
        "missing": missing,
        "decision": decision,
        "contradictions": extra.get("contradictions", []),
        "gaps": rules.criteria.gaps,
        "general_gaps": rules.criteria.general_gaps,
        "summary": summary,
        "need_tags": need_tags,
        "needs_set": needs_mod.latest(conn, referral_id),
        "resources": (
            resources.match(need_tags, values.get("county"), rules.resources)
            if processed
            else {}
        ),
        "hours": round(
            tracker.hours_in_stage(
                referral["stage_since"], now, getattr(rules.stages, "clock", None)
            ),
            1,
        ),
        "stalled": tracker.is_stalled(
            referral["stage"], referral["stage_since"], rules.stages, now
        ),
        "events": conn.execute(
            "SELECT * FROM stage_event WHERE referral_id = ? ORDER BY id",
            (referral_id,),
        ).fetchall(),
        "next_stages": schema.TRANSITIONS[referral["stage"]],
    }


def list_views(conn, rules, now=None) -> list[dict]:
    now = now or tracker.utcnow()
    out = []
    for row in conn.execute("SELECT id FROM referral ORDER BY id DESC").fetchall():
        view = load_view(conn, rules, row["id"], now)
        values = {f["name"]: f["value"] for f in view["fields"]}
        out.append(
            {
                "id": row["id"],
                "patient_name": values.get("patient_name"),
                "county": values.get("county"),
                "stage": view["referral"]["stage"],
                "hours": view["hours"],
                "stalled": view["stalled"],
                "missing_count": len(view["missing"]),
                "recommendation": view["decision"].recommendation
                if view["decision"]
                else None,
                "error": view["referral"]["error"],
                "source": view["referral"]["source"],
            }
        )
    return out
