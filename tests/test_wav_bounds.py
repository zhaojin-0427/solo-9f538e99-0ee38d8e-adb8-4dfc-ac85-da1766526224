"""WAV parsing at the data-chunk / RIFF-container / physical-file boundary.

The playable payload is the intersection of:

1. the ``data`` chunk's own declared size,
2. the RIFF container's declared end,
3. the bytes physically present in the file,

rounded down to whole frames.  Trailing bytes past any of those limits are
never counted as samples.
"""

from __future__ import annotations

import struct

from app.wav import parse_wav_path
from tests.conftest import make_wav, upload


def make_overrun_wav(
    frames,
    *,
    extra_declared_samples: int,
    trailing: bytes = b"",
    data_overrun: int | None = None,
    riff_overrun: int | None = None,
) -> bytes:
    """Build a WAV whose declared data chunk runs past the RIFF end.

    The physical file holds exactly the real payload (plus any ``trailing``
    junk).  The data chunk size is inflated by ``data_overrun`` frames
    (defaulting to ``extra_declared_samples``) while the RIFF size itself
    stays truthful unless ``riff_overrun`` is given.  Trailing junk bytes
    (e.g. a second, fake ``data`` chunk) therefore lie outside the declared
    RIFF container and must never be scanned.
    """

    payload = b"".join(struct.pack("<h", int(f)) for f in frames)
    fmt = struct.pack(
        "<4sIHHIIHH",
        b"fmt ",
        16,
        1,
        1,
        48_000,
        96_000,
        2,
        16,
    )
    if data_overrun is None:
        data_overrun = extra_declared_samples
    if riff_overrun is None:
        riff_overrun = 0
    riff_body = b"WAVE" + fmt + b"data" + struct.pack(
        "<I", len(payload) + data_overrun * 2
    ) + payload
    real_riff_size = len(b"WAVE") + len(fmt) + 8 + len(payload)
    overrun = (
        b"RIFF"
        + struct.pack("<I", real_riff_size + riff_overrun * 2)
        + riff_body
    )
    return overrun + trailing


def test_upload_clamps_data_chunk_declared_past_riff_end(client):
    wav = make_overrun_wav([1, 2, 3, 4], extra_declared_samples=10)
    record = upload(client, wav)
    # Only the 4 samples inside the data/RIFF/file intersection are playable;
    # the 10 phantom samples declared by the data size are ignored.
    assert record["frame_count"] == 4
    assert record["verification"]["status"] == "valid"
    assert record["verification"]["frame_count"] == 4


def test_trailing_junk_after_riff_end_is_never_scanned(client):
    # RIFF ends exactly at the physical file end, but the data chunk claims
    # more frames than the container holds; a fake second data chunk is
    # appended beyond the RIFF end and must never be visited.
    fake_second_data = b"data" + struct.pack("<I", 8) + b"\x07" * 8
    wav = make_overrun_wav(
        [1, 2, 3, 4],
        extra_declared_samples=0,
        data_overrun=10,
        trailing=fake_second_data,
    )
    record = upload(client, wav)
    assert record["frame_count"] == 4
    # The original upload, trailing junk included, is preserved byte-for-byte.
    media_files = list(
        (client.app.state.settings.media_root / "recordings").iterdir()
    )
    assert media_files[0].read_bytes() == wav


def test_parser_info_carries_riff_and_declared_data_facts(tmp_path):
    wav = make_overrun_wav([1, 2, 3, 4], extra_declared_samples=6)
    path = tmp_path / "overrun.wav"
    path.write_bytes(wav)
    info = parse_wav_path(path)
    assert info.frame_count == 4
    assert info.data_length == 8
    # The data chunk header claims 6 phantom samples beyond the real payload.
    assert info.declared_data_length == 8 + 12
    # The RIFF size itself is truthful: its end coincides with the physical
    # end, yet the data chunk reaches past it.
    assert info.riff_size == len(wav) - 8
    assert info.file_size == len(wav)


def test_riff_size_extending_past_physical_file_is_clamped_to_eof(tmp_path):
    # Only the RIFF size lies (claims extra frames); the data chunk agrees
    # with the physical payload, so the file remains fully playable.
    wav = make_overrun_wav(
        [1, 2, 3, 4], extra_declared_samples=6, data_overrun=0, riff_overrun=6
    )
    path = tmp_path / "riff-past-eof.wav"
    path.write_bytes(wav)
    info = parse_wav_path(path)
    assert info.frame_count == 4
    assert info.data_length == 8
    assert info.riff_size == len(wav) - 8 + 12


def test_riff_declared_shorter_than_file_clamps_to_riff_end(tmp_path):
    good = make_wav([1, 2, 3, 4, 5, 6])
    # Shrink the RIFF size by one frame (2 bytes) while keeping all bytes.
    (riff_size,) = struct.unpack("<I", good[4:8])
    tampered = good[:4] + struct.pack("<I", riff_size - 2) + good[8:]
    path = tmp_path / "riff-short.wav"
    path.write_bytes(tampered)
    info = parse_wav_path(path)
    assert info.frame_count == 5
    assert info.data_length == 10


def test_physical_truncation_and_riff_limit_intersect(tmp_path):
    # Both size fields claim more than the physical file contains.
    wav = make_overrun_wav(
        [1, 2, 3, 4],
        extra_declared_samples=4,
        data_overrun=4,
        riff_overrun=4,
    )
    # 8 real payload bytes; cut the file back to leave exactly 4 (two whole
    # frames), even though both size fields claim far more.
    truncated = wav[: len(wav) - 4]
    path = tmp_path / "truncated.wav"
    path.write_bytes(truncated)
    info = parse_wav_path(path)
    assert info.frame_count == 2
    assert info.data_length == 4


def test_data_chunk_entirely_past_riff_end_is_rejected(tmp_path):
    payload = b"".join(struct.pack("<h", int(f)) for f in [1, 2])
    fmt = struct.pack(
        "<4sIHHIIHH",
        b"fmt ",
        16,
        1,
        1,
        48_000,
        96_000,
        2,
        16,
    )
    # RIFF container ends right after the data chunk header: zero payload
    # bytes belong to the WAVE document.
    riff_body = b"WAVE" + fmt + b"data" + struct.pack("<I", 4)
    wav = (
        b"RIFF"
        + struct.pack("<I", len(riff_body))
        + riff_body
        + payload  # physically present, but outside the RIFF container
    )
    path = tmp_path / "empty-intersection.wav"
    path.write_bytes(wav)
    import pytest

    from app.errors import MediaFormatError

    with pytest.raises(MediaFormatError):
        parse_wav_path(path)
