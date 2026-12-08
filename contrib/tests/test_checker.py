import subprocess
from pathlib import Path

import pytest

from contrib import checker, store


@pytest.fixture
def waiting(src, root):
    base = store.publish_base(src, root)
    files = [
        {"path": "kit/web.py", "content": "PAGE = 2\n"},
        {"path": "kit/static/new.css", "content": "p{}\n"},
        {"path": "kit/auth.py", "deleted": True},
    ]
    meta = store.create_patch(
        root, "Ana", "lead", base, "T", "d", files, "received", []
    )
    return root, meta["id"]


class Recorder:
    def __init__(self, results):
        self.results, self.seen = list(results), []

    def __call__(self, argv, cwd):
        self.seen.append((argv, cwd, (cwd / "kit" / "web.py").read_text()))
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


def work_gone(root):
    work = root / "work"
    return not work.exists() or not list(work.iterdir())


def test_passing_checks_move_it_to_awaiting_review(waiting):
    root, pid = waiting
    run = Recorder([(0, "43 files already formatted"), (0, "12 passed in 1.0s")])
    assert checker.check_one(root, pid, run) == "awaiting_review"
    meta = store.get_patch(root, pid)
    assert meta["checks"]["format"]["ok"] and meta["checks"]["tests"]["ok"]
    assert "12 passed" in meta["checks"]["tests"]["output"]
    (fmt, cwd, seen_text), (tests, _, _) = run.seen
    assert (
        fmt[0] == "ruff"
        and "--check" in fmt
        and tests[:3] == ["python", "-m", "pytest"]
    )
    assert seen_text == "PAGE = 2\n"
    assert work_gone(root)


def test_the_work_copy_has_the_new_file_and_not_the_deleted_one(waiting):
    root, pid = waiting
    seen = {}

    def run(argv, cwd):
        seen["new"] = (cwd / "kit" / "static" / "new.css").exists()
        seen["gone"] = not (cwd / "kit" / "auth.py").exists()
        seen["base_untouched"] = (
            store.base_dir(root, store.current_base(root)) / "tree" / "kit" / "auth.py"
        ).exists()
        return 0, "ok"

    checker.check_one(root, pid, run)
    assert seen == {"new": True, "gone": True, "base_untouched": True}


@pytest.mark.parametrize(
    "results",
    [
        [(1, "Would reformat: kit/web.py"), (0, "12 passed")],
        [(0, "ok"), (1, "1 failed, 11 passed")],
    ],
)
def test_a_failing_check_is_checks_failed(waiting, results):
    root, pid = waiting
    assert checker.check_one(root, pid, Recorder(results)) == "checks_failed"
    assert work_gone(root)


@pytest.mark.parametrize(
    "problem,text",
    [
        (subprocess.TimeoutExpired("x", 1), "timed out"),
        (RuntimeError("secret detail"), "RuntimeError"),
        (OSError("boom"), "OSError"),
    ],
)
def test_a_check_that_could_not_run_never_reads_as_a_pass(waiting, problem, text):
    root, pid = waiting
    assert checker.check_one(root, pid, Recorder([problem])) == "checks_failed"
    meta = store.get_patch(root, pid)
    assert text in meta["checks"]["error"] and "secret detail" not in str(
        meta["checks"]
    )
    assert work_gone(root)


def test_only_received_submissions_are_checked(waiting):
    root, pid = waiting
    store.set_state(root, pid, "needs_op")
    run = Recorder([])
    assert checker.check_one(root, pid, run) == "needs_op"
    assert run.seen == []


def test_a_submission_against_an_old_base_goes_stale(waiting, src):
    root, pid = waiting
    store.set_state(root, pid, "accepted")  # keep publish from marking it itself
    (src / "README.md").write_text("Kit v2\n")
    store.publish_base(src, root)
    store.set_state(root, pid, "received")
    assert checker.check_one(root, pid, Recorder([])) == "stale"


def test_sandbox_properties_cut_network_secrets_and_writes():
    joined = " ".join(checker.SANDBOX)
    for needed in (
        "PrivateNetwork=yes",
        "DynamicUser=yes",
        "ProtectSystem=strict",
        "ProtectHome=yes",
        "NoNewPrivileges=yes",
        "RestrictAddressFamilies=AF_UNIX",
        "RuntimeMaxSec=",
        "MemoryMax=",
    ):
        assert needed in joined, needed


def test_work_copy_can_live_outside_the_data_root(waiting, tmp_path):
    # The data root is private to the service; the sandbox user cannot enter it.
    root, pid = waiting
    outside = tmp_path / "work-area"
    run = Recorder([(0, "ok"), (0, "1 passed")])
    assert checker.check_one(root, pid, run, work_root=outside) == "awaiting_review"
    assert all(cwd.parent == outside for _, cwd, _ in run.seen)
    assert not (root / "work").exists() and not list(outside.iterdir())


def test_a_check_that_could_not_start_says_so(waiting):
    root, pid = waiting
    run = Recorder([(200, ""), (200, "")])
    assert checker.check_one(root, pid, run) == "checks_failed"
    output = store.get_patch(root, pid)["checks"]["tests"]["output"]
    assert "could not start" in output and "200" in output


def test_main_passes_the_work_folder_through(waiting, tmp_path, monkeypatch):
    root, pid = waiting
    seen = {}

    def fake(root_arg, pid_arg, run, python, ruff, work_root=None):
        seen["work_root"] = work_root
        return "awaiting_review"

    monkeypatch.setattr(checker, "check_one", fake)
    argv = ["--root", str(root), "--python", "p", "--ruff", "r"]
    assert checker.main(argv + ["--work", str(tmp_path / "w")]) == 0
    assert seen["work_root"] == tmp_path / "w"


def test_a_run_that_reports_no_passing_tests_has_not_passed(waiting):
    # A submitted test file can end the run early with exit code 0.
    root, pid = waiting
    run = Recorder([(0, "9 files already formatted"), (0, "")])
    assert checker.check_one(root, pid, run) == "checks_failed"


def test_restart_fails_whatever_was_mid_check_and_clears_work(waiting, tmp_path):
    root, pid = waiting
    store.set_state(root, pid, "checking")
    work = tmp_path / "w"
    (work / pid).mkdir(parents=True)
    assert checker.recover(root, work) == [pid]
    meta = store.get_patch(root, pid)
    assert meta["state"] == "checks_failed" and "restarted" in meta["note"]
    assert not (work / pid).exists()


def test_sandbox_hides_everything_under_srv_but_the_work_copy_and_python(tmp_path):
    props = checker.sandbox_properties(
        Path("/srv/x/work/p1"), Path("/srv/x/app/venv/bin/python")
    )
    assert "TemporaryFileSystem=/srv:ro" in props
    assert "BindReadOnlyPaths=/srv/x/work/p1" in props
    assert "BindReadOnlyPaths=/srv/x/app/venv" in props
    assert "WorkingDirectory=/srv/x/work/p1" in props
    assert set(checker.SANDBOX) <= set(props)


def test_verify_tree_needs_both_steps_and_removes_the_tree(tmp_path):
    from contrib import admin

    def tree():
        made = tmp_path / "t"
        made.mkdir()
        (made / "a.py").write_text("x = 1\n")
        return made

    ok = iter([(0, "1 file already formatted"), (0, "3 passed in 0.1s")])
    assert admin.verify_tree(tree(), "python", "ruff", lambda a, c: next(ok)) == 0
    assert not (tmp_path / "t").exists()
    bad = iter([(0, "fine"), (1, "1 failed, 2 passed")])
    assert admin.verify_tree(tree(), "python", "ruff", lambda a, c: next(bad)) == 1
    early = iter([(0, "fine"), (0, "")])
    assert admin.verify_tree(tree(), "python", "ruff", lambda a, c: next(early)) == 1
    unformatted = iter([(1, "would reformat")])
    assert (
        admin.verify_tree(tree(), "python", "ruff", lambda a, c: next(unformatted)) == 1
    )


def test_a_base_that_moves_during_the_check_makes_it_stale(waiting):
    root, pid = waiting

    def run(argv, cwd):
        (root / "base" / "CURRENT").write_text("newerbase\n")
        return 0, "3 passed"

    assert checker.check_one(root, pid, run) == "stale"
