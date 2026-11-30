"""WAV parsing and canonical header construction.

Only uncompressed 48 kHz / 16-bit / mono PCM is accepted.  Parsing works on
a seekable binary stream so that large uploads never have to be held in
memory; the audio payload is located by offset and left untouched.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import BinaryIO

from .errors import MediaFormatError

SAMPLE_RATE = 48_000
CHANNELS = 1
BITS_PER_SAMPLE = 16
BLOCK_ALIGN = 2  # bytes per frame (mono, 16 bit)
BYTES_PER_SAMPLE = 2
HEADER_SIZE = 44

#: Largest ``data`` chunk size representable in a canonical RIFF header.
MAX_PCM_BYTES = 0xFFFF_FFFF - 36


@dataclass(frozen=True)
class WavInfo:
    """Location and format of the audio payload inside a WAV file."""

    sample_rate: int
    channels: int
    bits_per_sample: int
    block_align: int
    data_offset: int
    data_length: int
    frame_count: int
    file_size: int
    #: RIFF chunk size exactly as declared in the header.
    riff_size: int
    #: ``data`` chunk size exactly as declared, before any clamping.
    declared_data_length: int

    @property
    def duration_seconds(self) -> float:
        return self.frame_count / self.sample_rate


def _fail(message: str) -> None:
    raise MediaFormatError(message)


def parse_wav_stream(fp: BinaryIO) -> WavInfo:
    """Validate a WAV stream and return the audio payload location.

    The stream is not rewound after parsing.  A playable frame has to live in
    the intersection of three byte ranges:

    1. the ``data`` chunk as declared by its own size field,
    2. the RIFF container as declared by the RIFF size field, and
    3. the bytes that actually exist on disk.

    Bytes outside that intersection -- a ``data`` declaration that runs past
    the RIFF end, RIFF padding/junk appended after the container, or a chunk
    truncated by the filesystem -- are never counted as samples.  Only whole
    frames (multiples of ``block_align``) are retained.
    """

    fp.seek(0, 2)
    file_size = fp.tell()
    fp.seek(0)

    header = fp.read(12)
    if len(header) < 12 or header[0:4] != b"RIFF" or header[8:12] != b"WAVE":
        _fail("file is not a RIFF/WAVE file")
    (riff_size,) = struct.unpack("<I", header[4:8])

    # The RIFF size field counts every byte after the size field itself, so
    # the declared container ends at 8 + riff_size.  That is a hard upper
    # bound: bytes appended past it (padding, a second fake data chunk) are
    # not part of the WAVE document even though they exist on disk.  Chunk
    # reads are still naturally capped by the physical EOF below.
    riff_end = 8 + riff_size

    fmt: tuple[int, int, int, int, int, int] | None = None
    data: tuple[int, int, int] | None = None  # (offset, declared, available)

    while fp.tell() + 8 <= min(riff_end, file_size):
        chunk_header = fp.read(8)
        if len(chunk_header) < 8:
            break
        chunk_id = chunk_header[0:4]
        (chunk_size,) = struct.unpack("<I", chunk_header[4:8])
        body_offset = fp.tell()
        # Bytes usable for this chunk: inside both the RIFF container and
        # the physical file.
        remaining = min(riff_end, file_size) - body_offset

        if chunk_id == b"fmt ":
            if chunk_size < 16:
                _fail("fmt chunk is too short")
            if chunk_size > remaining:
                _fail("fmt chunk is truncated")
            raw = fp.read(chunk_size)
            if len(raw) < 16:
                _fail("fmt chunk is truncated")
            fmt = struct.unpack("<HHIIHH", raw[0:16])
        elif chunk_id == b"data" and data is None:
            # Playable bytes must be inside the data chunk, the RIFF
            # container and the physical file simultaneously.
            available = min(chunk_size, remaining)
            data = (body_offset, chunk_size, max(available, 0))

        if chunk_size > remaining:
            # Cannot advance past a truncated chunk; nothing useful follows.
            break
        next_offset = body_offset + chunk_size + (chunk_size & 1)
        if next_offset > riff_end:
            break
        fp.seek(next_offset)

    if fmt is None:
        _fail("WAV file has no fmt chunk")
    if data is None:
        _fail("WAV file has no data chunk")

    audio_format, channels, sample_rate, _byte_rate, block_align, bits = fmt

    if audio_format != 1:
        _fail(
            "unsupported WAV encoding: only uncompressed PCM "
            f"(format 1) is accepted, got format {audio_format}"
        )
    if channels != CHANNELS:
        _fail(f"expected mono audio (1 channel), got {channels}")
    if sample_rate != SAMPLE_RATE:
        _fail(f"expected {SAMPLE_RATE} Hz audio, got {sample_rate} Hz")
    if bits != BITS_PER_SAMPLE:
        _fail(f"expected {BITS_PER_SAMPLE}-bit audio, got {bits}-bit")
    if block_align != BLOCK_ALIGN:
        _fail(f"expected block alignment {BLOCK_ALIGN}, got {block_align}")

    data_offset, declared_data_length, available = data
    # Drop a trailing partial frame; only complete samples are addressable.
    data_length = available - available % BLOCK_ALIGN
    frame_count = data_length // BLOCK_ALIGN
    if frame_count == 0:
        _fail("WAV file contains no audio frames")

    return WavInfo(
        sample_rate=sample_rate,
        channels=channels,
        bits_per_sample=bits,
        block_align=block_align,
        data_offset=data_offset,
        data_length=data_length,
        frame_count=frame_count,
        file_size=file_size,
        riff_size=riff_size,
        declared_data_length=declared_data_length,
    )


def parse_wav_path(path) -> WavInfo:
    with open(path, "rb") as fp:
        return parse_wav_stream(fp)


def build_canonical_header(total_pcm_bytes: int) -> bytes:
    """Build the 44-byte RIFF header for a programme of ``total_pcm_bytes``.

    The header is fully determined by the format contract and the body
    length, which is what makes the virtual programme file byte-sliceable.
    """

    if total_pcm_bytes < 0 or total_pcm_bytes > MAX_PCM_BYTES:
        raise ValueError("programme audio exceeds canonical RIFF limits")
    return struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + total_pcm_bytes,
        b"WAVE",
        b"fmt ",
        16,
        1,  # PCM
        CHANNELS,
        SAMPLE_RATE,
        SAMPLE_RATE * BLOCK_ALIGN,
        BLOCK_ALIGN,
        BITS_PER_SAMPLE,
        b"data",
        total_pcm_bytes,
    )
