"""Run on the contribution host by the op's session (over SSH from pve-forge)."""

import argparse
import shutil
from pathlib import Path

from contrib import checker, store


def verify_tree(tree: Path, python: str, ruff: str, run=checker.systemd_run) -> int:
    """Format check and tests on a tree the op's host sent, inside the sandbox, so
    code that came from a submission never runs on the op's host. Removes the tree."""
    try:
        for path in [tree, *tree.rglob("*")]:
            path.chmod(0o755 if path.is_dir() else 0o644)
        code, output = run(
            [ruff, "format", "--check", "--no-cache", "kit", "tests", "tools"], tree
        )
        print(output[-1500:])
        if code != 0:
            return 1
        code, output = run(
            [python, "-m", "pytest", "-q", "-p", "no:cacheprovider"], tree
        )
        print(output[-3000:])
        return 0 if code == 0 and checker._PASSED.search(output) else 1
    finally:
        shutil.rmtree(tree, ignore_errors=True)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    publish = commands.add_parser("publish")
    publish.add_argument("src")
    publish.add_argument("--root", required=True)
    state = commands.add_parser("set-state")
    state.add_argument("pid")
    state.add_argument("state", choices=("accepted", "rejected", "stale", "received"))
    state.add_argument("--root", required=True)
    state.add_argument("--note", default="")
    verify = commands.add_parser("verify")
    verify.add_argument("tree")
    verify.add_argument("--python", required=True)
    verify.add_argument("--ruff", required=True)
    args = parser.parse_args(argv)
    if args.command == "verify":
        return verify_tree(Path(args.tree), args.python, args.ruff)
    if args.command == "publish":
        print(store.publish_base(args.src, args.root))
    else:
        print(store.set_state(args.root, args.pid, args.state, args.note)["state"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
