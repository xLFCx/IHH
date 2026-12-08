"""Score the kit's recommendation against RCP's real decisions (eval/decisions.json).

Local only, never on a server. The packets are read where they lie and never copied;
every output goes to a folder outside the kit tree, because the traces quote the
packets and the kit tree is what gets deployed. The model sees only the PDF and the
rules: the decisions file is read after grading, to score.

    venv/bin/python -m tools.eval_decisions \\
        --packets <challenge>/packets --decisions <challenge>/eval/decisions.json \\
        [--only R01] [--reps 3] [--approve-harness]

Each run calls the real grading code (kit.assess + kit.criteria.decide) once per
packet per rep. Results follow the hillclimb layout: <out>/baseline/results.jsonl,
traces/<id>_rep<k>.json and errors.jsonl, resumable at the (packet, rep) key.
"""

import argparse
import concurrent.futures as cf
import hashlib
import json
import math
import os
import random
import re
import sqlite3
import sys
import threading
import time
from pathlib import Path

from kit import assess, config, criteria, extract, pdftext
from kit.schema import ExtractionError

# The eval folder lives outside the kit tree; name it with RCP_EVAL_DIR or the flags.
EVAL_DIR_ENV = "RCP_EVAL_DIR"
FLOW = Path(".claude") / "hillclimb" / "referral-decisions"
HARNESS_FILES = (
    Path(__file__),
    config.ROOT / "kit" / "assess.py",
    config.ROOT / "kit" / "criteria.py",
    config.ROOT / "kit" / "extract.py",
    config.ROOT / "rules" / "admission-criteria.json",
    config.ROOT / "rules" / "criteria_gaps.yaml",
)
RETRYABLE = ("rate_limit", "connection", "server_error")
MAX_ATTEMPTS = 3

METRICS = [
    {"id": "match", "label": "Matches RCP", "kind": "binary"},
    {"id": "wrong_way", "label": "Wrong way", "kind": "binary", "better": "lower"},
    {"id": "needs_info", "label": "Needs info", "kind": "binary", "better": "lower"},
]
PERF_FIELDS = [
    {"id": "cost_usd", "label": "Cost", "unit": "$"},
    {"id": "in_tokens", "label": "In tokens"},
    {"id": "out_tokens", "label": "Out tokens"},
    {"id": "latency_s", "label": "Latency", "unit": "s"},
]


def load_key(path: Path) -> str:
    if not path.exists():
        raise SystemExit(
            f"{path} not found: put ANTHROPIC_API_KEY=... in it, chmod 600"
        )
    if path.stat().st_mode & 0o077:
        raise SystemExit(f"{path} is readable by other users: chmod 600 {path}")
    key = config.load_env_file(path).get("ANTHROPIC_API_KEY", "")
    if not key:
        raise SystemExit(f"{path} has no ANTHROPIC_API_KEY line")
    return key


def oracle_grading(decision: str) -> str:
    """A grading that must produce `decision`: the harness self-test, never a result."""
    crit = criteria.load(config.ROOT / "rules")
    grades = [
        {
            "rule_id": r.id,
            "status": "not_applicable"
            if r.kind in ("eligible", "ask", "note")
            else "pass",
            "page": None,
            "quote": None,
            "reason": "",
        }
        for r in crit.rules
    ]
    if decision == "deny":
        next(g for g in grades if g["rule_id"] == "CARD-6")["status"] = "fail"
    return json.dumps({"grades": grades, "contradictions": []})


def classify(message: str) -> str:
    if message.startswith("Rate limited"):
        return "rate_limit"
    if message.startswith("Could not reach"):
        return "connection"
    if message.startswith("The API returned an error (5"):
        return "server_error"
    if "declined" in message:
        return "refusal"
    if "too much output" in message:
        return "truncated"
    if message.startswith("The API returned an error") or "key was rejected" in message:
        return "api_error"
    return "invalid_output"


class _Recording:
    """Wraps the real client so the runner can read model, usage and stop reason of
    the response the grading code received, without changing that code."""

    def __init__(self, client):
        self.last = None
        outer = self

        class _Manager:
            def __init__(self, inner):
                self.inner = inner

            def __enter__(self):
                self.stream = self.inner.__enter__()
                return self

            def __exit__(self, *exc):
                return self.inner.__exit__(*exc)

            def get_final_message(self):
                outer.last = self.stream.get_final_message()
                return outer.last

        class _Messages:
            def stream(self, **kwargs):
                return _Manager(client.beta.messages.stream(**kwargs))

        class _Beta:
            messages = _Messages()

        self.beta = _Beta()


def _usage(response) -> dict:
    u = getattr(response, "usage", None)
    keys = (
        "input_tokens",
        "output_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
    )
    return {k: int(getattr(u, k, 0) or 0) for k in keys} if u else {}


def _harness_sha() -> str:
    h = hashlib.sha256()
    for path in HARNESS_FILES:
        h.update(path.name.encode() + b"\0" + path.read_bytes())
    return h.hexdigest()


def _gate(out: Path, approve: bool) -> None:
    marker = out / "_harness.sha"
    sha = _harness_sha()
    if approve:
        out.mkdir(parents=True, exist_ok=True)
        marker.write_text(sha + "\n")
        return
    if not marker.exists() or marker.read_text().strip() != sha:
        print(
            "The grading code, rules or this runner changed since the eval was last"
            " approved (or it never was). Re-run with --approve-harness once you have"
            " checked the change.",
            file=sys.stderr,
        )
        raise SystemExit(2)


def _done(path: Path) -> set:
    if not path.exists():
        return set()
    return {
        (r["prompt_id"], r["rep"])
        for r in map(json.loads, path.read_text().splitlines())
    }


def run(
    packets: Path,
    decisions: Path,
    out: Path,
    reps: int,
    workers: int,
    client_factory,
    approve_harness: bool,
    only: tuple = (),
    model: str = "",
    timeout_s: float = 900.0,
) -> dict:
    out = Path(out).resolve()
    if out == config.ROOT or config.ROOT in out.parents:
        raise SystemExit(
            "Write eval output outside the kit tree: the traces quote real packets"
        )
    labels = {
        p["packet_id"]: p["decision"]
        for p in json.loads(Path(decisions).read_text())["packets"]
    }
    ids = sorted(i for i in labels if not only or i in only)
    missing = [i for i in ids if not (Path(packets) / f"{i}.pdf").exists()]
    if missing:
        raise SystemExit(f"Packets not found in {packets}: {', '.join(missing)}")
    _gate(out, approve_harness)

    base = out / "baseline"
    (base / "traces").mkdir(parents=True, exist_ok=True)
    (out / "_state.json").write_text(
        json.dumps({"metrics": METRICS, "perf_fields": PERF_FIELDS}, indent=2) + "\n"
    )
    settings = config.load_settings(
        {
            "EXTRACT_MODE": "live",
            "EXTRACT_MODEL": model or "claude-opus-5-5",
            "KIT_DATA_DIR": str(out / ".kitdata"),
        }
    )
    crit = criteria.load(config.ROOT / "rules")
    system = assess.system_prompt(crit)
    results, errors = base / "results.jsonl", base / "errors.jsonl"
    done = _done(results)
    lock = threading.Lock()

    def write(path: Path, row: dict) -> None:
        with lock, path.open("a") as fh:
            fh.write(json.dumps(row) + "\n")

    def attempt(pid: str, pdf: Path, pages: int):
        recorder = _Recording(client_factory())
        start = time.monotonic()
        with cf.ThreadPoolExecutor(1) as one:
            future = one.submit(
                assess.assess, pdf, "eval", settings, crit, pages, recorder
            )
            try:
                graded = future.result(timeout=timeout_s)
            except cf.TimeoutError:
                return (
                    None,
                    "timeout",
                    f"no answer within {timeout_s:.0f} s",
                    recorder.last,
                    0.0,
                )
            except ExtractionError as exc:
                return None, classify(str(exc)), str(exc), recorder.last, 0.0
        return graded, None, "", recorder.last, time.monotonic() - start

    def one_case(pid: str, rep: int) -> None:
        pdf = Path(packets) / f"{pid}.pdf"
        pages = pdftext.inspect(
            pdf.read_bytes(), settings.max_pdf_bytes, settings.max_pdf_pages
        )
        for n in range(1, MAX_ATTEMPTS + 1):
            graded, failure, message, response, latency = attempt(pid, pdf, pages)
            if failure is None:
                break
            write(
                errors,
                {
                    "prompt_id": pid,
                    "rep": rep,
                    "attempt": n,
                    "failure_class": failure,
                    "message": message,
                    "model": getattr(response, "model", None),
                    "usage": _usage(response),
                },
            )
            if failure not in RETRYABLE:
                return
            time.sleep(min(60, 2**n + random.uniform(0, 2)))
        else:
            return
        decision = criteria.decide(crit, graded["grades"])
        expected, got = labels[pid], decision.recommendation
        grade = {
            "match": int(got == expected),
            "wrong_way": int({got, expected} == {"approve", "deny"}),
            "needs_info": int(got == "needs_info"),
        }
        trace = [
            {"role": "system", "content": system},
            {
                "role": "user",
                "content": f"[{pid}.pdf, {pages} pages, sent as a PDF document; not stored here]\n"
                "Grade this packet against every rule.",
            },
            {"role": "assistant", "content": json.dumps(graded, indent=2)},
        ]
        (base / "traces" / f"{pid}_rep{rep}.json").write_text(
            json.dumps(trace, indent=1)
        )
        write(
            results,
            {
                "prompt_id": pid,
                "rep": rep,
                "prompt": f"{pid}.pdf ({pages} pages)",
                "tags": [f"RCP {expected}", f"tool {got.replace('_', ' ')}"],
                "status": "ok",
                "stop_reason": response.stop_reason,
                "model": response.model,
                "usage": _usage(response),
                "latency_s": round(latency, 1),
                "attempts": n,
                "grade": grade,
                "meta": {
                    "expected": expected,
                    "recommendation": got,
                    "deciding": [x.rule.id for x in decision.deciding],
                    "review": [x.rule.id for x in decision.review],
                    "unknown": [x.rule.id for x in decision.unknown],
                    "pending": [x.rule.id for x in decision.pending],
                    "missing_docs": [x.rule.id for x in decision.missing_docs],
                    "served_by_requested_model": response.model.startswith(
                        settings.extract_model
                    ),
                },
            },
        )

    todo = [(pid, rep) for pid in ids for rep in range(reps) if (pid, rep) not in done]
    with cf.ThreadPoolExecutor(max(1, workers)) as pool:
        for future in cf.as_completed(
            [pool.submit(one_case, pid, rep) for pid, rep in todo]
        ):
            future.result()
    return summarize(base, ids)


def _wilson(k: int, n: int) -> tuple[float, float]:
    if n == 0:
        return 0.0, 0.0
    z, p = 1.96, k / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return max(0.0, centre - half), min(1.0, centre + half)


def summarize(base: Path, ids: list) -> dict:
    path = base / "results.jsonl"
    got = (
        [
            r
            for r in map(json.loads, path.read_text().splitlines())
            if r["prompt_id"] in ids
        ]
        if path.exists()
        else []
    )
    n = len(got)
    match = sum(r["grade"]["match"] for r in got)
    wrong = sum(r["grade"]["wrong_way"] for r in got)
    info = sum(r["grade"]["needs_info"] for r in got)
    lo, hi = _wilson(match, n)
    print(f"{n} graded runs over {len(ids)} packets")
    if n:
        print(f"matches RCP: {match}/{n} = {match / n:.0%} (95% CI {lo:.0%}-{hi:.0%})")
        print(
            f"wrong way:   {wrong}/{n}   (approve on an RCP deny, or deny on an RCP approve)"
        )
        print(f"needs info:  {info}/{n} = {info / n:.0%}")
    table: dict = {}
    for r in got:
        table.setdefault(r["prompt_id"], []).append(r["meta"]["recommendation"])
    for pid in sorted(table):
        recs = table[pid]
        expected = next(r["meta"]["expected"] for r in got if r["prompt_id"] == pid)
        steady = "steady" if len(set(recs)) == 1 else "CHANGES between runs"
        print(f"  {pid}  RCP {expected:7}  tool {', '.join(recs)}  ({steady})")
    return {
        "n": n,
        "match": match / n if n else 0.0,
        "wrong_way": wrong,
        "needs_info": info / n if n else 0.0,
    }


_PACKET = re.compile(r"^(R\d{2})\.pdf$")


def export_from_db(db_path: Path) -> list[dict]:
    """Read production gradings out of a kit.db, read-only, for scoring elsewhere.

    Carries only the packet id and each rule's status: no quote, reason or page
    text leaves the host the packets live on."""
    uri = f"file:{Path(db_path).resolve()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        found = conn.execute(
            "SELECT d.filename, r.id, r.extra_json FROM document d"
            " JOIN referral r ON r.id = d.referral_id ORDER BY d.filename, r.id"
        ).fetchall()
    finally:
        conn.close()
    out = []
    for row in found:
        match = _PACKET.match(row["filename"])
        if not match:
            continue
        assessment = json.loads(row["extra_json"] or "{}").get("assessment")
        out.append(
            {
                "packet_id": match.group(1),
                "referral_id": row["id"],
                "graded": assessment is not None,
                "grades": [
                    {"rule_id": g["rule_id"], "status": g["status"]}
                    for g in assessment or []
                ],
            }
        )
    return out


def score_export(rows: list[dict], decisions: Path, out: Path) -> dict:
    """Score an export against RCP's decisions: one row per graded packet, rep 0.
    Re-scoring replaces the rows. A packet read twice in production counts once
    (the latest referral)."""
    out = Path(out).resolve()
    if out == config.ROOT or config.ROOT in out.parents:
        raise SystemExit("Write eval output outside the kit tree")
    labels = {
        p["packet_id"]: p["decision"]
        for p in json.loads(Path(decisions).read_text())["packets"]
    }
    crit = criteria.load(config.ROOT / "rules")
    latest = {}
    for row in rows:
        if row["graded"] and row["packet_id"] in labels:
            latest[row["packet_id"]] = row
    for row in rows:
        if not row["graded"]:
            print(f"  {row['packet_id']}: referral {row['referral_id']} not graded yet")
    base = out / "baseline"
    base.mkdir(parents=True, exist_ok=True)
    (out / "_state.json").write_text(
        json.dumps({"metrics": METRICS, "perf_fields": []}, indent=2) + "\n"
    )
    lines = []
    for pid in sorted(latest):
        decision = criteria.decide(crit, latest[pid]["grades"])
        expected, got = labels[pid], decision.recommendation
        lines.append(
            {
                "prompt_id": pid,
                "rep": 0,
                "prompt": f"{pid}.pdf (graded in production)",
                "tags": [f"RCP {expected}", f"tool {got.replace('_', ' ')}"],
                "status": "ok",
                "model": "production (fog)",
                "grade": {
                    "match": int(got == expected),
                    "wrong_way": int({got, expected} == {"approve", "deny"}),
                    "needs_info": int(got == "needs_info"),
                },
                "meta": {
                    "source": "export",
                    "referral_id": latest[pid]["referral_id"],
                    "expected": expected,
                    "recommendation": got,
                    "deciding": [x.rule.id for x in decision.deciding],
                    "review": [x.rule.id for x in decision.review],
                    "unknown": [x.rule.id for x in decision.unknown],
                    "pending": [x.rule.id for x in decision.pending],
                    "missing_docs": [x.rule.id for x in decision.missing_docs],
                },
            }
        )
    (base / "results.jsonl").write_text("".join(json.dumps(r) + "\n" for r in lines))
    return summarize(base, sorted(labels))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--packets", type=Path, help="grade these PDFs (paid API calls)")
    mode.add_argument(
        "--export-db",
        type=Path,
        help="print production gradings from this kit.db (read-only, statuses only)",
    )
    mode.add_argument("--score", type=Path, help="score an --export-db output file")
    ap.add_argument("--decisions", type=Path)
    ap.add_argument("--out", type=Path, help=f"default: ${EVAL_DIR_ENV}/{FLOW}")
    ap.add_argument("--key-file", type=Path, help=f"default: ${EVAL_DIR_ENV}/eval.env")
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--only", default="", help="comma-separated packet ids, e.g. R01")
    ap.add_argument("--model", default="")
    ap.add_argument("--timeout-s", type=float, default=900.0)
    ap.add_argument("--approve-harness", action="store_true")
    args = ap.parse_args(argv)
    if args.export_db:
        print(json.dumps(export_from_db(args.export_db), indent=1))
        return 0
    if not args.decisions:
        raise SystemExit("--decisions is required to score or run")
    root = os.environ.get(EVAL_DIR_ENV, "")
    if not args.out and not root:
        raise SystemExit(f"Set {EVAL_DIR_ENV} to the eval folder, or pass --out")
    args.out = args.out or Path(root) / FLOW
    if args.score:
        score_export(json.loads(args.score.read_text()), args.decisions, args.out)
        return 0
    if not args.key_file and not root:
        raise SystemExit(f"Set {EVAL_DIR_ENV} to the eval folder, or pass --key-file")
    args.key_file = args.key_file or Path(root) / "eval.env"
    key = load_key(args.key_file)
    settings = config.load_settings({"EXTRACT_MODE": "live", "ANTHROPIC_API_KEY": key})
    run(
        packets=args.packets,
        decisions=args.decisions,
        out=args.out,
        reps=args.reps,
        workers=args.workers,
        client_factory=lambda: extract.make_client(settings),
        approve_harness=args.approve_harness,
        only=tuple(x.strip() for x in args.only.split(",") if x.strip()),
        model=args.model,
        timeout_s=args.timeout_s,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
