"""Apply a submission to a throwaway copy of the base and run the checks on it.

Submitted code runs ONLY through `run`, which on the contribution host is
`systemd_run`: no network, no secrets, read-only system, limited time and memory.
A check that could not run is checks_failed. It is never awaiting_review."""

import argparse
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from contrib import store

OUTPUT_TAIL = 6000
SANDBOX = [
    "DynamicUser=yes",
    "PrivateNetwork=yes",
    "RestrictAddressFamilies=AF_UNIX",
    "ProtectSystem=strict",
    "ProtectHome=yes",
    "PrivateTmp=yes",
    "PrivateDevices=yes",
    "ProtectKernelTunables=yes",
    "ProtectControlGroups=yes",
    "NoNewPrivileges=yes",
    "RestrictNamespaces=yes",
    "RestrictSUIDSGID=yes",
    "LockPersonality=yes",
    "CapabilityBoundingSet=",
    "ProtectKernelModules=yes",
    "ProtectKernelLogs=yes",
    "ProtectProc=invisible",
    "ProcSubset=pid",
    "MemoryMax=1G",
    "TasksMax=256",
    "CPUQuota=200%",
    "RuntimeMaxSec=300",
    "Environment=PYTHONDONTWRITEBYTECODE=1",
    "Environment=KIT_NO_ENV_FILES=1",
    "Environment=HOME=/tmp",
]


_PASSED = re.compile(r"\b[1-9]\d* passed\b")


def sandbox_properties(cwd: Path, executable: Path) -> list[str]:
    """SANDBOX plus: the whole top folder the work copy lives in (the store, other
    people's submissions, the service's code) is replaced by an empty one, and only
    the work copy and the interpreter are put back, read-only."""
    cwd, executable = Path(cwd), Path(executable)
    top = Path("/") / cwd.parts[1]
    props = SANDBOX + [f"TemporaryFileSystem={top}:ro", f"BindReadOnlyPaths={cwd}"]
    if top in executable.parents:
        props.append(f"BindReadOnlyPaths={executable.parent.parent}")
    return props + [f"WorkingDirectory={cwd}"]


def systemd_run(argv: list[str], cwd: Path) -> tuple[int, str]:
    command = ["systemd-run", "--collect", "--wait", "--pipe", "--quiet"]
    for prop in sandbox_properties(cwd, Path(argv[0])):
        command += ["-p", prop]
    # Output goes to a file, not into this process: a run can print without end.
    with tempfile.TemporaryFile() as out:
        done = subprocess.run(
            command + ["--"] + argv, stdout=out, stderr=subprocess.STDOUT, timeout=420
        )
        size = out.seek(0, 2)
        out.seek(max(0, size - 4 * OUTPUT_TAIL))
        return done.returncode, out.read().decode("utf-8", "replace")


def _work_copy(root: Path, meta: dict, work_root: Path) -> Path:
    work = work_root / meta["id"]
    work_root.mkdir(parents=True, exist_ok=True)
    shutil.rmtree(work, ignore_errors=True)
    shutil.copytree(store.base_dir(root, meta["base"]) / "tree", work)
    files = store.patch_dir(root, meta["id"]) / "files"
    for item in meta["files"]:
        target = work / item["path"]
        if item["deleted"]:
            target.unlink(missing_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(files / item["path"], target)
    # The sandbox user is nobody in particular: it may read the copy and nothing more.
    for path in [work, *work.rglob("*")]:
        path.chmod(0o755 if path.is_dir() else 0o644)
    return work


def check_one(
    root, pid: str, run, python: str = "python", ruff: str = "ruff", work_root=None
) -> str:
    """`work_root` is where the throwaway copy goes. On the contribution host it sits
    outside the data root, which the sandbox user cannot enter."""
    root = Path(root)
    work_root = Path(work_root) if work_root else root / "work"
    meta = store.get_patch(root, pid)
    if meta is None or meta["state"] != "received":
        return meta["state"] if meta else "missing"
    if meta["base"] != store.current_base(root):
        return store.set_state(root, pid, "stale", "The base moved. Resubmit.")["state"]
    store.set_state(root, pid, "checking")
    work = None
    try:
        work = _work_copy(root, meta, work_root)
        steps = (
            (
                "format",
                [ruff, "format", "--check", "--no-cache", "kit", "tests", "tools"],
            ),
            ("tests", [python, "-m", "pytest", "-q", "-p", "no:cacheprovider"]),
        )
        checks = {}
        for name, argv in steps:
            code, output = run(argv, work)
            if code != 0 and not output.strip():
                output = f"The check could not start (exit {code}). Tell the lead."
            checks[name] = {"ok": code == 0, "output": output[-OUTPUT_TAIL:]}
        # Exit code 0 is not enough: a submitted file can end the run early.
        if not _PASSED.search(checks["tests"]["output"]):
            checks["tests"]["ok"] = False
        passed = all(step["ok"] for step in checks.values())
        state = "awaiting_review" if passed else "checks_failed"
    except subprocess.TimeoutExpired:
        checks, state = {"error": "timed out"}, "checks_failed"
    except Exception as exc:
        # Type name only: the message could quote submitted content.
        checks, state = (
            {"error": f"checker error: {type(exc).__name__}"},
            "checks_failed",
        )
    finally:
        if work is not None:
            shutil.rmtree(work, ignore_errors=True)
    if meta["base"] != store.current_base(root):
        # A new base was published while this ran: the result is about old code.
        note = "The base moved during the check. Start from the new bundle."
        return store.set_state(root, pid, "stale", note, checks)["state"]
    return store.set_state(root, pid, state, checks=checks)["state"]


def recover(root, work_root) -> list[str]:
    """After a restart: whatever was mid-check did not finish, so it failed."""
    shutil.rmtree(work_root, ignore_errors=True)
    stuck = [m["id"] for m in store.list_patches(root) if m["state"] == "checking"]
    for pid in stuck:
        note = "The checker restarted during this check. Submit again."
        store.set_state(root, pid, "checks_failed", note)
    return stuck


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Check waiting submissions.")
    parser.add_argument("--root", required=True)
    parser.add_argument("--python", required=True)
    parser.add_argument("--ruff", required=True)
    parser.add_argument("--work", default="", help="folder for work copies")
    parser.add_argument("--loop", type=int, default=0, metavar="SECONDS")
    args = parser.parse_args(argv)
    for pid in recover(args.root, args.work or Path(args.root) / "work"):
        print(f"{pid}: checks_failed (checker restarted)")
    while True:
        for meta in reversed(store.list_patches(args.root)):
            if meta["state"] == "received":
                state = check_one(
                    args.root,
                    meta["id"],
                    systemd_run,
                    args.python,
                    args.ruff,
                    work_root=Path(args.work) if args.work else None,
                )
                print(f"{meta['id']}: {state}")
        if not args.loop:
            return 0
        time.sleep(args.loop)


if __name__ == "__main__":
    raise SystemExit(main())
