"""What the contribution service keeps on disk.

<root>/base/CURRENT                 id of the published base
<root>/base/<id>/tree/              the source teammates work from
<root>/base/<id>/manifest.json      path -> sha256
<root>/base/<id>/bundle.tar.gz      the download
<root>/patches/<pid>/meta.json      one submission
<root>/patches/<pid>/files/<path>   its new file contents (inert text)
"""

import gzip
import json
import os
import re
import secrets
import shutil
import tarfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from kit import version

OPEN_STATES = ("received", "checking", "needs_op", "awaiting_review")
STATES = OPEN_STATES + ("checks_failed", "accepted", "rejected", "stale")
TEAM_FILES = {
    "team/CLAUDE.md": "CLAUDE.md",
    "team/CONTRIBUTING.md": "CONTRIBUTING.md",
    "team/ROLES.md": "ROLES.md",
}
_PID = re.compile(r"^\d{14}-[0-9a-f]{6}$")
# Admin-only binaries (the pitch deck PDF and its video): part of the deployed tree and
# its id, but never sent to a teammate.
BUNDLE_SKIP = ("kit/assets/",)
# Things that must never reach a teammate: this environment's addresses, hosts,
# paths, providers and product names.
_FLEET = [
    re.compile(p, re.IGNORECASE)
    for p in (
        r"\b10\.\d{1,3}\.\d{1,3}\.\d{1,3}\b",
        r"\b192\.168\.\d{1,3}\.\d{1,3}\b",
        r"\b172\.(1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}\b",
        r"/var/www/",
        r"/opt/",
        r"\bsvc-[a-z]",
        r"\b(wcagrepair|sitedialect|newsitelead|hennylash|pumbaphoto|partsbroadcast)\b",
        r"\b(pffriend\w*|ai-signed)\b",
        r"\bpve-[a-z]+\b",
        r"/root/",
        r"mxrout",
        r"\b(abbyseo|leadforge|gigdataserv|itadtools|lakeforestcomputer|uiping)\b",
    )
]


class FleetDetail(Exception):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _write_json(path: Path, data) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    os.replace(tmp, path)


def bundle_manifest(src_root: Path) -> dict[str, str]:
    """The tree's manifest without the paths a teammate bundle never carries."""
    return {
        name: digest
        for name, digest in version.manifest(Path(src_root)).items()
        if not name.startswith(BUNDLE_SKIP)
    }


def fleet_details(src_root: Path) -> list[str]:
    """Every place the source (and the team files) names something from the fleet."""
    src_root = Path(src_root)
    names = list(bundle_manifest(src_root)) + list(TEAM_FILES)
    hits = []
    for name in names:
        path = src_root / name
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue  # PDFs and other binaries: generated, synthetic, not prose
        for pattern in _FLEET:
            found = pattern.search(text)
            if found:
                hits.append(f"{name}: {found.group(0)}")
    return hits


def base_dir(root: Path, base_id: str) -> Path:
    return Path(root) / "base" / base_id


def current_base(root: Path) -> str | None:
    marker = Path(root) / "base" / "CURRENT"
    return marker.read_text().strip() if marker.exists() else None


def _bundle(tree: Path, dest: Path) -> None:
    """A tar.gz whose bytes depend only on the files: no times, owners or order."""
    with dest.open("wb") as raw:
        with gzip.GzipFile(fileobj=raw, mode="wb", mtime=0, filename="") as zipped:
            with tarfile.open(fileobj=zipped, mode="w") as tar:
                for path in sorted(p for p in tree.rglob("*") if p.is_file()):
                    info = tarfile.TarInfo(path.relative_to(tree).as_posix())
                    info.size = path.stat().st_size
                    info.mode = 0o644
                    with path.open("rb") as handle:
                        tar.addfile(info, handle)


def publish_base(src_root: Path, root: Path) -> str:
    src_root, root = Path(src_root), Path(root)
    hits = fleet_details(src_root)
    if hits:
        raise FleetDetail("fleet details in the source: " + "; ".join(hits[:10]))
    manifest = bundle_manifest(src_root)
    base_id = version.tree_id(src_root)
    dest = base_dir(root, base_id)
    if not dest.exists():
        tmp = root / "base" / f".{base_id}.tmp"
        shutil.rmtree(tmp, ignore_errors=True)
        tree = tmp / "tree"
        copies = {name: name for name in manifest}
        copies.update({s: d for s, d in TEAM_FILES.items() if (src_root / s).is_file()})
        for source, target in copies.items():
            (tree / target).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src_root / source, tree / target)
        _write_json(tmp / "manifest.json", manifest)
        _bundle(tree, tmp / "bundle.tar.gz")
        os.replace(tmp, dest)
    marker = root / "base" / "CURRENT"
    marker.with_name("CURRENT.tmp").write_text(base_id + "\n")
    os.replace(marker.with_name("CURRENT.tmp"), marker)
    for meta in list_patches(root):
        if meta["state"] in OPEN_STATES and meta["base"] != base_id:
            note = (
                f"The base moved to {base_id}. Start from the new bundle and resubmit."
            )
            set_state(root, meta["id"], "stale", note)
    return base_id


def patch_dir(root: Path, pid: str) -> Path:
    return Path(root) / "patches" / pid


def create_patch(
    root, who, lane, base, title, description, files, state, reasons
) -> dict:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    pid = f"{stamp}-{secrets.token_hex(3)}"
    home = patch_dir(root, pid)
    try:
        store_files = (home / "files").resolve()
        store_files.mkdir(parents=True)
        listed = []
        for item in files:
            deleted = bool(item.get("deleted"))
            listed.append({"path": item["path"], "deleted": deleted})
            if deleted:
                continue
            target = (store_files / item["path"]).resolve()
            if store_files not in target.parents:
                raise ValueError(f"path escapes the submission: {item['path']!r}")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(item["content"].encode("utf-8"))
        meta = {
            "id": pid,
            "who": who,
            "lane": lane,
            "base": base,
            "title": title,
            "description": description,
            "state": state,
            "reasons": list(reasons),
            "files": listed,
            "created_at": _now(),
            "updated_at": _now(),
            "note": "",
            "checks": None,
        }
        _write_json(home / "meta.json", meta)
    except BaseException:
        # Nothing half-written may stay: it would be invisible to the hourly limit.
        shutil.rmtree(home, ignore_errors=True)
        raise
    return meta


def get_patch(root, pid: str) -> dict | None:
    if not isinstance(pid, str) or not _PID.match(pid):
        return None
    path = patch_dir(root, pid) / "meta.json"
    return json.loads(path.read_text()) if path.exists() else None


def list_patches(root) -> list[dict]:
    home = Path(root) / "patches"
    if not home.exists():
        return []
    ids = sorted((p.name for p in home.iterdir() if _PID.match(p.name)), reverse=True)
    return [meta for meta in (get_patch(root, pid) for pid in ids) if meta]


def set_state(root, pid: str, state: str, note=None, checks=None) -> dict:
    if state not in STATES:
        raise ValueError(f"unknown state {state!r}")
    meta = get_patch(root, pid)
    if meta is None:
        raise LookupError(f"no submission {pid}")
    meta["state"] = state
    meta["updated_at"] = _now()
    if note is not None:
        meta["note"] = note
    if checks is not None:
        meta["checks"] = checks
    _write_json(patch_dir(root, pid) / "meta.json", meta)
    return meta


def recent_count(root, who: str, seconds: int) -> int:
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat(
        timespec="seconds"
    )
    return sum(
        1 for m in list_patches(root) if m["who"] == who and m["created_at"] >= cutoff
    )
