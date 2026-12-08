"""Identify the source tree: which files are the kit, and a short id of them.

The deploy script compares this id with what the live site reports, and the
contribution service uses it as the base a submission was made against."""

import hashlib
from pathlib import Path

INCLUDE = (
    "kit",
    "tests",
    "tools",
    "rules",
    "samples",
    "fixtures",
    "README.md",
    "requirements.txt",
    "pyproject.toml",
)
SKIP_DIRS = {"__pycache__", ".pytest_cache"}


def _files(root: Path):
    for name in INCLUDE:
        top = root / name
        if top.is_symlink():
            continue
        if top.is_file():
            yield top
        elif top.is_dir():
            for path in sorted(top.rglob("*")):
                parts = path.relative_to(root).parts
                if path.is_symlink() or not path.is_file():
                    continue
                if SKIP_DIRS.intersection(parts) or path.suffix == ".pyc":
                    continue
                yield path


def manifest(root: Path) -> dict[str, str]:
    root = Path(root)
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in _files(root)
    }


def tree_id(root: Path) -> str:
    lines = [f"{name} {digest}" for name, digest in sorted(manifest(root).items())]
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()[:16]
