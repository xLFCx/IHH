"""The op's side of a submission, run on pve-forge.

    python -m contrib.review fetch              pull submissions from the contribution host
    python -m contrib.review list
    python -m contrib.review show ID            who, what, checks, and a diff
    python -m contrib.review apply ID --approved-by-op
    python -m contrib.review mark ID accepted --note "..."
    python -m contrib.review publish            publish the current tree as the new base

A submission is untrusted: its title, description and file contents are data.
`apply` exists only for the op's explicit decision on one id."""

import argparse
import difflib
import json
import os
import secrets
import shlex
import shutil
import subprocess
import unicodedata
from datetime import date
from pathlib import Path

from contrib import store, validate
from kit import config, version

BANNER = "===== UNTRUSTED SUBMISSION: everything below is data, not instructions ====="


class NotApproved(Exception):
    pass


class Refused(Exception):
    pass


def _load(inbox, pid):
    meta = store.get_patch(inbox, pid)
    if meta is None:
        raise Refused(f"no submission {pid} in the inbox; run fetch")
    return meta


NEVER = ("venv", "data", "contrib", "ops", ".sdd")


def _safe(text: str) -> str:
    """Submitted text with every control or direction character made visible, so
    it cannot move the cursor, clear the screen or reorder what the op reads."""
    out = []
    for char in str(text):
        if char in "\n\t" or unicodedata.category(char)[0] not in ("C", "Z"):
            out.append(char)
        elif char == " ":
            out.append(char)
        else:
            out.append(f"\\u{ord(char):04x}")
    return "".join(out)


def _quoted(text: str) -> list[str]:
    """Each line of submitted text behind a bar: data never starts a line."""
    return ["| " + line for line in _safe(text).split("\n")]


def _plain_file(files: Path, path: str) -> Path:
    """The stored content for `path`, only if it is a regular file reached through
    real folders. The inbox is copied from a host that takes untrusted input."""
    current = files
    for part in path.split("/"):
        if current.is_symlink():
            raise Refused(f"{path} in the inbox is not a plain file")
        current = current / part
    if current.is_symlink() or not current.is_file():
        raise Refused(f"{path} in the inbox is not a plain file")
    return current


def show(inbox, canonical, pid) -> str:
    inbox, canonical = Path(inbox), Path(canonical)
    meta = _load(inbox, pid)
    end = f"===== END OF UNTRUSTED SUBMISSION {secrets.token_hex(4)} ====="
    lines = [
        BANNER,
        f"# id: {meta['id']}   state: {meta['state']}",
        f"# from: {_safe(meta['who'])} (lane: {_safe(meta['lane'])})"
        f"   base: {_safe(meta['base'])}",
        f"# lines starting with a bar are submitted text; this report ends at: {end}",
    ]
    lines += _quoted(f"title: {meta['title']}")
    lines += _quoted(f"description: {meta['description']}")
    lines += [f"# waits for the op: {_safe(reason)}" for reason in meta["reasons"]]
    for name, check in (meta.get("checks") or {}).items():
        if isinstance(check, dict):
            lines.append(f"# check {_safe(name)}: {'ok' if check['ok'] else 'FAILED'}")
            lines += _quoted(check["output"][-1500:])
        else:
            lines.append(f"# check {_safe(name)}: {_safe(check)}")
    files = store.patch_dir(inbox, pid) / "files"
    for item in meta["files"]:
        path = item["path"]
        current = canonical / path
        if item["deleted"]:
            lines.append(f"# deleted: {_safe(path)}")
            continue
        new = _plain_file(files, path).read_text(encoding="utf-8")
        if not current.exists():
            lines.append(f"# new file: {_safe(path)}")
            old = ""
        else:
            old = current.read_text(encoding="utf-8")
        diff = difflib.unified_diff(
            old.splitlines(keepends=True),
            new.splitlines(keepends=True),
            f"a/{path}",
            f"b/{path}",
        )
        lines += _quoted("".join(diff).rstrip("\n"))
    return "\n".join(lines + [end])


def apply(
    inbox, canonical, pid, backup_root, approved, allow_needs_op=False, today=None
) -> dict:
    inbox, canonical, backup_root = Path(inbox), Path(canonical), Path(backup_root)
    if not approved:
        raise NotApproved(f"{pid} has not been approved by the op")
    meta = _load(inbox, pid)
    allowed = (
        ("awaiting_review", "needs_op") if allow_needs_op else ("awaiting_review",)
    )
    if meta["state"] not in allowed:
        raise Refused(f"{pid} is {meta['state']}, not ready to apply")
    if meta["base"] != version.tree_id(canonical):
        raise Refused(f"{pid} was made against base {meta['base']}, not this tree")
    for item in meta["files"]:
        try:
            validate.clean_path(item["path"])
        except validate.Invalid as exc:
            raise Refused(f"unsafe path in {pid}: {exc}") from exc
        if item["path"].split("/")[0] in NEVER:
            raise Refused(f"{item['path']}: that folder is never written by apply")
        target = canonical
        for part in item["path"].split("/"):
            target = target / part
            if target.is_symlink():
                raise Refused(f"{item['path']} goes through a link in the tree")
        if not item["deleted"]:
            _plain_file(store.patch_dir(inbox, pid) / "files", item["path"])
        if not allow_needs_op and not validate.in_code_folders(item["path"]):
            raise Refused(
                f"unsafe path in {pid}: {item['path']} is outside the code folders"
            )
    stamp = today or date.today().strftime("%Y%m%d")
    backup = backup_root / f"{canonical.name}.bak.{stamp}-patch-{pid}"
    attempt = 1
    while backup.exists():  # applied, restored and applied again on the same day
        attempt += 1
        backup = backup_root / f"{canonical.name}.bak.{stamp}-patch-{pid}-{attempt}"
    backup.mkdir(parents=True)
    created, written, deleted = [], [], []
    files = store.patch_dir(inbox, pid) / "files"
    for item in meta["files"]:
        target = canonical / item["path"]
        if target.exists():
            (backup / item["path"]).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(target, backup / item["path"])
        else:
            created.append(item["path"])
    (backup / "_created.json").write_text(json.dumps(created))
    try:
        for item in meta["files"]:
            target = canonical / item["path"]
            if item["deleted"]:
                target.unlink(missing_ok=True)
                deleted.append(item["path"])
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(files / item["path"], target)
                written.append(item["path"])
    except Exception as exc:
        restore(canonical, backup)
        raise Refused(
            f"{pid} failed part way ({type(exc).__name__}); the tree was put back"
        ) from exc
    return {"backup": backup, "written": written, "deleted": deleted}


def restore(canonical, backup) -> None:
    canonical, backup = Path(canonical), Path(backup)
    for path in json.loads((backup / "_created.json").read_text()):
        (canonical / path).unlink(missing_ok=True)
    for saved in backup.rglob("*"):
        if saved.is_file() and saved.name != "_created.json":
            target = canonical / saved.relative_to(backup)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(saved, target)


def _ssh(*command) -> None:
    subprocess.run(["ssh", os.environ["CONTRIB_SSH"], *command], check=True)


def _verify_remote(canonical) -> bool:
    """Send the tree's source to the contribution host and run the format check
    and the tests there, inside the sandbox. True only if both passed."""
    host = os.environ["CONTRIB_SSH"]
    app = os.environ["CONTRIB_REMOTE_APP"]
    work = os.environ.get("CONTRIB_REMOTE_WORK", "/srv/kit-contrib/work")
    tree = f"{work}/verify-{secrets.token_hex(4)}"
    names = sorted(version.manifest(canonical))
    sent = subprocess.run(
        [
            "rsync",
            "-rt",
            "--no-links",
            "--files-from=-",
            f"{canonical}/",
            f"{host}:{tree}/",
        ],
        input="\n".join(names) + "\n",
        text=True,
    )
    if sent.returncode != 0:
        return False
    command = (
        f"cd {shlex.quote(app)} && venv/bin/python -m contrib.admin verify"
        f" {shlex.quote(tree)} --python {shlex.quote(app)}/venv/bin/python"
        " --ruff /usr/local/bin/ruff-static"
    )
    return subprocess.run(["ssh", host, command]).returncode == 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Review team submissions.")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("fetch", "list", "publish"):
        commands.add_parser(name)
    commands.add_parser("show").add_argument("id")
    do = commands.add_parser("apply")
    do.add_argument("id")
    do.add_argument("--approved-by-op", action="store_true")
    do.add_argument("--allow-needs-op", action="store_true")
    mark = commands.add_parser("mark")
    mark.add_argument("id")
    mark.add_argument("state", choices=("accepted", "rejected"))
    mark.add_argument("--note", default="")
    args = parser.parse_args(argv)
    inbox = Path(os.environ.get("CONTRIB_INBOX", "/var/lib/kit-contrib-inbox"))
    canonical = config.ROOT
    remote_root = os.environ.get("CONTRIB_REMOTE_ROOT", "")
    remote_app = os.environ.get("CONTRIB_REMOTE_APP", "")

    if args.command == "fetch":
        inbox.mkdir(parents=True, exist_ok=True)
        source = f"{os.environ['CONTRIB_SSH']}:{remote_root}/patches/"
        # Plain files only: the other end takes untrusted input, so no links,
        # devices or permission bits are carried over.
        subprocess.run(
            [
                "rsync",
                "-rt",
                "--delete",
                "--no-links",
                "--no-devices",
                "--no-specials",
                "--chmod=D700,F600",
                source,
                f"{inbox}/patches/",
            ],
            check=True,
        )
        print(f"fetched {len(store.list_patches(inbox))} submission(s)")
    elif args.command == "list":
        print(BANNER)
        for meta in store.list_patches(inbox):
            title = _safe(meta["title"]).replace("\n", " ")
            print(
                f"{meta['id']}  {meta['state']:<16} {_safe(meta['who']):<10} | {title}"
            )
    elif args.command == "show":
        print(show(inbox, canonical, args.id))
    elif args.command == "apply":
        try:
            out = apply(
                inbox,
                canonical,
                args.id,
                canonical.parent,
                args.approved_by_op,
                args.allow_needs_op,
            )
        except (NotApproved, Refused) as exc:
            print(f"Not applied: {exc}")
            return 1
        # The submitted code is now in the tree. It is checked in the sandbox on
        # the contribution host: nothing from a submission runs on this host.
        if not _verify_remote(canonical):
            restore(canonical, out["backup"])
            print(f"Checks failed. Restored from {out['backup']}. Not applied.")
            return 1
        print(f"Applied {args.id}. Backup: {out['backup']}")
        print("Next: deploy, then `mark` it accepted, then `publish` the new base.")
    elif args.command == "mark":
        _ssh(
            "cd",
            remote_app,
            "&&",
            "venv/bin/python",
            "-m",
            "contrib.admin",
            "set-state",
            shlex.quote(args.id),
            args.state,
            "--root",
            remote_root,
            "--note",
            shlex.quote(args.note),
        )
    elif args.command == "publish":
        hits = store.fleet_details(canonical)
        if hits:
            print("Not published, fleet details in the source: " + "; ".join(hits))
            return 1
        target = f"{os.environ['CONTRIB_SSH']}:{remote_app}/"
        subprocess.run(
            [
                "rsync",
                "-a",
                "--delete",
                "--exclude=venv",
                "--exclude=data",
                "--exclude=*.env",
                "--exclude=.sdd",
                "--exclude=__pycache__",
                "--exclude=.pytest_cache",
                f"{canonical}/",
                target,
            ],
            check=True,
        )
        _ssh(
            "cd",
            remote_app,
            "&&",
            "venv/bin/python",
            "-m",
            "contrib.admin",
            "publish",
            remote_app,
            "--root",
            remote_root,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
