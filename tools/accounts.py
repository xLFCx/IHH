"""Make sign-in accounts for KIT_ACCOUNTS. Passcodes never go on a command line.

python -m tools.accounts demo --env-out FILE --sheet-out FILE
    One demo account per role with generated passcodes. FILE one gets the
    KIT_ACCOUNTS= line (hashes only); FILE two is the login sheet for the op
    (plain passcodes). Both are created mode 600 and never overwritten.

python -m tools.accounts line LOGIN "Display Name" ROLE < passcode
    One account entry from a passcode read on stdin, printed to stdout.
"""

import argparse
import os
import secrets
import sys

from kit import auth

DEMO = [
    ("demo-coordinator", "Demo Coordinator", "coordinator"),
    ("demo-lvn", "Demo LVN", "lvn"),
    ("demo-admin", "Demo Admin", "admin"),
]


def _write_private(path: str, text: str) -> None:
    # O_EXCL: never replace an existing file; 0o600 from the moment it exists.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(text)


def demo(env_out: str, sheet_out: str) -> None:
    for path in (env_out, sheet_out):
        if os.path.exists(path):
            raise SystemExit(f"{path} exists; not overwriting it")
    entries, rows = [], []
    for login, name, role in DEMO:
        passcode = secrets.token_urlsafe(12)
        entries.append(auth.account_line(login, name, role, passcode))
        rows.append(f"{login} {auth.ROLES[role]} {passcode}")
    _write_private(env_out, "KIT_ACCOUNTS=" + ",".join(entries) + "\n")
    sheet = "Demo sign-ins (login, role, passcode). Hand out privately.\n"
    _write_private(sheet_out, sheet + "\n".join(rows) + "\n")
    print(f"wrote {len(entries)} accounts: {env_out} (hashes), {sheet_out} (sheet)")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="tools.accounts")
    sub = parser.add_subparsers(dest="command", required=True)
    d = sub.add_parser("demo")
    d.add_argument("--env-out", required=True)
    d.add_argument("--sheet-out", required=True)
    one = sub.add_parser("line")
    one.add_argument("login")
    one.add_argument("name")
    one.add_argument("role", choices=sorted(auth.ROLES))
    args = parser.parse_args(argv)
    if args.command == "demo":
        demo(args.env_out, args.sheet_out)
    else:
        passcode = sys.stdin.readline().rstrip("\n")
        if len(passcode) < 12:
            raise SystemExit("passcode needs 12 or more characters")
        print(auth.account_line(args.login, args.name, args.role, passcode))


if __name__ == "__main__":
    main()
