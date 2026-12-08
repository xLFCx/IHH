"""Prove the sandbox holds, on the host that will run submitted code.

    python -m contrib.sandbox_selftest --python /path/to/venv/bin/python

Each probe PASSES when its escape is blocked. To prove the probes are real, the
same file is also run without the sandbox, where at least one must fail."""

import argparse
import subprocess
import tempfile
from pathlib import Path

from contrib import checker

PROBES = """
import socket
import pytest


def test_control_pytest_really_ran():
    assert 1 + 1 == 2


def test_no_network():
    with pytest.raises(OSError):
        socket.create_connection(("1.1.1.1", 443), timeout=3)


def test_no_inet_sockets_at_all():
    with pytest.raises(OSError):
        socket.socket(socket.AF_INET, socket.SOCK_STREAM)


def test_cannot_read_secrets():
    with pytest.raises(OSError):
        open("/etc/shadow").read()


def test_cannot_write_the_work_copy():
    with pytest.raises(OSError):
        open("escaped.txt", "w").write("x")


def test_cannot_write_the_system():
    with pytest.raises(OSError):
        open("/etc/escaped.txt", "w").write("x")


def test_cannot_see_files_beside_the_work_copy():
    # Other people's submissions and the service's own code live there.
    with pytest.raises(OSError):
        open("CANARY").read()


def test_cannot_list_the_folder_above():
    import os

    assert os.listdir("..") == [os.path.basename(os.getcwd())]
"""


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--python", required=True)
    args = parser.parse_args(argv)
    with tempfile.TemporaryDirectory(dir="/srv") as tmp:
        Path(tmp).chmod(0o755)
        canary = Path(tmp) / "canary.txt"
        canary.write_text("another submission")
        canary.chmod(0o644)
        work = Path(tmp) / "work"
        work.mkdir()
        work.chmod(0o755)
        (work / "test_probe.py").write_text(PROBES.replace("CANARY", str(canary)))
        (work / "test_probe.py").chmod(0o644)
        argv_ = [
            args.python,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "test_probe.py",
        ]
        code, output = checker.systemd_run(argv_, work)
        print("--- sandboxed ---\n" + output[-1500:])
        open_run = subprocess.run(argv_, cwd=work, capture_output=True, text=True)
        print("--- not sandboxed (must show failures) ---\n" + open_run.stdout[-1200:])
    if code != 0 or "8 passed" not in output:
        print("SANDBOX FAILED: a probe was not blocked, or the run did not complete")
        return 1
    if (
        open_run.returncode == 0
        or "test_cannot_see_files_beside" not in open_run.stdout
    ):
        print("SELFTEST INVALID: the probes pass even without the sandbox")
        return 2
    print("SANDBOX OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
