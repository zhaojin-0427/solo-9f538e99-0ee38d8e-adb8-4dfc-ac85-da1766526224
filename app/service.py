"""Business logic for recordings, programmes, publishing and revocation."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

from . import intervals
from .db import Database
from .errors import ConflictError, NotFoundError, ValidationError
from .storage import RecordingStorage
from .verification import RecordingVerifier, VerificationResult
from .wav import HEADER_SIZE, MAX_PCM_BYTES

PROGRAMME_HEADER_SIZE = HEADER_SIZE


def _verification_details(verification: VerificationResult) -> dict:
    return {
        "status": verification.status,
        "frame_count": verification.frame_count,
        "data_offset": verification.data_offset,
        "data_length": verification.data_length,
        "reason": verification.reason,
        "checked_at": verification.checked_at,
    }


def utcnow() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


@dataclass(frozen=True)
class SelectionInput:
    recording_id: str
    start_sample: int
    end_sample: int


@dataclass(frozen=True)
class RecordingRecord:
    id: str
    original_filename: str
    relative_path: str
    sha256: str
    sample_rate: int
    channels: int
    bits_per_sample: int
    block_align: int
    data_offset: int
    data_length: int
    frame_count: int
    file_size: int
    uploaded_bytes: int
    created_at: str
    revoked_at: str | None

    @classmethod
    def from_row(cls, row) -> "RecordingRecord":
        return cls(
            id=row["id"],
            original_filename=row["original_filename"],
            relative_path=row["relative_path"],
            sha256=row["sha256"],
            sample_rate=row["sample_rate"],
            channels=row["channels"],
            bits_per_sample=row["bits_per_sample"],
            block_align=row["block_align"],
            data_offset=row["data_offset"],
            data_length=row["data_length"],
            frame_count=row["frame_count"],
            file_size=row["file_size"],
            uploaded_bytes=row["uploaded_bytes"],
            created_at=row["created_at"],
            revoked_at=row["revoked_at"],
        )

    @property
    def revoked(self) -> bool:
        return self.revoked_at is not None


class ArchiveService:
    def __init__(
        self,
        db: Database,
        storage: RecordingStorage,
        media_root: Path,
        verifier: RecordingVerifier,
    ):
        self.db = db
        self.storage = storage
        self.media_root = Path(media_root)
        self.verifier = verifier

    # ------------------------------------------------------------------
    # Recordings
    # ------------------------------------------------------------------
    def create_recording(self, upload, filename: str) -> RecordingRecord:
        relative_path, sha256, uploaded_bytes, info = self.storage.store_upload(
            upload
        )
        recording_id = uuid.uuid4().hex
        created_at = utcnow()
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO recordings (
                    id, original_filename, relative_path, sha256,
                    sample_rate, channels, bits_per_sample, block_align,
                    data_offset, data_length, frame_count, file_size,
                    uploaded_bytes, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    recording_id,
                    filename or "upload.wav",
                    relative_path,
                    sha256,
                    info.sample_rate,
                    info.channels,
                    info.bits_per_sample,
                    info.block_align,
                    info.data_offset,
                    info.data_length,
                    info.frame_count,
                    info.file_size,
                    uploaded_bytes,
                    created_at,
                ),
            )
            # The file was just parsed under the strict intersection rule, so
            # its verification result is immediately trustworthy and cached.
            conn.execute(
                """
                INSERT INTO recording_verifications (
                    recording_id, status, verified_frame_count,
                    verified_data_offset, verified_data_length,
                    reason, checked_at
                ) VALUES (?, 'valid', ?, ?, ?, 'ok', ?)
                """,
                (
                    recording_id,
                    info.frame_count,
                    info.data_offset,
                    info.data_length,
                    created_at,
                ),
            )
        return self.get_recording(recording_id)

    def get_recording(self, recording_id: str) -> RecordingRecord:
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT * FROM recordings WHERE id = ?", (recording_id,)
            ).fetchone()
        if row is None:
            raise NotFoundError(f"recording {recording_id!r} was not found")
        return RecordingRecord.from_row(row)

    def get_recording_verification(
        self, recording_id: str
    ) -> VerificationResult | None:
        """Cached verification only; never triggers a disk scan."""

        return self.verifier.cached(recording_id)

    def list_recordings(self) -> list[RecordingRecord]:
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT * FROM recordings ORDER BY created_at DESC, id"
            ).fetchall()
        return [RecordingRecord.from_row(row) for row in rows]

    def revoke_recording(self, recording_id: str) -> dict:
        """Withdraw a recording's licence and publish new programme versions.

        Every published programme that uses the recording gets a new immutable
        version in which all of its selections from the recording are replaced
        by an equal-length run of zero bytes.  Byte offsets never move, so a
        listener's partial download can be patched in place and resumed.
        """

        revoked_at = utcnow()
        affected: list[dict] = []
        with self.db.transaction() as conn:
            recording = conn.execute(
                "SELECT * FROM recordings WHERE id = ?", (recording_id,)
            ).fetchone()
            if recording is None:
                raise NotFoundError(
                    f"recording {recording_id!r} was not found"
                )
            if recording["revoked_at"] is not None:
                raise ConflictError(
                    f"recording {recording_id!r} is already revoked"
                )

            conn.execute(
                "UPDATE recordings SET revoked_at = ? WHERE id = ?",
                (revoked_at, recording_id),
            )
            conn.execute(
                "INSERT INTO revocations (recording_id, created_at) "
                "VALUES (?, ?)",
                (recording_id, revoked_at),
            )

            programme_rows = conn.execute(
                """
                SELECT DISTINCT p.id, p.current_version, p.pcm_bytes
                FROM programmes p
                JOIN selections s ON s.programme_id = p.id
                WHERE p.status = 'published' AND s.recording_id = ?
                ORDER BY p.id
                """,
                (recording_id,),
            ).fetchall()

            for programme in programme_rows:
                previous_version = int(programme["current_version"])
                version_row = conn.execute(
                    "SELECT silenced_ranges, revoked_recording_ids "
                    "FROM programme_versions "
                    "WHERE programme_id = ? AND version = ?",
                    (programme["id"], previous_version),
                ).fetchone()
                if version_row is None:  # pragma: no cover - data invariant
                    raise ConflictError(
                        "published programme has no current version record"
                    )
                old_ranges = json.loads(version_row["silenced_ranges"])
                old_ids = json.loads(version_row["revoked_recording_ids"])

                selection_rows = conn.execute(
                    "SELECT position, byte_length FROM selections "
                    "WHERE programme_id = ? AND recording_id = ? "
                    "ORDER BY position",
                    (programme["id"], recording_id),
                ).fetchall()

                # Compute absolute virtual-file ranges for this recording.
                cursor = PROGRAMME_HEADER_SIZE
                targets: list[tuple[int, int]] = []
                all_rows = conn.execute(
                    "SELECT position, byte_length, recording_id "
                    "FROM selections WHERE programme_id = ? "
                    "ORDER BY position",
                    (programme["id"],),
                ).fetchall()
                target_positions = {
                    row["position"] for row in selection_rows
                }
                for row in all_rows:
                    start = cursor
                    cursor += int(row["byte_length"])
                    if row["position"] in target_positions:
                        targets.append((start, cursor))

                new_ranges = intervals.normalize(
                    list(old_ranges) + targets
                )
                new_ids = sorted(set(old_ids) | {recording_id})
                new_version = previous_version + 1
                conn.execute(
                    """
                    INSERT INTO programme_versions (
                        programme_id, version, created_at, reason,
                        silenced_ranges, revoked_recording_ids, byte_size
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        programme["id"],
                        new_version,
                        revoked_at,
                        f"licence withdrawn for recording {recording_id}",
                        json.dumps([list(r) for r in new_ranges]),
                        json.dumps(new_ids),
                        PROGRAMME_HEADER_SIZE + int(programme["pcm_bytes"]),
                    ),
                )
                conn.execute(
                    "UPDATE programmes SET current_version = ? WHERE id = ?",
                    (new_version, programme["id"]),
                )
                affected.append(
                    {
                        "programme_id": programme["id"],
                        "previous_version": previous_version,
                        "new_version": new_version,
                    }
                )

        return {
            "recording_id": recording_id,
            "revoked_at": revoked_at,
            "affected_programmes": affected,
        }

    # ------------------------------------------------------------------
    # Programmes
    # ------------------------------------------------------------------
    def create_programme(
        self, title: str, selections: Sequence[SelectionInput]
    ) -> dict:
        if not title or not title.strip():
            raise ValidationError("title must be a non-empty string")
        if not selections:
            raise ValidationError("a programme needs at least one selection")
        programme_id = uuid.uuid4().hex
        created_at = utcnow()
        # WAV verification reads files and must happen outside the write
        # transaction so a stuck file cannot block unrelated programmes.
        prepared = self._resolve_selections(selections)
        with self.db.transaction() as conn:
            self._assert_recording_states(conn, prepared)
            conn.execute(
                """
                INSERT INTO programmes (
                    id, title, status, created_at, current_version,
                    total_frames, pcm_bytes, byte_size
                ) VALUES (?, ?, 'draft', ?, 0, ?, ?, ?)
                """,
                (
                    programme_id,
                    title,
                    created_at,
                    sum(s["frames"] for s in prepared),
                    sum(s["byte_length"] for s in prepared),
                    PROGRAMME_HEADER_SIZE
                    + sum(s["byte_length"] for s in prepared),
                ),
            )
            for position, selection in enumerate(prepared):
                conn.execute(
                    """
                    INSERT INTO selections (
                        programme_id, position, recording_id,
                        start_sample, end_sample, byte_offset, byte_length
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        programme_id,
                        position,
                        selection["recording_id"],
                        selection["start_sample"],
                        selection["end_sample"],
                        selection["byte_offset"],
                        selection["byte_length"],
                    ),
                )
        return self.get_programme(programme_id)

    def replace_selections(
        self, programme_id: str, selections: Sequence[SelectionInput]
    ) -> dict:
        if not selections:
            raise ValidationError("a programme needs at least one selection")
        prepared = self._resolve_selections(selections)
        with self.db.transaction() as conn:
            programme = conn.execute(
                "SELECT * FROM programmes WHERE id = ?", (programme_id,)
            ).fetchone()
            if programme is None:
                raise NotFoundError(
                    f"programme {programme_id!r} was not found"
                )
            if programme["status"] != "draft":
                raise ConflictError(
                    "a published programme's selections are fixed"
                )
            self._assert_recording_states(conn, prepared)
            conn.execute(
                "DELETE FROM selections WHERE programme_id = ?",
                (programme_id,),
            )
            for position, selection in enumerate(prepared):
                conn.execute(
                    """
                    INSERT INTO selections (
                        programme_id, position, recording_id,
                        start_sample, end_sample, byte_offset, byte_length
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        programme_id,
                        position,
                        selection["recording_id"],
                        selection["start_sample"],
                        selection["end_sample"],
                        selection["byte_offset"],
                        selection["byte_length"],
                    ),
                )
            total = sum(s["byte_length"] for s in prepared)
            conn.execute(
                "UPDATE programmes SET total_frames = ?, pcm_bytes = ?, "
                "byte_size = ? WHERE id = ?",
                (
                    sum(s["frames"] for s in prepared),
                    total,
                    PROGRAMME_HEADER_SIZE + total,
                    programme_id,
                ),
            )
        return self.get_programme(programme_id)

    def _resolve_selections(
        self, selections: Sequence[SelectionInput]
    ) -> list[dict]:
        """Validate selections against the *verified* playable frame count.

        Every recording referenced here is verified on demand (cached after
        the first check).  Disk reads happen before any write transaction is
        opened.
        """

        prepared: list[dict] = []
        # Fetch rows up front so a missing recording is still a 404 and each
        # WAV is verified at most once per request.
        rows: dict[str, tuple[object, VerificationResult]] = {}
        unique_ids: list[str] = []
        for selection in selections:
            if selection.recording_id not in unique_ids:
                unique_ids.append(selection.recording_id)
        for recording_id in unique_ids:
            with self.db.read() as conn:
                row = conn.execute(
                    "SELECT * FROM recordings WHERE id = ?",
                    (recording_id,),
                ).fetchone()
            if row is None:
                raise NotFoundError(
                    f"recording {recording_id!r} was not found"
                )
            if row["revoked_at"] is not None:
                raise ConflictError(
                    f"recording {recording_id!r} has been revoked"
                )
            # Disk I/O happens after the read connection is closed.
            verification = self.verifier.ensure_verified(row)
            if not verification.valid:
                raise ConflictError(
                    f"recording {recording_id!r} cannot be used: "
                    f"{verification.reason}",
                    details={
                        "recording_id": recording_id,
                        "verification": _verification_details(verification),
                    },
                )
            rows[recording_id] = (row, verification)

        for selection in selections:
            row, verification = rows[selection.recording_id]
            start = int(selection.start_sample)
            end = int(selection.end_sample)
            frame_count = int(verification.frame_count)
            if start < 0:
                raise ValidationError("start_sample must be >= 0")
            if end <= start:
                raise ValidationError(
                    "end_sample must be greater than start_sample "
                    "(the range is half-open)"
                )
            if end > frame_count:
                raise ValidationError(
                    f"selection exceeds playable recording length: "
                    f"end_sample={end} but recording "
                    f"{selection.recording_id!r} has {frame_count} "
                    "playable frames after data/RIFF/file intersection",
                    details={
                        "recording_id": selection.recording_id,
                        "playable_frame_count": frame_count,
                        "start_sample": start,
                        "end_sample": end,
                    },
                )
            block_align = int(row["block_align"])
            prepared.append(
                {
                    "recording_id": selection.recording_id,
                    "start_sample": start,
                    "end_sample": end,
                    "frames": end - start,
                    "byte_offset": int(verification.data_offset)
                    + start * block_align,
                    "byte_length": (end - start) * block_align,
                }
            )
        return prepared

    @staticmethod
    def _assert_recording_states(conn, prepared: Sequence[dict]) -> None:
        """Cheap in-transaction re-check of the rows resolved earlier."""

        for selection in prepared:
            row = conn.execute(
                "SELECT revoked_at FROM recordings WHERE id = ?",
                (selection["recording_id"],),
            ).fetchone()
            if row is None:  # pragma: no cover - existence checked earlier
                raise NotFoundError(
                    f"recording {selection.recording_id!r} was not found"
                )
            if row["revoked_at"] is not None:
                raise ConflictError(
                    f"recording {selection.recording_id!r} has been revoked"
                )

    def publish_programme(self, programme_id: str) -> dict:
        # Verification (which may read WAV files) is completed before the
        # write transaction so a blocked file never stalls unrelated
        # publishes or downloads.  No row is mutated until every check has
        # passed, so a rejected publish leaves the draft exactly as it was.
        with self.db.read() as conn:
            programme = conn.execute(
                "SELECT * FROM programmes WHERE id = ?", (programme_id,)
            ).fetchone()
            if programme is None:
                raise NotFoundError(
                    f"programme {programme_id!r} was not found"
                )
            if programme["status"] != "draft":
                raise ConflictError("programme is already published")
            selection_rows = conn.execute(
                "SELECT position, recording_id, start_sample, end_sample, "
                "byte_offset, byte_length FROM selections "
                "WHERE programme_id = ? ORDER BY position",
                (programme_id,),
            ).fetchall()
            if not selection_rows:
                raise ValidationError(
                    "a programme needs at least one selection"
                )
            revoked = conn.execute(
                """
                SELECT DISTINCT s.recording_id FROM selections s
                JOIN recordings r ON r.id = s.recording_id
                WHERE s.programme_id = ? AND r.revoked_at IS NOT NULL
                """,
                (programme_id,),
            ).fetchall()
            if revoked:
                raise ConflictError(
                    "cannot publish a programme that uses revoked recordings",
                    details={
                        "revoked_recording_ids": [
                            row["recording_id"] for row in revoked
                        ]
                    },
                )
            recording_ids = list(
                dict.fromkeys(row["recording_id"] for row in selection_rows)
            )
            recording_rows = {
                rid: conn.execute(
                    "SELECT * FROM recordings WHERE id = ?", (rid,)
                ).fetchone()
                for rid in recording_ids
            }

        # All disk-backed verification happens after the read connection has
        # been returned, so one blocked file cannot hold a database
        # connection or stall unrelated requests.
        verification_by_id: dict[str, VerificationResult] = {}
        for rid, recording in recording_rows.items():
            verification = self.verifier.ensure_verified(recording)
            verification_by_id[rid] = verification
            if not verification.valid:
                offending = next(
                    row for row in selection_rows if row["recording_id"] == rid
                )
                raise ConflictError(
                    f"recording {rid!r} cannot be published: "
                    f"{verification.reason}",
                    details={
                        "recording_id": rid,
                        "selection_position": offending["position"],
                        "verification": _verification_details(verification),
                    },
                )

        for row in selection_rows:
            self._assert_selection_within_recording(
                row,
                recording_rows[row["recording_id"]],
                verification_by_id[row["recording_id"]],
            )

        published_at = utcnow()
        with self.db.transaction() as conn:
            # Re-read inside the write transaction.  BEGIN IMMEDIATE makes
            # this block mutually exclusive with a concurrent selection
            # replacement, so the rows validated here are exactly the ones
            # that get frozen.  Only cached verification results are used
            # (no disk I/O inside a transaction); every recording this draft
            # references was verified in the read phase above.
            locked = conn.execute(
                "SELECT status FROM programmes WHERE id = ?",
                (programme_id,),
            ).fetchone()
            if locked is None:  # pragma: no cover - existence checked above
                raise NotFoundError(
                    f"programme {programme_id!r} was not found"
                )
            if locked["status"] != "draft":
                raise ConflictError("programme is already published")
            locked_selections = conn.execute(
                "SELECT position, recording_id, start_sample, end_sample, "
                "byte_offset, byte_length FROM selections "
                "WHERE programme_id = ? ORDER BY position",
                (programme_id,),
            ).fetchall()
            for row in locked_selections:
                rid = row["recording_id"]
                recording = conn.execute(
                    "SELECT * FROM recordings WHERE id = ?", (rid,)
                ).fetchone()
                if recording is None:  # pragma: no cover - FK enforced
                    raise NotFoundError(
                        f"recording {rid!r} was not found"
                    )
                if recording["revoked_at"] is not None:
                    raise ConflictError(
                        "cannot publish a programme that uses revoked "
                        "recordings",
                        details={"revoked_recording_ids": [rid]},
                    )
                cached = self.verifier.cached(rid)
                if cached is None or not cached.valid:
                    raise ConflictError(
                        "the programme's selections changed before publish; "
                        "retry the publish to re-verify the recordings",
                        details={"recording_id": rid},
                    )
                self._assert_selection_within_recording(
                    row, recording, cached
                )

            selections = conn.execute(
                "SELECT recording_id, byte_length FROM selections "
                "WHERE programme_id = ? ORDER BY position",
                (programme_id,),
            ).fetchall()
            pcm_bytes = sum(int(row["byte_length"]) for row in selections)
            if pcm_bytes > MAX_PCM_BYTES:
                raise ValidationError(
                    "programme is too large for a canonical WAV file"
                )
            conn.execute(
                "UPDATE programmes SET status = 'published', "
                "published_at = ?, current_version = 1, pcm_bytes = ?, "
                "byte_size = ? WHERE id = ?",
                (
                    published_at,
                    pcm_bytes,
                    PROGRAMME_HEADER_SIZE + pcm_bytes,
                    programme_id,
                ),
            )
            conn.execute(
                """
                INSERT INTO programme_versions (
                    programme_id, version, created_at, reason,
                    silenced_ranges, revoked_recording_ids, byte_size
                ) VALUES (?, 1, ?, 'published', '[]', '[]', ?)
                """,
                (
                    programme_id,
                    published_at,
                    PROGRAMME_HEADER_SIZE + pcm_bytes,
                ),
            )
        return self.get_programme(programme_id)

    @staticmethod
    def _assert_selection_within_recording(
        selection_row, recording_row, verification: VerificationResult
    ) -> None:
        """Reject a draft selection whose frames are not fully playable.

        This is the gate for drafts created before the strict intersection
        rule: the draft itself is preserved, and the error names both the
        recording and the offending selection.
        """

        rid = selection_row["recording_id"]
        position = int(selection_row["position"])
        start = int(selection_row["start_sample"])
        end = int(selection_row["end_sample"])
        frame_count = int(verification.frame_count)
        data_offset = int(verification.data_offset)
        data_length = int(verification.data_length)
        block_align = int(recording_row["block_align"])

        problems = []
        if start < 0 or end <= start:
            problems.append("degenerate sample range")
        if end > frame_count:
            problems.append(
                f"end_sample={end} exceeds playable frame count "
                f"{frame_count}"
            )
        byte_end = int(selection_row["byte_offset"]) + int(
            selection_row["byte_length"]
        )
        if (
            int(selection_row["byte_offset"]) < data_offset
            or byte_end > data_offset + data_length
        ):
            problems.append(
                f"byte range "
                f"[{selection_row['byte_offset']}, {byte_end}) falls "
                f"outside the verified data payload "
                f"[{data_offset}, {data_offset + data_length})"
            )
        if problems:
            raise ValidationError(
                f"selection at position {position} of recording {rid!r} is "
                "out of bounds: " + "; ".join(problems),
                details={
                    "programme_selection_position": position,
                    "recording_id": rid,
                    "start_sample": start,
                    "end_sample": end,
                    "playable_frame_count": frame_count,
                    "verified_data_offset": data_offset,
                    "verified_data_length": data_length,
                    "block_align": block_align,
                },
            )

    # ------------------------------------------------------------------
    # Read models
    # ------------------------------------------------------------------
    def get_programme(self, programme_id: str) -> dict:
        with self.db.read() as conn:
            programme = conn.execute(
                "SELECT * FROM programmes WHERE id = ?", (programme_id,)
            ).fetchone()
            if programme is None:
                raise NotFoundError(
                    f"programme {programme_id!r} was not found"
                )
            selections = conn.execute(
                """
                SELECT s.position, s.recording_id, s.start_sample,
                       s.end_sample, s.byte_offset, s.byte_length,
                       r.original_filename
                FROM selections s JOIN recordings r ON r.id = s.recording_id
                WHERE s.programme_id = ? ORDER BY s.position
                """,
                (programme_id,),
            ).fetchall()
            silenced_ids: set[str] = set()
            if programme["current_version"] > 0:
                version = conn.execute(
                    "SELECT revoked_recording_ids FROM programme_versions "
                    "WHERE programme_id = ? AND version = ?",
                    (programme_id, programme["current_version"]),
                ).fetchone()
                if version is not None:
                    silenced_ids = set(
                        json.loads(version["revoked_recording_ids"])
                    )
            version_rows = conn.execute(
                "SELECT * FROM programme_versions WHERE programme_id = ? "
                "ORDER BY version",
                (programme_id,),
            ).fetchall()

        total_frames = int(programme["total_frames"])
        return {
            "id": programme["id"],
            "title": programme["title"],
            "status": programme["status"],
            "created_at": programme["created_at"],
            "published_at": programme["published_at"],
            "current_version": int(programme["current_version"]),
            "total_frames": total_frames,
            "duration_seconds": total_frames / 48_000,
            "pcm_bytes": int(programme["pcm_bytes"]),
            "byte_size": int(programme["byte_size"]),
            "selections": [
                {
                    "position": row["position"],
                    "recording_id": row["recording_id"],
                    "original_filename": row["original_filename"],
                    "start_sample": row["start_sample"],
                    "end_sample": row["end_sample"],
                    "byte_offset": row["byte_offset"],
                    "byte_length": row["byte_length"],
                    "silenced": row["recording_id"] in silenced_ids,
                }
                for row in selections
            ],
            "versions": [
                {
                    "version": row["version"],
                    "created_at": row["created_at"],
                    "reason": row["reason"],
                    "silenced_ranges": json.loads(row["silenced_ranges"]),
                    "revoked_recording_ids": json.loads(
                        row["revoked_recording_ids"]
                    ),
                    "byte_size": row["byte_size"],
                }
                for row in version_rows
            ],
        }

    def list_programmes(self) -> list[dict]:
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT id FROM programmes ORDER BY created_at DESC, id"
            ).fetchall()
        return [self.get_programme(row["id"]) for row in rows]
