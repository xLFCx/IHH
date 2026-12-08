"""SQLite storage."""

import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS referral (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    source TEXT NOT NULL,
    sender TEXT NOT NULL DEFAULT '',
    subject TEXT NOT NULL DEFAULT '',
    stage TEXT NOT NULL,
    stage_since TEXT NOT NULL,
    blocker TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    page_count INTEGER NOT NULL DEFAULT 0,
    extra_json TEXT NOT NULL DEFAULT '{}',
    rationale TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS document (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    referral_id INTEGER NOT NULL REFERENCES referral(id),
    sha256 TEXT NOT NULL UNIQUE,
    filename TEXT NOT NULL,
    path TEXT NOT NULL,
    pages INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS field (
    referral_id INTEGER NOT NULL REFERENCES referral(id),
    name TEXT NOT NULL,
    value TEXT,
    page INTEGER,
    quote TEXT,
    confidence TEXT,
    verified TEXT NOT NULL,
    PRIMARY KEY (referral_id, name)
);
CREATE TABLE IF NOT EXISTS stage_event (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    referral_id INTEGER NOT NULL REFERENCES referral(id),
    stage TEXT NOT NULL,
    actor TEXT NOT NULL,
    blocker TEXT NOT NULL DEFAULT '',
    at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS intake_message (
    message_id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    sender TEXT NOT NULL,
    subject TEXT NOT NULL,
    received_at TEXT NOT NULL,
    outcome TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    referral_ids TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS sender_domain (
    domain TEXT PRIMARY KEY,
    status TEXT NOT NULL CHECK (status IN ('approved', 'declined')),
    decided_by TEXT NOT NULL,
    decided_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sender_address (
    address TEXT PRIMARY KEY,
    status TEXT NOT NULL CHECK (status IN ('approved', 'declined')),
    decided_by TEXT NOT NULL,
    decided_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS held_message (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id TEXT NOT NULL UNIQUE,
    sender TEXT NOT NULL,
    domain TEXT NOT NULL,
    subject TEXT NOT NULL,
    attachments TEXT NOT NULL,
    verified INTEGER NOT NULL,
    why TEXT NOT NULL DEFAULT '',
    held_at TEXT NOT NULL,
    decision TEXT NOT NULL DEFAULT '',
    decided_by TEXT NOT NULL DEFAULT '',
    decided_at TEXT NOT NULL DEFAULT '',
    outcome TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS rate_event (
    key TEXT NOT NULL,
    at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS rate_event_key_at ON rate_event (key, at);
CREATE TABLE IF NOT EXISTS question (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    referral_id INTEGER NOT NULL REFERENCES referral(id),
    asked_by TEXT NOT NULL,
    asked_at TEXT NOT NULL,
    question TEXT NOT NULL,
    mode TEXT NOT NULL,
    answer_json TEXT NOT NULL
);
"""


def connect(path: Path) -> sqlite3.Connection:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=5)
    # The web workers and the mail poller write at the same time.
    conn.execute("PRAGMA journal_mode = WAL")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    return conn
