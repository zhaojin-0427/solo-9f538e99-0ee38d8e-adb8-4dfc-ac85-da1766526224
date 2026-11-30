"""On-demand verification of stored WAV recordings.

Legacy recordings may predate the strict three-way (data chunk / RIFF
container / physical file) intersection rule, so nothing is scanned when an
existing database is opened.  A recording is checked only when a draft
selection or a publish actually needs its true frame count.  The outcome --
including failure -- is persisted in ``recording_verifications`` and reused
across restarts.

Disk access happens outside any SQLite transaction and is serialised per
recording, so one unreadable or stuck file can only block callers waiting on
that same recording; publishing and downloading unrelated programmes
continues unaffected.
"""

from __future__ import annotations

import hashlib
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .db import Database
from .errors import ArchiveError, MediaFormatError
from .storage import RecordingStorage
from .wav import parse_wav_path


def _utcnow() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


@dataclass(frozen=True)
class VerificationResult:
    recording_id: str
    status: str  # "valid" | "invalid"
    frame_count: int | None
    data_offset: int | None
    data_length: int | None
    reason: str
    checked_at: str

    @property
    def valid(self) -> bool:
        return self.status == "valid"

    @classmethod
    def from_row(cls, row) -> "VerificationResult":
        return cls(
            recording_id=row["recording_id"],
            status=row["status"],
            frame_count=row["verified_frame_count"],
            data_offset=row["verified_data_offset"],
            data_length=row["verified_data_length"],
            reason=row["reason"],
            checked_at=row["checked_at"],
        )


class RecordingVerifier:
    """Lazily re-checks stored WAVs and caches the outcome in SQLite."""

    def __init__(self, db: Database, storage: RecordingStorage):
        self.db = db
        self.storage = storage
        # One lock per recording: a blocked read of one file never stalls
        # work on any other recording.
        self._locks_guard = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}

    def _lock_for(self, recording_id: str) -> threading.Lock:
        with self._locks_guard:
            lock = self._locks.get(recording_id)
            if lock is None:
                lock = threading.Lock()
                self._locks[recording_id] = lock
            return lock

    def cached(self, recording_id: str) -> VerificationResult | None:
        """Return a stored result without touching disk (None if unchecked)."""

        with self.db.read() as conn:
            row = conn.execute(
                "SELECT * FROM recording_verifications WHERE recording_id = ?",
                (recording_id,),
            ).fetchone()
        return VerificationResult.from_row(row) if row is not None else None

    def ensure_verified(
        self, recording_row, *, force: bool = False
    ) -> VerificationResult:
        """Return a usable result, performing the disk check only if needed.

        ``recording_row`` is a sqlite3.Row from the ``recordings`` table.
        The check runs outside a database transaction; only the small result
        insert is transactional.
        """

        recording_id = recording_row["id"]
        if not force:
            cached = self.cached(recording_id)
            if cached is not None:
                return cached

        lock = self._lock_for(recording_id)
        with lock:
            if not force:
                cached = self.cached(recording_id)
                if cached is not None:
                    return cached
            result = self._check_on_disk(recording_row)
            with self.db.transaction() as conn:
                conn.execute(
                    """
                    INSERT INTO recording_verifications (
                        recording_id, status, verified_frame_count,
                        verified_data_offset, verified_data_length,
                        reason, checked_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(recording_id) DO UPDATE SET
                        status = excluded.status,
                        verified_frame_count = excluded.verified_frame_count,
                        verified_data_offset = excluded.verified_data_offset,
                        verified_data_length = excluded.verified_data_length,
                        reason = excluded.reason,
                        checked_at = excluded.checked_at
                    """,
                    (
                        result.recording_id,
                        result.status,
                        result.frame_count,
                        result.data_offset,
                        result.data_length,
                        result.reason,
                        result.checked_at,
                    ),
                )
            return result

    # ------------------------------------------------------------------
    def _check_on_disk(self, recording_row) -> VerificationResult:
        recording_id = recording_row["id"]
        checked_at = _utcnow()
        path = self.storage.resolve(recording_row["relative_path"])

        if not path.is_file():
            return self._invalid(
                recording_id,
                checked_at,
                f"stored WAV file is missing: {path.name}",
            )

        try:
            digest = self._sha256(path)
        except OSError as exc:
            return self._invalid(
                recording_id,
                checked_at,
                f"stored WAV file cannot be read: {exc}",
            )

        if digest != recording_row["sha256"]:
            return self._invalid(
                recording_id,
                checked_at,
                "stored WAV content no longer matches its recorded sha256",
            )

        try:
            info = parse_wav_path(path)
        except MediaFormatError as exc:
            return self._invalid(
                recording_id, checked_at, f"WAV cannot be parsed: {exc.message}"
            )
        except ArchiveError as exc:
            return self._invalid(
                recording_id, checked_at, f"WAV cannot be parsed: {exc.message}"
            )
        except OSError as exc:
            return self._invalid(
                recording_id,
                checked_at,
                f"stored WAV file cannot be read: {exc}",
            )

        # The format contract must still hold; a drift here means the stored
        # metadata cannot be trusted to address the payload.
        for field, actual in (
            ("sample_rate", info.sample_rate),
            ("channels", info.channels),
            ("bits_per_sample", info.bits_per_sample),
            ("block_align", info.block_align),
        ):
            if actual != recording_row[field]:
                return self._invalid(
                    recording_id,
                    checked_at,
                    f"WAV {field} drifted from the recorded metadata",
                )

        reasons = []
        if info.data_offset != recording_row["data_offset"]:
            return self._invalid(
                recording_id,
                checked_at,
                "WAV data offset drifted from the recorded metadata",
            )
        if info.frame_count != recording_row["frame_count"]:
            reasons.append(
                "declared data chunk extends beyond the RIFF container or "
                "the physical file; frame count clamped to the playable "
                "intersection"
            )
        if info.data_length != recording_row["data_length"]:
            reasons.append("recorded data length included non-playable bytes")
        reason = "; ".join(reasons) if reasons else "ok"

        return VerificationResult(
            recording_id=recording_id,
            status="valid",
            frame_count=info.frame_count,
            data_offset=info.data_offset,
            data_length=info.data_length,
            reason=reason,
            checked_at=checked_at,
        )

    @staticmethod
    def _invalid(
        recording_id: str, checked_at: str, reason: str
    ) -> VerificationResult:
        return VerificationResult(
            recording_id=recording_id,
            status="invalid",
            frame_count=None,
            data_offset=None,
            data_length=None,
            reason=reason,
            checked_at=checked_at,
        )

    @staticmethod
    def _sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with open(path, "rb") as fp:
            while True:
                chunk = fp.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
        return digest.hexdigest()


__all__ = ["RecordingVerifier", "VerificationResult"]
