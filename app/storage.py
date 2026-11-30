"""On-disk storage for uploaded recordings.

Files are written to a temporary name, validated, then atomically moved into
place.  The original upload is preserved byte-for-byte; the audio payload is
addressed through the ``data_offset``/``data_length`` recorded in SQLite.
"""

from __future__ import annotations

import hashlib
import os
import uuid
from pathlib import Path
from typing import BinaryIO

from .errors import PayloadTooLargeError, StorageError
from .wav import WavInfo, parse_wav_path


class RecordingStorage:
    def __init__(self, media_root: Path, max_upload_bytes: int):
        self.media_root = Path(media_root)
        self.recordings_dir = self.media_root / "recordings"
        self.incoming_dir = self.media_root / "incoming"
        self.max_upload_bytes = max_upload_bytes

    def initialize(self) -> None:
        self.recordings_dir.mkdir(parents=True, exist_ok=True)
        self.incoming_dir.mkdir(parents=True, exist_ok=True)

    def resolve(self, relative_path: str) -> Path:
        candidate = (self.media_root / relative_path).resolve()
        root = self.media_root.resolve()
        if candidate != root and root not in candidate.parents:
            raise StorageError("recording path escapes the media root")
        return candidate

    def store_upload(self, upload: BinaryIO) -> tuple[str, str, int, WavInfo]:
        """Persist ``upload`` and return (relative_path, sha256, size, info)."""

        self.initialize()
        temp_path = self.incoming_dir / f"{uuid.uuid4().hex}.part"
        digest = hashlib.sha256()
        size = 0
        try:
            with open(temp_path, "wb") as out:
                while True:
                    chunk = upload.read(1024 * 1024)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > self.max_upload_bytes:
                        raise PayloadTooLargeError(
                            "upload exceeds the configured maximum size",
                            details={"max_upload_bytes": self.max_upload_bytes},
                        )
                    digest.update(chunk)
                    out.write(chunk)
                out.flush()
                os.fsync(out.fileno())

            if size == 0:
                from .errors import MediaFormatError

                raise MediaFormatError("uploaded file is empty")

            info = parse_wav_path(temp_path)
            relative = f"recordings/{uuid.uuid4().hex}.wav"
            destination = self.recordings_dir / Path(relative).name
            os.replace(temp_path, destination)
            return relative, digest.hexdigest(), size, info
        except BaseException:
            try:
                temp_path.unlink()
            except FileNotFoundError:
                pass
            raise

    def delete(self, relative_path: str) -> None:
        try:
            self.resolve(relative_path).unlink()
        except FileNotFoundError:
            pass
