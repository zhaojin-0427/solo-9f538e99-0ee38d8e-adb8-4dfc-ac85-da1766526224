"""SQLite persistence for recordings, programmes, selections and versions."""

from __future__ import annotations

import contextlib
import sqlite3
import threading
from pathlib import Path
from typing import Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS recordings (
    id                TEXT PRIMARY KEY,
    original_filename TEXT NOT NULL,
    relative_path     TEXT NOT NULL,
    sha256            TEXT NOT NULL,
    sample_rate       INTEGER NOT NULL,
    channels          INTEGER NOT NULL,
    bits_per_sample   INTEGER NOT NULL,
    block_align       INTEGER NOT NULL,
    data_offset       INTEGER NOT NULL,
    data_length       INTEGER NOT NULL,
    frame_count       INTEGER NOT NULL,
    file_size         INTEGER NOT NULL,
    uploaded_bytes    INTEGER NOT NULL,
    created_at        TEXT NOT NULL,
    revoked_at        TEXT
);

CREATE TABLE IF NOT EXISTS programmes (
    id              TEXT PRIMARY KEY,
    title           TEXT NOT NULL,
    status          TEXT NOT NULL CHECK (status IN ('draft', 'published')),
    created_at      TEXT NOT NULL,
    published_at    TEXT,
    current_version INTEGER NOT NULL DEFAULT 0,
    total_frames    INTEGER NOT NULL DEFAULT 0,
    pcm_bytes       INTEGER NOT NULL DEFAULT 0,
    byte_size       INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS selections (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    programme_id TEXT NOT NULL REFERENCES programmes(id) ON DELETE CASCADE,
    position     INTEGER NOT NULL,
    recording_id TEXT NOT NULL REFERENCES recordings(id),
    start_sample INTEGER NOT NULL,
    end_sample   INTEGER NOT NULL,
    byte_offset  INTEGER NOT NULL,
    byte_length  INTEGER NOT NULL,
    UNIQUE (programme_id, position)
);

CREATE INDEX IF NOT EXISTS ix_selections_programme
    ON selections(programme_id, position);
CREATE INDEX IF NOT EXISTS ix_selections_recording
    ON selections(recording_id);

CREATE TABLE IF NOT EXISTS programme_versions (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    programme_id          TEXT NOT NULL REFERENCES programmes(id) ON DELETE CASCADE,
    version               INTEGER NOT NULL,
    created_at            TEXT NOT NULL,
    reason                TEXT NOT NULL,
    silenced_ranges       TEXT NOT NULL,
    revoked_recording_ids TEXT NOT NULL,
    byte_size             INTEGER NOT NULL,
    UNIQUE (programme_id, version)
);

CREATE INDEX IF NOT EXISTS ix_versions_programme
    ON programme_versions(programme_id, version);

CREATE TABLE IF NOT EXISTS revocations (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    recording_id TEXT NOT NULL UNIQUE REFERENCES recordings(id),
    created_at   TEXT NOT NULL
);

-- On-demand WAV verification results.  Rows are created lazily, only when a
-- recording is actually used by a draft selection or a publish; opening an
-- existing database never scans media files.  A row, including a failed one,
-- is reusable across process restarts.
CREATE TABLE IF NOT EXISTS recording_verifications (
    recording_id        TEXT PRIMARY KEY REFERENCES recordings(id),
    status              TEXT NOT NULL CHECK (status IN ('valid', 'invalid')),
    verified_frame_count INTEGER,
    verified_data_offset INTEGER,
    verified_data_length INTEGER,
    reason              TEXT NOT NULL,
    checked_at          TEXT NOT NULL
);
"""


class Database:
    """Small connection factory with explicit transaction helpers.

    A connection is opened per unit of work, which keeps the service safe
    under FastAPI's thread pool.  WAL mode plus ``busy_timeout`` allows
    concurrent readers while a writer is active.
    """

    def __init__(self, path: Path):
        self.path = Path(path)
        self._schema_lock = threading.Lock()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self.path, timeout=30.0, isolation_level=None
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 30000")
        return conn

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._schema_lock:
            conn = self._connect()
            try:
                conn.execute("PRAGMA journal_mode = WAL")
                conn.execute("PRAGMA synchronous = NORMAL")
                conn.executescript(SCHEMA)
            finally:
                conn.close()

    @contextlib.contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextlib.contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            else:
                conn.execute("COMMIT")
        finally:
            conn.close()
