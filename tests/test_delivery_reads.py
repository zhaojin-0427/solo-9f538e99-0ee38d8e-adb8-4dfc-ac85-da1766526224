"""Delivery must read only the source frames a response actually needs.

This guards two stated properties:

* programmes are never materialised as a second WAV file;
* a resumed chunk reads only the original audio frames its body uses.
"""

from __future__ import annotations

import base64
import contextlib
import struct

import app.reader as reader_module
from tests.conftest import (
    fetch_full,
    make_wav,
    programme,
    publish,
    resume,
    upload,
)


class ReadTracker:
    def __init__(self):
        self.files: list[str] = []
        self.bytes_read = 0


@contextlib.contextmanager
def track_source_reads(monkeypatch):
    """Wrap ProgrammeReader._read_source to count real source-frame reads."""

    tracker = ReadTracker()
    original = reader_module.ProgrammeReader._read_source

    def tracked(path, offset, length):
        tracker.files.append(path.name)
        for chunk in original(path, offset, length):
            tracker.bytes_read += len(chunk)
            yield chunk

    monkeypatch.setattr(
        reader_module.ProgrammeReader, "_read_source", staticmethod(tracked)
    )
    yield tracker


def test_only_overlapping_recording_files_are_opened(client, monkeypatch):
    a = upload(client, make_wav([1, 2, 3, 4]))
    b = upload(client, make_wav([5, 6, 7, 8]))
    c = upload(client, make_wav([9, 10, 11, 12]))
    prog = programme(
        client,
        "Three",
        [
            {"recording_id": a["id"], "start_sample": 0, "end_sample": 4},
            {"recording_id": b["id"], "start_sample": 0, "end_sample": 4},
            {"recording_id": c["id"], "start_sample": 0, "end_sample": 4},
        ],
    )
    publish(client, prog["id"])

    # A 4-byte window lying entirely inside B's frames (B starts at 44 + 8).
    with track_source_reads(monkeypatch) as tracker:
        response = client.post(
            f"/programmes/{prog['id']}/resume",
            json={
                "version": 1,
                "received_prefix_bytes": 52,
                "max_bytes": 4,
            },
        )
        assert response.status_code == 200

    assert len(tracker.files) == 1, tracker.files
    assert tracker.bytes_read == 4


def test_resume_of_silenced_region_touches_no_recording(client, monkeypatch):
    a = upload(client, make_wav([1, 2, 3, 4, 5, 6]))
    b = upload(client, make_wav([7, 8, 9, 10]))
    prog = programme(
        client,
        "Silenced",
        [
            {"recording_id": a["id"], "start_sample": 0, "end_sample": 6},
            {"recording_id": b["id"], "start_sample": 0, "end_sample": 4},
        ],
    )
    publish(client, prog["id"])
    client.post(f"/recordings/{a['id']}/revoke")

    # Resuming inside the silenced A region must read nothing from disk: the
    # prefix stops at the header (44) so the next 6 bytes are A's frames.
    with track_source_reads(monkeypatch) as tracker:
        state = resume(client, prog["id"], 1, 44, max_bytes=6)
    assert tracker.files == []
    assert base64.b64decode(state["chunk"]["base64"]) == b"\x00" * 6


def test_no_composed_programme_wav_is_written(client, tmp_path):
    a = upload(client, make_wav([1, 2, 3, 4]))
    prog = programme(
        client,
        "NoMaterialise",
        [{"recording_id": a["id"], "start_sample": 0, "end_sample": 4}],
    )
    publish(client, prog["id"])
    fetch_full(client, prog["id"], 1)
    client.post(f"/recordings/{a['id']}/revoke")
    fetch_full(client, prog["id"], 2)

    wav_files = [p for p in (tmp_path / "media").rglob("*") if p.suffix == ".wav"]
    # Exactly the single upload; never a composed programme file.
    assert len(wav_files) == 1
    assert wav_files[0].read_bytes() == make_wav([1, 2, 3, 4])


def test_silence_generation_is_exact_length(client):
    a = upload(client, make_wav([1] * 100))
    prog = programme(
        client,
        "Long",
        [{"recording_id": a["id"], "start_sample": 0, "end_sample": 100}],
    )
    publish(client, prog["id"])
    client.post(f"/recordings/{a['id']}/revoke")
    full = fetch_full(client, prog["id"], 2)
    assert len(full) == 44 + 200
    assert full[44:] == b"\x00" * 200
    assert struct.unpack("<I", full[40:44])[0] == 200
