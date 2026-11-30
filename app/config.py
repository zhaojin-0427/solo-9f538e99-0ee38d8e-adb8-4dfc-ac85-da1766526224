"""Configuration for the community radio archive service."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError as exc:  # pragma: no cover - configuration error
        raise ValueError(f"{name} must be an integer, got {raw!r}") from exc


@dataclass(frozen=True)
class Settings:
    """Runtime settings, all overridable through environment variables."""

    database_path: Path
    media_root: Path
    max_upload_bytes: int = 512 * 1024 * 1024
    max_stream_chunk_bytes: int = 4 * 1024 * 1024

    @classmethod
    def from_env(cls) -> "Settings":
        database_path = Path(
            os.environ.get("RADIO_DB_PATH", "data/radio.db")
        )
        media_root = Path(os.environ.get("RADIO_MEDIA_ROOT", "data/media"))
        return cls(
            database_path=database_path,
            media_root=media_root,
            max_upload_bytes=_env_int(
                "RADIO_MAX_UPLOAD_BYTES", 512 * 1024 * 1024
            ),
            max_stream_chunk_bytes=_env_int(
                "RADIO_MAX_STREAM_CHUNK_BYTES", 4 * 1024 * 1024
            ),
        )
