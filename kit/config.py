"""Settings. Tests always pass an explicit env or set KIT_NO_ENV_FILES=1."""

import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class ConfigError(Exception):
    """A setting problem that must stop startup. The message is shown as is."""


def load_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    if path.stat().st_mode & 0o077:
        # These files hold an API key and a mailbox password.
        raise ConfigError(
            f"{path.name} is readable by other users: chmod 600 {path.name}"
        )
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        out[key.strip()] = value.strip().strip('"').strip("'")
    return out


@dataclass(frozen=True)
class Settings:
    title: str
    data_dir: Path
    rules_dir: Path
    fixtures_dir: Path
    samples_dir: Path
    extract_mode: str
    extract_model: str
    api_key: str
    host: str
    port: int
    imap_host: str
    imap_port: int
    imap_user: str
    imap_password: str
    imap_folder: str
    processed_folder: str
    rejected_folder: str
    held_folder: str
    max_pdf_bytes: int
    max_pdf_pages: int
    public: bool
    secret_key: str
    editor_passcode: str
    daily_live_limit: int
    # Per-person sign-in accounts, hashes only; parsed and validated by kit.auth.
    accounts: str = ""

    @property
    def db_path(self) -> Path:
        return self.data_dir / "kit.db"

    @property
    def pdf_dir(self) -> Path:
        return self.data_dir / "pdfs"

    @property
    def email_enabled(self) -> bool:
        return bool(self.imap_host)


def _switch(value: str, name: str) -> bool:
    """On is exactly 1. A near miss ("true", "yes") must not silently mean off:
    with KIT_PUBLIC off, every visitor is an editor."""
    if value not in ("", "0", "1"):
        raise ConfigError(f"{name} must be 1, 0 or empty, not {value!r}")
    return value == "1"


def load_settings(env: dict | None = None) -> Settings:
    if env is None:
        env = {}
        if os.environ.get("KIT_NO_ENV_FILES") != "1":
            env.update(load_env_file(ROOT / "app.env"))
            env.update(load_env_file(ROOT / "intake.env"))
        env.update(os.environ)
    get = env.get

    def folder(key: str, default: str) -> Path:
        # A relative path means "inside the kit", whatever directory it is run from.
        path = Path(get(key, default))
        return path if path.is_absolute() else ROOT / path

    return Settings(
        title=get("KIT_TITLE", "Recuperative Care Intake"),
        data_dir=folder("KIT_DATA_DIR", "data"),
        rules_dir=folder("KIT_RULES_DIR", "rules"),
        fixtures_dir=folder("KIT_FIXTURES_DIR", "fixtures"),
        samples_dir=folder("KIT_SAMPLES_DIR", "samples"),
        extract_mode=get("EXTRACT_MODE", "fixtures"),
        extract_model=get("EXTRACT_MODEL", "claude-opus-5-5"),
        api_key=get("ANTHROPIC_API_KEY", ""),
        host=get("KIT_HOST", "127.0.0.1"),
        port=int(get("KIT_PORT", "8787")),
        imap_host=get("INTAKE_IMAP_HOST", ""),
        imap_port=int(get("INTAKE_IMAP_PORT", "993")),
        imap_user=get("INTAKE_IMAP_USER", ""),
        imap_password=get("INTAKE_IMAP_PASSWORD", ""),
        imap_folder=get("INTAKE_FOLDER", "INBOX"),
        processed_folder=get("INTAKE_PROCESSED_FOLDER", "INBOX.Processed"),
        rejected_folder=get("INTAKE_REJECTED_FOLDER", "INBOX.Rejected"),
        held_folder=get("INTAKE_HELD_FOLDER", "INBOX.Held"),
        max_pdf_bytes=int(get("KIT_MAX_PDF_MB", "25")) * 1024 * 1024,
        max_pdf_pages=int(get("KIT_MAX_PDF_PAGES", "200")),
        public=_switch(get("KIT_PUBLIC", ""), "KIT_PUBLIC"),
        secret_key=get("KIT_SECRET_KEY", ""),
        editor_passcode=get("KIT_EDITOR_PASSCODE", ""),
        daily_live_limit=int(get("KIT_DAILY_LIVE_LIMIT", "50")),
        accounts=get("KIT_ACCOUNTS", ""),
    )
