"""Virtual programme files, byte-range reconstruction and resume snapshots.

A published programme is never materialised as a WAV.  Instead the file is a
deterministic 44-byte canonical header followed by the concatenated audio
frames of the programme's selections.  For a given version, every selection
that references a revoked-and-silenced recording contributes a run of zero
bytes of identical length.  This makes both the header and the audio payload
safely sliceable at arbitrary byte offsets, lets a listener patch an existing
partial download in place, and lets the resume endpoint read only the source
frames its response body actually needs.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from . import intervals
from .db import Database
from .errors import ConflictError, NotFoundError, StorageError, ValidationError
from .wav import BLOCK_ALIGN, HEADER_SIZE, build_canonical_header

ZERO_BLOCK = b"\x00" * 65536


@dataclass(frozen=True)
class Segment:
    """A byte range of the virtual programme file."""

    virtual_start: int
    length: int
    source_path: Path | None  # None means zero-fill (silence)
    source_offset: int

    @property
    def virtual_end(self) -> int:
        return self.virtual_start + self.length

    @property
    def is_silence(self) -> bool:
        return self.source_path is None


@dataclass(frozen=True)
class ProgrammeLayout:
    programme_id: str
    version: int
    pcm_bytes: int
    byte_size: int
    header: bytes
    segments: tuple[Segment, ...]

    def segment_at(self, offset: int) -> Segment | None:
        for segment in self.segments:
            if segment.virtual_start <= offset < segment.virtual_end:
                return segment
        return None


class ProgrammeReader:
    def __init__(self, db: Database, media_root: Path):
        self.db = db
        self.media_root = Path(media_root).resolve()

    def _resolve(self, relative_path: str) -> Path:
        candidate = (self.media_root / relative_path).resolve()
        if candidate != self.media_root and self.media_root not in candidate.parents:
            raise StorageError("recording path escapes the media root")
        return candidate

    # ------------------------------------------------------------------
    # Layout construction
    # ------------------------------------------------------------------
    def _build_layout(
        self, conn: sqlite3.Connection, programme_id: str, version: int
    ) -> ProgrammeLayout:
        programme = conn.execute(
            "SELECT id, status, pcm_bytes, byte_size FROM programmes "
            "WHERE id = ?",
            (programme_id,),
        ).fetchone()
        if programme is None:
            raise NotFoundError(f"programme {programme_id!r} was not found")
        if programme["status"] != "published":
            raise ConflictError("programme is not published")

        version_row = conn.execute(
            "SELECT version, silenced_ranges, revoked_recording_ids "
            "FROM programme_versions "
            "WHERE programme_id = ? AND version = ?",
            (programme_id, version),
        ).fetchone()
        if version_row is None:
            latest = conn.execute(
                "SELECT MAX(version) AS v FROM programme_versions "
                "WHERE programme_id = ?",
                (programme_id,),
            ).fetchone()
            raise NotFoundError(
                f"version {version} does not exist for programme "
                f"{programme_id!r}",
                details={"current_version": latest["v"]},
            )
        silenced_ids = set(
            json.loads(version_row["revoked_recording_ids"])
        )

        selections = conn.execute(
            "SELECT s.position, s.recording_id, s.byte_offset, s.byte_length, "
            "r.relative_path "
            "FROM selections s JOIN recordings r ON r.id = s.recording_id "
            "WHERE s.programme_id = ? ORDER BY s.position",
            (programme_id,),
        ).fetchall()

        pcm_bytes = int(programme["pcm_bytes"])
        segments: list[Segment] = []
        cursor = HEADER_SIZE
        for selection in selections:
            length = int(selection["byte_length"])
            if selection["recording_id"] in silenced_ids:
                source_path = None
                source_offset = 0
            else:
                source_path = self._resolve(selection["relative_path"])
                source_offset = int(selection["byte_offset"])
            segments.append(
                Segment(
                    virtual_start=cursor,
                    length=length,
                    source_path=source_path,
                    source_offset=source_offset,
                )
            )
            cursor += length

        if cursor != HEADER_SIZE + pcm_bytes:
            raise StorageError("programme layout is inconsistent")

        return ProgrammeLayout(
            programme_id=programme_id,
            version=int(version_row["version"]),
            pcm_bytes=pcm_bytes,
            byte_size=HEADER_SIZE + pcm_bytes,
            header=build_canonical_header(pcm_bytes),
            segments=tuple(segments),
        )

    def load_layout(self, programme_id: str, version: int) -> ProgrammeLayout:
        with self.db.read() as conn:
            conn.execute("BEGIN")
            try:
                layout = self._build_layout(conn, programme_id, version)
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
            return layout

    # ------------------------------------------------------------------
    # Resume snapshot (single read transaction)
    # ------------------------------------------------------------------
    def resume_snapshot(
        self,
        programme_id: str,
        held_version: int,
        prefix_bytes: int,
    ) -> tuple[ProgrammeLayout, dict]:
        """Resolve the patch set and the next bytes against one version.

        Everything is read inside a single SQLite transaction, so a licence
        withdrawal that lands concurrently can never make the reported zero
        ranges and the returned body disagree about the version.
        """

        if held_version < 0:
            raise ValidationError("version must be >= 0")
        if prefix_bytes < 0:
            raise ValidationError("received_prefix_bytes must be >= 0")
        if held_version == 0 and prefix_bytes != 0:
            raise ValidationError(
                "a listener without a version cannot have received bytes"
            )

        with self.db.read() as conn:
            conn.execute("BEGIN")
            try:
                programme = conn.execute(
                    "SELECT id, status, current_version, byte_size "
                    "FROM programmes WHERE id = ?",
                    (programme_id,),
                ).fetchone()
                if programme is None:
                    raise NotFoundError(
                        f"programme {programme_id!r} was not found"
                    )
                if programme["status"] != "published":
                    raise ConflictError("programme is not published")
                current_version = int(programme["current_version"])
                file_size = int(programme["byte_size"])
                if held_version > current_version:
                    raise ConflictError(
                        "the supplied version is newer than the published "
                        "version",
                        details={"current_version": current_version},
                    )
                if prefix_bytes > file_size:
                    raise ValidationError(
                        "received_prefix_bytes exceeds the programme size",
                        details={"byte_size": file_size},
                    )

                current_ranges = self._version_ranges(
                    conn, programme_id, current_version
                )
                held_ranges = (
                    self._version_ranges(conn, programme_id, held_version)
                    if held_version > 0
                    else []
                )
                layout = self._build_layout(
                    conn, programme_id, current_version
                )
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")

        newly_silenced = intervals.subtract(current_ranges, held_ranges)
        visible = intervals.clip(newly_silenced, 0, prefix_bytes)
        meta = {
            "programme_id": programme_id,
            "held_version": held_version,
            "current_version": current_version,
            "file_size": file_size,
            "received_prefix_bytes": prefix_bytes,
            "zero_ranges": [(s, e) for s, e in visible],
            "silenced_ranges": [(s, e) for s, e in current_ranges],
        }
        return layout, meta

    @staticmethod
    def _version_ranges(
        conn: sqlite3.Connection, programme_id: str, version: int
    ) -> list[tuple[int, int]]:
        row = conn.execute(
            "SELECT silenced_ranges FROM programme_versions "
            "WHERE programme_id = ? AND version = ?",
            (programme_id, version),
        ).fetchone()
        if row is None:
            raise NotFoundError(
                f"version {version} does not exist for programme "
                f"{programme_id!r}"
            )
        return intervals.normalize(
            tuple(r) for r in json.loads(row["silenced_ranges"])
        )

    # ------------------------------------------------------------------
    # Byte reading
    # ------------------------------------------------------------------
    def iter_range(
        self, layout: ProgrammeLayout, start: int, end: int
    ) -> Iterator[bytes]:
        """Yield virtual bytes ``[start, end)`` of the programme file.

        Only overlapping source frames are read from disk; silence is
        generated without touching any recording file.
        """

        if start < 0 or end > layout.byte_size or start > end:
            raise ValueError("byte range out of bounds")
        if start == end:
            return

        cursor = start
        if cursor < HEADER_SIZE:
            stop = min(end, HEADER_SIZE)
            yield layout.header[cursor:stop]
            cursor = stop

        while cursor < end:
            segment = layout.segment_at(cursor)
            if segment is None:
                raise StorageError("no segment covers the requested offset")
            within = cursor - segment.virtual_start
            take = min(end, segment.virtual_end) - cursor
            if segment.is_silence:
                remaining = take
                while remaining:
                    n = min(remaining, len(ZERO_BLOCK))
                    yield ZERO_BLOCK[:n]
                    remaining -= n
            else:
                yield from self._read_source(
                    segment.source_path,
                    segment.source_offset + within,
                    take,
                )
            cursor += take

    @staticmethod
    def _read_source(path: Path, offset: int, length: int) -> Iterator[bytes]:
        try:
            with open(path, "rb") as fp:
                fp.seek(offset)
                remaining = length
                while remaining:
                    chunk = fp.read(min(remaining, 1024 * 1024))
                    if not chunk:
                        raise StorageError(
                            "recording file is shorter than expected"
                        )
                    remaining -= len(chunk)
                    yield chunk
        except FileNotFoundError as exc:
            raise StorageError(
                f"recording file is missing: {path.name}"
            ) from exc

    def read_bytes(
        self, layout: ProgrammeLayout, start: int, end: int
    ) -> bytes:
        return b"".join(self.iter_range(layout, start, end))

    def read_frames(
        self, layout: ProgrammeLayout, frame_index: int, frame_count: int
    ) -> bytes:
        start = HEADER_SIZE + frame_index * BLOCK_ALIGN
        end = start + frame_count * BLOCK_ALIGN
        return self.read_bytes(layout, start, end)
