"""The decisions eval runs offline here: every model reply is canned."""

import json
from types import SimpleNamespace

import pytest

from kit import config
from tools import eval_decisions as ev
from tests.helpers import reply


@pytest.fixture
def setup(tmp_path, sample):
    packets = tmp_path / "packets"
    packets.mkdir()
    # Synthetic stand-ins for R01-R03; the real packets never enter the test suite.
    for name, slug in (
        ("R01", "01-clean-orange"),
        ("R02", "05-decline-high-acuity"),
        ("R03", "02-messy-la"),
    ):
        (packets / f"{name}.pdf").write_bytes(sample(slug))
    decisions = tmp_path / "decisions.json"
    decisions.write_text(
        json.dumps(
            {
                "packets": [
                    {"packet_id": "R01", "pages": 11, "decision": "approve"},
                    {"packet_id": "R02", "pages": 8, "decision": "deny"},
                    {"packet_id": "R03", "pages": 6, "decision": "approve"},
                ]
            }
        )
    )
    out = tmp_path / "eval"
    return packets, decisions, out


@pytest.fixture
def sample():
    def read(slug):
        return (config.ROOT / "samples" / f"{slug}.pdf").read_bytes()

    return read


class Recorder:
    """Stands in for anthropic.Anthropic: canned grading per packet, by order."""

    def __init__(self, gradings, model="claude-opus-5-5"):
        self.gradings = gradings
        self.model = model
        self.calls = []
        outer = self

        class _Stream:
            def __init__(self, response):
                self.response = response

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def get_final_message(self):
                return self.response

        class _Messages:
            def stream(self, **kwargs):
                outer.calls.append(kwargs)
                text = outer.gradings[len(outer.calls) - 1]
                if isinstance(text, Exception):
                    raise text
                r = reply(text)
                r.model = outer.model
                r.usage = SimpleNamespace(
                    input_tokens=1000,
                    output_tokens=200,
                    cache_read_input_tokens=0,
                    cache_creation_input_tokens=0,
                )
                return _Stream(r)

        self.beta = SimpleNamespace(messages=_Messages())


def grading(**statuses):
    return json.dumps(
        {
            "grades": [
                {
                    "rule_id": rid,
                    "status": st,
                    "page": None,
                    "quote": None,
                    "reason": "",
                }
                for rid, st in statuses.items()
            ],
            "contradictions": [],
        }
    )


def run(setup, client, **kw):
    packets, decisions, out = setup
    args = dict(packets=packets, decisions=decisions, out=out, reps=1, workers=1)
    args.update(kw)
    return ev.run(client_factory=lambda: client, approve_harness=True, **args)


def rows(out):
    path = out / "baseline" / "results.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_null_grading_scores_zero_and_is_all_needs_info(setup):
    client = Recorder([grading()] * 3)
    summary = run(setup, client)
    got = rows(setup[2])
    assert [r["prompt_id"] for r in sorted(got, key=lambda r: r["prompt_id"])] == [
        "R01",
        "R02",
        "R03",
    ]
    assert {r["meta"]["recommendation"] for r in got} == {"needs_info"}
    assert {r["grade"]["match"] for r in got} == {0}
    assert summary["match"] == 0 and summary["wrong_way"] == 0


def test_oracle_grading_scores_full_marks(setup):
    # Approve for RCP approves, a failed exclusion for RCP denies.
    approve = ev.oracle_grading("approve")
    deny = ev.oracle_grading("deny")
    client = Recorder([approve, deny, approve])
    summary = run(setup, client)
    assert summary["match"] == 1.0 and summary["wrong_way"] == 0
    for r in rows(setup[2]):
        assert r["grade"] == {"match": 1, "wrong_way": 0, "needs_info": 0}
        assert r["model"] == "claude-opus-5-5" and r["usage"]["input_tokens"] == 1000
        assert r["status"] == "ok" and r["stop_reason"] == "end_turn"


def test_wrong_way_is_counted(setup):
    client = Recorder(
        [ev.oracle_grading("deny"), ev.oracle_grading("approve"), grading()]
    )
    summary = run(setup, client)
    assert summary["wrong_way"] == 2 and summary["match"] == 0


def test_the_model_never_sees_the_decision(setup):
    client = Recorder([grading()] * 3)
    run(setup, client)
    sent = json.dumps(
        [c["messages"] for c in client.calls] + [c["system"] for c in client.calls]
    )
    assert "decisions.json" not in sent and "decision" + '\\": ' not in sent
    assert all(
        c["messages"][0]["content"][0]["type"] == "document" for c in client.calls
    )


def test_resume_skips_finished_cases_and_errors_go_to_the_sidecar(setup):
    from kit.schema import ExtractionError

    client = Recorder(
        [grading(), ExtractionError("The API returned an error (400)"), grading()]
    )
    run(setup, client)
    assert len(rows(setup[2])) == 2
    errors = (setup[2] / "baseline" / "errors.jsonl").read_text().splitlines()
    assert len(errors) == 1 and json.loads(errors[0])["failure_class"] == "api_error"
    again = Recorder([grading()])
    run(setup, again)
    assert len(again.calls) == 1  # only the failed case was re-run
    assert len(rows(setup[2])) == 3


def test_reps_are_separate_rows(setup):
    client = Recorder([grading()] * 6)
    run(setup, client, reps=2)
    keys = sorted((r["prompt_id"], r["rep"]) for r in rows(setup[2]))
    assert keys == [
        ("R01", 0),
        ("R01", 1),
        ("R02", 0),
        ("R02", 1),
        ("R03", 0),
        ("R03", 1),
    ]
    assert (setup[2] / "baseline" / "traces" / "R02_rep1.json").exists()


def test_output_inside_the_kit_tree_is_refused(setup):
    packets, decisions, _ = setup
    with pytest.raises(SystemExit, match="outside the kit"):
        ev.run(
            packets=packets,
            decisions=decisions,
            out=config.ROOT / "evalout",
            reps=1,
            workers=1,
            client_factory=lambda: None,
            approve_harness=True,
        )


def test_harness_gate_refuses_until_approved(setup):
    packets, decisions, out = setup
    with pytest.raises(SystemExit) as exc:
        ev.run(
            packets=packets,
            decisions=decisions,
            out=out,
            reps=1,
            workers=1,
            client_factory=lambda: Recorder([grading()] * 3),
            approve_harness=False,
        )
    assert exc.value.code == 2


def test_key_file_must_be_private(tmp_path):
    key = tmp_path / "eval.env"
    key.write_text("ANTHROPIC_API_KEY=sk-test\n")
    key.chmod(0o644)
    with pytest.raises(SystemExit, match="600"):
        ev.load_key(key)
    key.chmod(0o600)
    assert ev.load_key(key) == "sk-test"


def _fog_like_db(settings, sample):
    """A kit.db where three mailed packets were read in production: synthetic
    samples saved under the real packets' names, plus one non-packet referral."""
    from kit import db, pipeline, rules

    kit_rules = rules.load_rules(config.ROOT / "rules")
    conn = db.connect(settings.db_path)
    for name, slug in (
        ("R01.pdf", "01-clean-orange"),
        ("R02.pdf", "05-decline-high-acuity"),
        ("R03.pdf", "02-messy-la"),
        ("other.pdf", "06-family-orange"),
    ):
        rid, _ = pipeline.ingest_pdf(conn, settings, sample(slug), name, "email")
        pipeline.process(conn, settings, kit_rules, rid)
    conn.close()
    return settings.db_path


def test_export_carries_no_packet_text(settings, sample):
    path = _fog_like_db(settings, sample)
    before = path.read_bytes()
    rows = ev.export_from_db(path)
    assert path.read_bytes() == before  # opened read-only
    assert [r["packet_id"] for r in rows] == ["R01", "R02", "R03"]
    text = json.dumps(rows)
    assert "quote" not in text and "reason" not in text and "Marisol" not in text
    assert set(rows[0]["grades"][0]) == {"rule_id", "status"}


def test_scoring_an_export_matches_production(setup, settings, sample):
    _, decisions, out = setup
    rows = ev.export_from_db(_fog_like_db(settings, sample))
    summary = ev.score_export(rows, decisions, out)
    got = {
        r["prompt_id"]: r
        for r in map(
            json.loads, (out / "baseline" / "results.jsonl").read_text().splitlines()
        )
    }
    # 01 approves (RCP label approve), 05 denies (label deny), 02 needs info (label approve).
    assert {k: v["meta"]["recommendation"] for k, v in got.items()} == {
        "R01": "approve",
        "R02": "deny",
        "R03": "needs_info",
    }
    assert summary["match"] == 2 / 3 and summary["wrong_way"] == 0
    assert (
        got["R01"]["model"] == "production (fog)"
        and got["R01"]["meta"]["source"] == "export"
    )
    # Scoring again replaces the rows rather than adding duplicates.
    ev.score_export(rows, decisions, out)
    assert len((out / "baseline" / "results.jsonl").read_text().splitlines()) == 3


def test_export_of_a_packet_not_yet_graded_is_reported_not_scored(
    settings, sample, setup
):
    from kit import db, pipeline

    conn = db.connect(settings.db_path)
    pipeline.ingest_pdf(conn, settings, sample("01-clean-orange"), "R01.pdf", "email")
    conn.close()
    rows = ev.export_from_db(settings.db_path)
    assert rows == [
        {"packet_id": "R01", "referral_id": 1, "graded": False, "grades": []}
    ]
    summary = ev.score_export(rows, setup[1], setup[2])
    assert summary["n"] == 0
