"""Shared test helpers: WAV builders and an app fixture."""

from __future__ import annotations

import base64
import struct

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def make_wav(
    frames,
    *,
    sample_rate: int = 48_000,
    channels: int = 1,
    bits: int = 16,
    audio_format: int = 1,
    extra_chunk: bool = False,
    truncate_data: int = 0,
) -> bytes:
    """Build a small PCM WAV in memory.

    ``extra_chunk`` inserts a LIST chunk before ``data`` to exercise chunk
    skipping.  ``truncate_data`` cuts that many bytes off the end while
    leaving the declared data size untouched.
    """

    block_align = channels * (bits // 8)
    if bits == 16:
        payload = b"".join(struct.pack("<h", int(f)) for f in frames)
    elif bits == 8:
        payload = bytes(int(f) & 0xFF for f in frames)
    else:  # pragma: no cover - only used for rejection tests
        payload = b"".join(struct.pack("<i", int(f)) for f in frames)
    if extra_chunk:
        body = b"LIST" + struct.pack("<I", 4) + b"INFO"
        if len(body) % 2:
            body += b"\x00"
    else:
        body = b""
    fmt = struct.pack(
        "<4sIHHIIHH",
        b"fmt ",
        16,
        audio_format,
        channels,
        sample_rate,
        sample_rate * block_align,
        block_align,
        bits,
    )
    data = b"data" + struct.pack("<I", len(payload)) + payload
    riff_body = b"WAVE" + body + fmt + data
    out = b"RIFF" + struct.pack("<I", len(riff_body)) + riff_body
    if truncate_data:
        out = out[:-truncate_data]
    return out


def upload(client: TestClient, wav: bytes, name: str = "take.wav") -> dict:
    response = client.post(
        "/recordings", files={"file": (name, wav, "audio/wav")}
    )
    assert response.status_code == 201, response.text
    return response.json()


def programme(client: TestClient, title: str, selections: list[dict]) -> dict:
    response = client.post(
        "/programmes", json={"title": title, "selections": selections}
    )
    assert response.status_code == 201, response.text
    return response.json()


def publish(client: TestClient, programme_id: str) -> dict:
    response = client.post(f"/programmes/{programme_id}/publish")
    assert response.status_code == 200, response.text
    return response.json()


def fetch_full(
    client: TestClient, programme_id: str, version: int
) -> bytes:
    response = client.get(
        f"/programmes/{programme_id}/versions/{version}/stream"
    )
    assert response.status_code == 200, response.text
    return response.content


def resume(
    client: TestClient,
    programme_id: str,
    version: int,
    prefix: int,
    max_bytes: int = 10_000_000,
) -> dict:
    response = client.post(
        f"/programmes/{programme_id}/resume",
        json={
            "version": version,
            "received_prefix_bytes": prefix,
            "max_bytes": max_bytes,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def apply_patch(
    client: TestClient, programme_id: str, held: bytes, state: dict
) -> bytes:
    """Patch a held partial file using a resume response, then append."""

    patched = bytearray(held)
    for interval in state["zero_ranges"]:
        for index in range(interval["start"], interval["end"]):
            patched[index] = 0
    chunk = state["chunk"]
    if chunk["base64"] is not None:
        new_bytes = base64.b64decode(chunk["base64"])
    else:
        response = client.get(state["stream_url"])
        assert response.status_code == 200, response.text
        new_bytes = response.content
    patched.extend(new_bytes)
    return bytes(patched)


@pytest.fixture()
def client(tmp_path):
    settings = Settings(
        database_path=tmp_path / "db" / "radio.db",
        media_root=tmp_path / "media",
    )
    app = create_app(settings)
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture()
def settings_factory(tmp_path):
    def factory():
        return Settings(
            database_path=tmp_path / "db" / "radio.db",
            media_root=tmp_path / "media",
        )

    return factory
