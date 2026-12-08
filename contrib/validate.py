"""Is a submission well-formed, are its paths safe, and is it in the sender's lane?

Two kinds of answer. Invalid: refused, nothing is stored. A reason: stored, but it
waits for the op and is never checked automatically."""

import re
import unicodedata
from fnmatch import fnmatch

MAX_FILES = 40
MAX_FILE_BYTES = 256 * 1024
MAX_TOTAL_BYTES = 512 * 1024
CODE_FOLDERS = ("kit/**", "tests/**", "tools/**", "rules/**", "README.md")
# Any lane may add or change its own test files, but not the shared test support.
SHARED = ("tests/test_*.py",)
LANES = {
    "design": {"allow": ("kit/static/**", "kit/templates/base.html"), "deny": ()},
    "ux": {
        "allow": ("kit/templates/**", "kit/web.py"),
        "deny": (
            "kit/templates/base.html",
            "kit/templates/admin/**",
            "kit/templates/auth/**",
        ),
    },
    "admin": {"allow": ("kit/admin.py", "kit/templates/admin/**"), "deny": ()},
    "login": {"allow": ("kit/auth.py", "kit/templates/auth/**"), "deny": ()},
    "lead": {"allow": CODE_FOLDERS, "deny": ()},
}


_PATH = re.compile(r"^[A-Za-z0-9._/-]+$")


class Invalid(Exception):
    pass


def _printable(text: str, multiline: bool) -> bool:
    """No control, format (bidi) or line-separator characters: the title and the
    description are printed on the reviewer's terminal and into other sessions."""
    for char in text:
        if multiline and char in "\n\t":
            continue
        if unicodedata.category(char) in ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"):
            return False
    return True


def _matches(path: str, patterns) -> bool:
    for pattern in patterns:
        if pattern.endswith("/**"):
            if path.startswith(pattern[:-2]):
                return True
        elif fnmatch(path, pattern) and path.count("/") == pattern.count("/"):
            return True
    return False


def in_code_folders(path: str) -> bool:
    return _matches(path, CODE_FOLDERS)


def in_lane(path: str, lane: str) -> bool:
    rules = LANES[lane]
    if _matches(path, rules["deny"]):
        return False
    return _matches(path, rules["allow"]) or _matches(path, SHARED)


def clean_path(path) -> str:
    if not isinstance(path, str) or not 1 <= len(path) <= 200:
        raise Invalid("a path must be 1 to 200 characters of text")
    if not _PATH.match(path) or path.startswith("/"):
        raise Invalid(f"unsafe path {path!r}: use letters, digits, . _ - and /")
    for part in path.split("/"):
        if part in ("", ".", "..") or part.startswith("."):
            raise Invalid(f"unsafe path {path!r}")
    if path.endswith(".env"):
        raise Invalid("env files are never accepted")
    return path


def _text(value, name: str, least: int, most: int, multiline: bool = False) -> str:
    if not isinstance(value, str) or not least <= len(value.strip()) <= most:
        raise Invalid(f"{name} must be {least} to {most} characters")
    if not _printable(value.strip(), multiline):
        raise Invalid(f"{name} must be plain text with no control characters")
    return value.strip()


def check(payload, lane: str, existing=frozenset()) -> tuple[dict, list[str]]:
    """`existing` is the set of paths in the base the submission was made against."""
    if not isinstance(payload, dict):
        raise Invalid("a submission must be a JSON object")
    clean = {
        "base": _text(payload.get("base"), "base", 1, 64),
        "title": _text(payload.get("title"), "title", 1, 120),
        "description": _text(
            payload.get("description", ""), "description", 0, 4000, multiline=True
        ),
        "files": [],
    }
    files = payload.get("files")
    if not isinstance(files, list) or not 1 <= len(files) <= MAX_FILES:
        raise Invalid(f"files must be a list of 1 to {MAX_FILES} entries")
    seen, total, reasons = set(), 0, []
    for item in files:
        if not isinstance(item, dict):
            raise Invalid("each file must be an object")
        path = clean_path(item.get("path"))
        if path in seen:
            raise Invalid(f"{path} is listed twice")
        seen.add(path)
        deleted, content = item.get("deleted") is True, item.get("content")
        if deleted == (content is not None):
            raise Invalid(
                f"{path}: give content, or deleted: true, not both or neither"
            )
        if deleted:
            clean["files"].append({"path": path, "deleted": True})
        else:
            if not isinstance(content, str) or "\x00" in content:
                raise Invalid(f"{path}: content must be text")
            try:
                size = len(content.encode("utf-8"))
            except UnicodeEncodeError as exc:
                raise Invalid(f"{path}: content must be text") from exc
            if size > MAX_FILE_BYTES:
                raise Invalid(f"{path} is too large")
            total += size
            clean["files"].append({"path": path, "content": content})
        if not in_code_folders(path):
            reasons.append(f"{path} is outside the code folders")
        elif not in_lane(path, lane):
            reasons.append(f"{path} is outside the {lane} lane")
        elif lane != "lead" and path in existing and _matches(path, SHARED):
            # Anyone may add a test. Rewriting or deleting one that already guards
            # the kit is a different thing.
            reasons.append(f"{path} is an existing test; changing it waits for the op")
    for path in seen:
        parts = path.split("/")
        if any("/".join(parts[:n]) in seen for n in range(1, len(parts))):
            raise Invalid(f"{path}: a path cannot be both a file and a folder")
    if total > MAX_TOTAL_BYTES:
        raise Invalid("the submission is too large")
    return clean, reasons
