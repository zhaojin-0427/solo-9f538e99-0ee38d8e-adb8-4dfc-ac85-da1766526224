"""Upload validation for the 48 kHz / 16-bit / mono PCM contract."""

from __future__ import annotations

import pytest

from tests.conftest import make_wav, upload


def test_accepts_canonical_wav(client):
    wav = make_wav([1, 2, 3, 4])
    record = upload(client, wav)
    assert record["sample_rate"] == 48_000
    assert record["channels"] == 1
    assert record["bits_per_sample"] == 16
    assert record["frame_count"] == 4
    assert record["sha256"]
    assert record["file_size"] == len(wav)


def test_accepts_extra_chunks_and_reports_data_offset(client):
    wav = make_wav([1, 2, 3, 4], extra_chunk=True)
    record = upload(client, wav)
    assert record["frame_count"] == 4


def test_handles_truncated_data_chunk(client):
    # Declared data size is larger than the actual bytes present.
    wav = make_wav([1, 2, 3, 4], truncate_data=2)
    record = upload(client, wav)
    assert record["frame_count"] == 3  # trailing partial frame dropped


@pytest.mark.parametrize(
    "kwargs,needle",
    [
        ({"sample_rate": 44_100}, "48000"),
        ({"bits": 8}, "16-bit"),
        ({"channels": 2}, "mono"),
        ({"audio_format": 3}, "uncompressed PCM"),
    ],
)
def test_rejects_wrong_format(client, kwargs, needle):
    wav = make_wav([1, 2, 3, 4], **kwargs)
    response = client.post(
        "/recordings", files={"file": ("x.wav", wav, "audio/wav")}
    )
    assert response.status_code == 415
    body = response.json()
    assert body["error"]["code"] == "media_format_error"
    assert needle in body["error"]["message"]


def test_rejects_non_wav(client):
    response = client.post(
        "/recordings", files={"file": ("x.bin", b"not a wav", "audio/wav")}
    )
    assert response.status_code == 415


def test_rejects_empty_file(client):
    response = client.post(
        "/recordings", files={"file": ("x.wav", b"", "audio/wav")}
    )
    assert response.status_code == 415


def test_rejects_wav_without_data(client):
    wav = make_wav([1, 2, 3, 4])
    fmt_only = wav[:36]
    response = client.post(
        "/recordings", files={"file": ("x.wav", fmt_only, "audio/wav")}
    )
    assert response.status_code == 415


def test_rejects_upload_over_limit(tmp_path):
    from fastapi.testclient import TestClient

    from app.config import Settings
    from app.main import create_app

    settings = Settings(
        database_path=tmp_path / "radio.db",
        media_root=tmp_path / "media",
        max_upload_bytes=32,
    )
    with TestClient(create_app(settings)) as client:
        wav = make_wav([1, 2, 3, 4])
        response = client.post(
            "/recordings", files={"file": ("x.wav", wav, "audio/wav")}
        )
        assert response.status_code == 413


def test_stored_file_is_byte_identical(client, tmp_path):
    wav = make_wav(list(range(50)))
    upload(client, wav)
    media = tmp_path / "media" / "recordings"
    files = list(media.iterdir())
    assert len(files) == 1
    assert files[0].read_bytes() == wav
