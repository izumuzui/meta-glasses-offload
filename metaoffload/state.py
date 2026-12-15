"""Local SQLite state (on the PC, not on the NAS)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    key TEXT PRIMARY KEY,
    kind TEXT,
    status TEXT NOT NULL,              -- pending | verified | failed | missing
    reason TEXT,
    size INTEGER,
    mtime REAL,
    manifest_mtime REAL,
    sha256 TEXT,
    method TEXT,                       -- sha256 | size_only
    duration REAL,
    hash_seconds REAL,
    decode_seconds REAL,
    first_seen_at TEXT NOT NULL,
    verified_at TEXT,
    deleted_reported_at TEXT,
    deleted_receipt TEXT
);
CREATE TABLE IF NOT EXISTS captions (
    key TEXT PRIMARY KEY,
    version TEXT NOT NULL,
    summary TEXT NOT NULL,
    tags_json TEXT NOT NULL,
    frames INTEGER NOT NULL,
    seconds REAL NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS receipts (
    name TEXT PRIMARY KEY,
    processed_at TEXT NOT NULL,
    known INTEGER NOT NULL,
    unknown INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS unknown_deletions (
    key TEXT NOT NULL,
    receipt TEXT NOT NULL,
    PRIMARY KEY (key, receipt)
);
"""


def connect(path: Path) -> sqlite3.Connection:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    return conn
