"""Exchange work with the project lead. Standard library only.

    python3 -m tools.teamkit init                      record the base you started from
    python3 -m tools.teamkit changes                   what you have changed
    python3 -m tools.teamkit submit --title "..."      send your changed files
    python3 -m tools.teamkit status [ID]               state and check results

Set CONTRIB_URL, CF_ACCESS_CLIENT_ID and CF_ACCESS_CLIENT_SECRET in your shell.
Never put them in a file inside this folder."""

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

STATE_FILE = ".contrib.json"
SETTINGS = ("CONTRIB_URL", "CF_ACCESS_CLIENT_ID", "CF_ACCESS_CLIENT_SECRET")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the access secret to wherever it points."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _open(request):
    return urllib.request.build_opener(NoRedirect()).open(request, timeout=60)


def http(method: str, path: str, body=None) -> tuple[int, dict]:
    base = os.environ["CONTRIB_URL"].rstrip("/")
    if not base.startswith(("https://", "http://127.0.0.1", "http://localhost")):
        raise SystemExit("CONTRIB_URL must start with https:// (it carries a secret)")
    request = urllib.request.Request(
        base + path,
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={
            "CF-Access-Client-Id": os.environ["CF_ACCESS_CLIENT_ID"],
            "CF-Access-Client-Secret": os.environ["CF_ACCESS_CLIENT_SECRET"],
            "Content-Type": "application/json",
            "User-Agent": "referral-kit-teamkit/1",
        },
    )
    try:
        with _open(request) as response:
            try:
                return response.status, json.loads(response.read() or b"{}")
            except ValueError:
                hint = "check CONTRIB_URL and the two access values"
                return response.status, {"error": f"the reply was not JSON; {hint}"}
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read() or b"{}")
        except ValueError:
            return exc.code, {"error": f"HTTP {exc.code}"}


def _manifest(root: Path) -> dict:
    sys.path.insert(0, str(root))
    from kit import version

    return version.manifest(root)


def changes(root: Path, state: dict) -> tuple[list[str], list[str]]:
    now, base = _manifest(root), state["files"]
    changed = sorted(path for path, digest in now.items() if base.get(path) != digest)
    deleted = sorted(path for path in base if path not in now)
    return changed, deleted


def _state(root: Path):
    path = root / STATE_FILE
    if not path.exists():
        print("Run `python3 -m tools.teamkit init` in the kit folder first.")
        return None
    return json.loads(path.read_text())


def cmd_init(root: Path, args) -> int:
    code, info = http("GET", "/v1/base")
    if code != 200:
        print(f"Could not read the base ({code}): {info.get('error', '')}")
        return 1
    if _manifest(root) != info["files"]:
        print(
            "This folder does not match the current base. Download a fresh bundle"
            " into a new folder and run init there."
        )
        return 1
    state = {"base": info["base"], "files": info["files"], "lane": info["lane"]}
    (root / STATE_FILE).write_text(json.dumps(state))
    print(f"Ready. Base {info['base']}. You are {info['you']}, lane: {info['lane']}.")
    return 0


def cmd_changes(root: Path, args) -> int:
    state = _state(root)
    if state is None:
        return 1
    changed, deleted = changes(root, state)
    for path in changed:
        print(f"changed: {path}")
    for path in deleted:
        print(f"deleted: {path}")
    if not changed and not deleted:
        print("Nothing has changed since the base.")
    return 0


def cmd_submit(root: Path, args) -> int:
    state = _state(root)
    if state is None:
        return 1
    changed, deleted = changes(root, state)
    if not changed and not deleted:
        print("Nothing has changed since the base. Nothing sent.")
        return 1
    files = [{"path": path, "deleted": True} for path in deleted]
    for path in changed:
        try:
            content = (root / path).read_text(encoding="utf-8")
        except UnicodeDecodeError:
            print(
                f"{path} is not text. Binary files cannot be submitted; ask the lead."
            )
            return 1
        files.append({"path": path, "content": content})
    body = {
        "base": state["base"],
        "title": args.title,
        "description": args.description,
        "files": files,
    }
    code, reply = http("POST", "/v1/patches", body)
    if code == 409:
        print(
            f"The base has moved to {reply.get('base')}. Download the new bundle into a"
            " new folder, redo your change there and submit again."
        )
        return 1
    if code != 201:
        print(f"Not accepted ({code}): {reply.get('error', '')}")
        return 1
    print(f"Submitted {reply['id']}: {reply['state']}")
    for reason in reply.get("reasons", []):
        print(f"  waits for the lead: {reason}")
    return 0


def cmd_status(root: Path, args) -> int:
    if args.id:
        code, reply = http("GET", f"/v1/patches/{args.id}")
        metas = [reply] if code == 200 else []
    else:
        code, reply = http("GET", "/v1/patches")
        metas = reply.get("patches", []) if code == 200 else []
    if code != 200:
        print(f"Could not read status ({code}): {reply.get('error', '')}")
        return 1
    for meta in metas:
        print(f"{meta['id']}  {meta['state']:<16} {meta['who']}: {meta['title']}")
        for reason in meta.get("reasons") or []:
            print(f"    waits for the lead: {reason}")
        if meta.get("note"):
            print(f"    note: {meta['note']}")
        if args.id:
            for name, check in (meta.get("checks") or {}).items():
                if isinstance(check, dict):
                    print(
                        f"--- {name}: {'ok' if check['ok'] else 'FAILED'}\n{check['output']}"
                    )
                else:
                    print(f"--- {name}: {check}")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Work with the project lead.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init")
    commands.add_parser("changes")
    submit = commands.add_parser("submit")
    submit.add_argument("--title", required=True)
    submit.add_argument("--description", default="")
    status = commands.add_parser("status")
    status.add_argument("id", nargs="?")
    args = parser.parse_args(argv)
    missing = [name for name in SETTINGS if not os.environ.get(name)]
    if missing and args.command != "changes":
        print("Set these in your shell first: " + ", ".join(missing))
        return 1
    handlers = {
        "init": cmd_init,
        "changes": cmd_changes,
        "submit": cmd_submit,
        "status": cmd_status,
    }
    return handlers[args.command](Path.cwd(), args)


if __name__ == "__main__":
    raise SystemExit(main())
