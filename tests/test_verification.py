"""On-demand WAV verification, legacy drafts and restart persistence."""

from __future__ import annotations

import threading
import uuid

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.storage import RecordingStorage
from app.wav import parse_wav_path
from tests.conftest import fetch_full, make_wav
from tests.test_wav_bounds import make_overrun_wav


def _new_app(settings: Settings):
    return TestClient(create_app(settings))


def _seed_legacy_recording(
    client: TestClient,
    wav: bytes,
    *,
    frame_count: int,
    data_length: int,
    filename: str = "legacy.wav",
) -> str:
    """Insert a recording row exactly as the old code would have stored it.

    The file is written verbatim, metadata may over-count samples, and no
    ``recording_verifications`` row exists -- mimicking a pre-fix database.
    """

    settings = client.app.state.settings
    storage = RecordingStorage(settings.media_root, max_upload_bytes=1 << 30)
    storage.initialize()
    relative, sha256, size, info = storage.store_upload(_BytesUpload(wav))
    recording_id = uuid.uuid4().hex
    db = client.app.state.db
    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO recordings (
                id, original_filename, relative_path, sha256,
                sample_rate, channels, bits_per_sample, block_align,
                data_offset, data_length, frame_count, file_size,
                uploaded_bytes, created_at
            ) VALUES (?, ?, ?, ?, 48000, 1, 16, 2, ?, ?, ?, ?, ?, '2026-01-01T00:00:00Z')
            """,
            (
                recording_id,
                filename,
                relative,
                sha256,
                info.data_offset,
                data_length,
                frame_count,
                size,
                size,
            ),
        )
    return recording_id


class _BytesUpload:
    def __init__(self, data: bytes):
        self._io = __import__("io").BytesIO(data)

    def read(self, n: int = -1):
        return self._io.read(n)


def _insert_draft_directly(
    client: TestClient, recording_id: str, start: int, end: int
) -> str:
    """Bypass the service to plant a pre-fix draft with phantom samples."""

    programme_id = uuid.uuid4().hex
    db = client.app.state.db
    length = (end - start) * 2
    with db.transaction() as conn:
        row = conn.execute(
            "SELECT data_offset, block_align FROM recordings WHERE id = ?",
            (recording_id,),
        ).fetchone()
        conn.execute(
            """
            INSERT INTO programmes (
                id, title, status, created_at, current_version,
                total_frames, pcm_bytes, byte_size
            ) VALUES (?, ?, 'draft', '2026-01-02T00:00:00Z', 0, ?, ?, ?)
            """,
            (programme_id, "planted draft", end - start, length, 44 + length),
        )
        conn.execute(
            """
            INSERT INTO selections (
                programme_id, position, recording_id,
                start_sample, end_sample, byte_offset, byte_length
            ) VALUES (?, 0, ?, ?, ?, ?, ?)
            """,
            (
                programme_id,
                recording_id,
                start,
                end,
                row["data_offset"] + start * row["block_align"],
                length,
            ),
        )
    return programme_id


# ---------------------------------------------------------------------
def test_opening_legacy_library_does_not_scan_wavs(tmp_path):
    settings = Settings(
        database_path=tmp_path / "db" / "radio.db",
        media_root=tmp_path / "media",
    )
    with _new_app(settings) as client:
        wav = make_overrun_wav([1, 2, 3, 4], extra_declared_samples=8, riff_overrun=8)
        rid = _seed_legacy_recording(
            client, wav, frame_count=12, data_length=24
        )
        # No verification row yet.
        assert client.get(f"/recordings/{rid}").json()["verification"] is None

    # Restart: still no row -- opening the archive never scans files.
    with _new_app(settings) as client:
        assert client.get(f"/recordings/{rid}").json()["verification"] is None
        with client.app.state.db.read() as conn:
            count = conn.execute(
                "SELECT COUNT(*) AS n FROM recording_verifications"
            ).fetchone()["n"]
        assert count == 0


def test_legacy_draft_publish_is_checked_on_demand_and_rejected(tmp_path):
    settings = Settings(
        database_path=tmp_path / "db" / "radio.db",
        media_root=tmp_path / "media",
    )
    with _new_app(settings) as client:
        wav = make_overrun_wav([1, 2, 3, 4], extra_declared_samples=8, riff_overrun=8)
        rid = _seed_legacy_recording(
            client, wav, frame_count=12, data_length=24
        )
        prog_id = _insert_draft_directly(client, rid, 0, 12)

        response = client.post(f"/programmes/{prog_id}/publish")
        assert response.status_code == 422, response.text
        body = response.json()["error"]
        assert rid in body["message"]
        assert "position 0" in body["message"]
        details = body["details"]
        assert details["recording_id"] == rid
        assert details["programme_selection_position"] == 0
        assert details["playable_frame_count"] == 4
        assert details["end_sample"] == 12

        # The draft is untouched and can be inspected afterwards.
        programme = client.get(f"/programmes/{prog_id}").json()
        assert programme["status"] == "draft"
        assert programme["selections"][0]["end_sample"] == 12

        # The verification result is now cached...
        verification = client.get(f"/recordings/{rid}").json()[
            "verification"
        ]
        assert verification["status"] == "valid"
        assert verification["frame_count"] == 4


def test_cached_verification_survives_restart(tmp_path):
    settings = Settings(
        database_path=tmp_path / "db" / "radio.db",
        media_root=tmp_path / "media",
    )
    with _new_app(settings) as client:
        wav = make_overrun_wav([1, 2, 3, 4], extra_declared_samples=8, riff_overrun=8)
        rid = _seed_legacy_recording(
            client, wav, frame_count=12, data_length=24
        )
        prog_id = _insert_draft_directly(client, rid, 0, 12)
        assert client.post(f"/programmes/{prog_id}/publish").status_code == 422
        checked_at = client.get(f"/recordings/{rid}").json()["verification"][
            "checked_at"
        ]

    # After a restart the cached row is reused without re-reading the WAV.
    with _new_app(settings) as client:
        calls = {"n": 0}
        original = parse_wav_path

        def counting_parse(path):
            calls["n"] += 1
            return original(path)

        import app.verification as verification_module

        verification_module.parse_wav_path = counting_parse
        try:
            verification = client.get(f"/recordings/{rid}").json()[
                "verification"
            ]
            assert verification is not None
            assert verification["frame_count"] == 4
            assert verification["checked_at"] == checked_at
            # Publishing again must not re-parse the file.
            response = client.post(f"/programmes/{prog_id}/publish")
            assert response.status_code == 422
        finally:
            verification_module.parse_wav_path = original
        assert calls["n"] == 0


def test_legacy_draft_within_playable_range_publishes_after_verification(
    tmp_path,
):
    settings = Settings(
        database_path=tmp_path / "db" / "radio.db",
        media_root=tmp_path / "media",
    )
    with _new_app(settings) as client:
        wav = make_overrun_wav([1, 2, 3, 4, 5, 6], extra_declared_samples=10, riff_overrun=10)
        rid = _seed_legacy_recording(
            client, wav, frame_count=16, data_length=32
        )
        # A pre-fix draft that only touches real frames must publish.
        prog_id = _insert_draft_directly(client, rid, 1, 4)
        response = client.post(f"/programmes/{prog_id}/publish")
        assert response.status_code == 200, response.text
        full = fetch_full(client, prog_id, 1)
        assert full[44:] == b"\x02\x00\x03\x00\x04\x00"


def test_new_selection_against_legacy_recording_uses_verified_frames(
    tmp_path,
):
    settings = Settings(
        database_path=tmp_path / "db" / "radio.db",
        media_root=tmp_path / "media",
    )
    with _new_app(settings) as client:
        wav = make_overrun_wav([1, 2, 3, 4], extra_declared_samples=8, riff_overrun=8)
        rid = _seed_legacy_recording(
            client, wav, frame_count=12, data_length=24
        )

        # Phantom samples are rejected when cutting a new selection.
        response = client.post(
            "/programmes",
            json={
                "title": "too far",
                "selections": [
                    {"recording_id": rid, "start_sample": 0, "end_sample": 10}
                ],
            },
        )
        assert response.status_code == 422
        assert response.json()["error"]["details"][
            "playable_frame_count"
        ] == 4

        # The verified count is now available and a bounded cut works.
        response = client.post(
            "/programmes",
            json={
                "title": "bounded",
                "selections": [
                    {"recording_id": rid, "start_sample": 0, "end_sample": 4}
                ],
            },
        )
        assert response.status_code == 201, response.text
        prog_id = response.json()["id"]
        assert client.post(f"/programmes/{prog_id}/publish").status_code == 200
        assert fetch_full(client, prog_id, 1)[44:] == (
            b"\x01\x00\x02\x00\x03\x00\x04\x00"
        )


def test_missing_wav_makes_verification_invalid_and_blocks_use(tmp_path):
    settings = Settings(
        database_path=tmp_path / "db" / "radio.db",
        media_root=tmp_path / "media",
    )
    with _new_app(settings) as client:
        rid = _seed_legacy_recording(
            client, make_wav([1, 2, 3, 4]), frame_count=4, data_length=8
        )
        storage = client.app.state.storage
        with client.app.state.db.read() as conn:
            relative = conn.execute(
                "SELECT relative_path FROM recordings WHERE id = ?", (rid,)
            ).fetchone()["relative_path"]
        storage.resolve(relative).unlink()

        response = client.post(
            "/programmes",
            json={
                "title": "gone",
                "selections": [
                    {"recording_id": rid, "start_sample": 0, "end_sample": 1}
                ],
            },
        )
        assert response.status_code == 409
        details = response.json()["error"]["details"]["verification"]
        assert details["status"] == "invalid"
        assert "missing" in details["reason"]

        # The invalid outcome is cached too, and survives a restart.
        assert (
            client.get(f"/recordings/{rid}").json()["verification"][
                "status"
            ]
            == "invalid"
        )
    with _new_app(settings) as client:
        assert (
            client.get(f"/recordings/{rid}").json()["verification"][
                "status"
            ]
            == "invalid"
        )


def test_blocked_disk_read_does_not_block_unrelated_programmes(tmp_path):
    settings = Settings(
        database_path=tmp_path / "db" / "radio.db",
        media_root=tmp_path / "media",
    )
    with _new_app(settings) as client:
        # Healthy recording with a fully published programme.
        good = client.post(
            "/recordings",
            files={"file": ("good.wav", make_wav([9, 8, 7, 6]), "audio/wav")},
        ).json()
        good_prog = client.post(
            "/programmes",
            json={
                "title": "good",
                "selections": [
                    {
                        "recording_id": good["id"],
                        "start_sample": 0,
                        "end_sample": 4,
                    }
                ],
            },
        ).json()
        client.post(f"/programmes/{good_prog['id']}/publish")
        good_bytes = fetch_full(client, good_prog["id"], 1)

        # Legacy, unverified recording whose disk check will hang.
        stuck_wav = make_overrun_wav([1, 2, 3, 4], extra_declared_samples=8, riff_overrun=8)
        stuck_id = _seed_legacy_recording(
            client, stuck_wav, frame_count=12, data_length=24
        )
        stuck_prog = _insert_draft_directly(client, stuck_id, 0, 12)

        entered = threading.Event()
        release = threading.Event()
        original = parse_wav_path
        with client.app.state.db.read() as conn:
            stuck_relative = conn.execute(
                "SELECT relative_path FROM recordings WHERE id = ?",
                (stuck_id,),
            ).fetchone()["relative_path"]
        stuck_path = str(client.app.state.storage.resolve(stuck_relative))

        def hanging_parse(path):
            if str(path) == stuck_path:
                entered.set()
                assert release.wait(timeout=10)
            return original(path)

        import app.verification as verification_module

        verification_module.parse_wav_path = hanging_parse
        try:
            outcome = {}

            def publish_stuck():
                outcome["status"] = client.post(
                    f"/programmes/{stuck_prog}/publish"
                ).status_code

            worker = threading.Thread(target=publish_stuck)
            worker.start()
            assert entered.wait(timeout=5)

            # While the stuck check is blocked, unrelated work still flows.
            assert fetch_full(client, good_prog["id"], 1) == good_bytes
            assert client.get("/programmes").status_code == 200
            assert client.get("/healthz").status_code == 200
            resume = client.post(
                f"/programmes/{good_prog['id']}/resume",
                json={
                    "version": 1,
                    "received_prefix_bytes": 44,
                    "max_bytes": 8,
                },
            )
            assert resume.status_code == 200
            assert worker.is_alive()
        finally:
            release.set()
            verification_module.parse_wav_path = original
        worker.join(timeout=10)
        assert not worker.is_alive()
        assert outcome["status"] == 422  # once released, the overrun is caught


def test_legacy_published_programme_still_downloads_byte_identical(tmp_path):
    settings = Settings(
        database_path=tmp_path / "db" / "radio.db",
        media_root=tmp_path / "media",
    )
    with _new_app(settings) as client:
        # A programme published by the old code: its selections were frozen
        # and version 1 exists before any verification row does.
        wav = make_overrun_wav([1, 2, 3, 4, 5, 6], extra_declared_samples=6, riff_overrun=6)
        rid = _seed_legacy_recording(
            client, wav, frame_count=12, data_length=24
        )
        prog_id = _insert_draft_directly(client, rid, 0, 6)
        # Force it into the published state as a legacy version-1 programme.
        with client.app.state.db.transaction() as conn:
            conn.execute(
                "UPDATE programmes SET status = 'published', "
                "published_at = '2026-01-03T00:00:00Z', current_version = 1 "
                "WHERE id = ?",
                (prog_id,),
            )
            conn.execute(
                """
                INSERT INTO programme_versions (
                    programme_id, version, created_at, reason,
                    silenced_ranges, revoked_recording_ids, byte_size
                ) VALUES (?, 1, '2026-01-03T00:00:00Z', 'published', '[]', '[]', ?)
                """,
                (prog_id, 44 + 12),
            )
        expected = fetch_full(client, prog_id, 1)
        assert len(expected) == 44 + 12

    # After restart: no verification is attempted for delivery, and every
    # pinned version byte is reproduced exactly, including range requests and
    # the old-version resume path.
    with _new_app(settings) as client:
        with client.app.state.db.read() as conn:
            count = conn.execute(
                "SELECT COUNT(*) AS n FROM recording_verifications"
            ).fetchone()["n"]
        assert count == 0
        assert fetch_full(client, prog_id, 1) == expected
        ranged = client.get(
            f"/programmes/{prog_id}/versions/1/stream",
            params={"offset": 40, "length": 10},
        )
        assert ranged.status_code == 200
        assert ranged.content == expected[40:50]
        state = client.post(
            f"/programmes/{prog_id}/resume",
            json={
                "version": 1,
                "received_prefix_bytes": 44,
                "max_bytes": 12,
            },
        ).json()
        assert state["current_version"] == 1
        import base64

        assert base64.b64decode(state["chunk"]["base64"]) == expected[44:56]
        # Delivery still must not have created any verification row.
        with client.app.state.db.read() as conn:
            count = conn.execute(
                "SELECT COUNT(*) AS n FROM recording_verifications"
            ).fetchone()["n"]
        assert count == 0


def test_concurrent_phantom_selection_cannot_sneak_into_publish(tmp_path):
    """The in-transaction re-check closes the verify-then-publish race.

    A draft is valid when verification runs, but before the publish write
    transaction starts another writer replaces its selection with one
    referencing phantom samples.  The publish must fail and stay a draft.
    """

    settings = Settings(
        database_path=tmp_path / "db" / "radio.db",
        media_root=tmp_path / "media",
    )
    with _new_app(settings) as client:
        wav = make_overrun_wav(
            [1, 2, 3, 4], extra_declared_samples=8, riff_overrun=8
        )
        rid = _seed_legacy_recording(
            client, wav, frame_count=12, data_length=24
        )
        # A safe draft: fully inside the 4 playable frames.
        prog_id = _insert_draft_directly(client, rid, 0, 4)

        import app.service as service_module

        original_utcnow = service_module.utcnow
        tampered = {"done": False}

        def racing_utcnow():
            # Called by publish_programme only after read-phase verification
            # has completed and immediately before the write transaction.
            if not tampered["done"]:
                tampered["done"] = True
                # Another writer swaps in a phantom selection (frames 4..12).
                with client.app.state.db.transaction() as conn:
                    conn.execute(
                        "UPDATE selections SET start_sample = 4, "
                        "end_sample = 12, byte_offset = 52, byte_length = 16 "
                        "WHERE programme_id = ?",
                        (prog_id,),
                    )
                    conn.execute(
                        "UPDATE programmes SET total_frames = 8, "
                        "pcm_bytes = 16, byte_size = 60 WHERE id = ?",
                        (prog_id,),
                    )
            return original_utcnow()

        service_module.utcnow = racing_utcnow
        try:
            response = client.post(f"/programmes/{prog_id}/publish")
        finally:
            service_module.utcnow = original_utcnow

        assert response.status_code == 422, response.text
        details = response.json()["error"]["details"]
        assert details["recording_id"] == rid
        assert details["playable_frame_count"] == 4
        programme = client.get(f"/programmes/{prog_id}").json()
        assert programme["status"] == "draft"
        assert programme["selections"][0]["end_sample"] == 12
