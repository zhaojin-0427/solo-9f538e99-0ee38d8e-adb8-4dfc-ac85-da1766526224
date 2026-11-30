"""Persistence: state survives application restarts."""

from __future__ import annotations

import base64

from fastapi.testclient import TestClient

from app.main import create_app
from tests.conftest import fetch_full, make_wav, programme, publish, resume, upload


def restart(settings):
    """Build a fresh app object against the same on-disk database/media."""

    return create_app(settings)


def test_versions_and_resume_survive_restart(settings_factory):
    settings = settings_factory()
    with TestClient(restart(settings)) as client:
        a = upload(client, make_wav([1, 2, 3, 4, 5, 6]))
        b = upload(client, make_wav([-1, -2, -3, -4]))
        prog = programme(
            client,
            "Persisted",
            [
                {"recording_id": a["id"], "start_sample": 0, "end_sample": 6},
                {"recording_id": b["id"], "start_sample": 0, "end_sample": 4},
            ],
        )
        publish(client, prog["id"])
        v1 = fetch_full(client, prog["id"], 1)
        held = v1[:50]
        client.post(f"/recordings/{a['id']}/revoke")
        expected_v2 = fetch_full(client, prog["id"], 2)
        recorded = client.get(f"/programmes/{prog['id']}").json()

    # Simulate a process restart with a brand-new app instance.
    with TestClient(restart(settings_factory())) as client:
        after = client.get(f"/programmes/{prog['id']}").json()
        assert after["current_version"] == 2
        assert after["versions"] == recorded["versions"]
        assert fetch_full(client, prog["id"], 1) == v1
        assert fetch_full(client, prog["id"], 2) == expected_v2

        state = resume(client, prog["id"], 1, len(held))
        assert state["current_version"] == 2
        assert state["zero_ranges"] == [{"start": 44, "end": 50}]
        from tests.conftest import apply_patch

        assert apply_patch(client, prog["id"], held, state) == expected_v2


def test_resume_with_old_version_number_after_restart(settings_factory):
    settings = settings_factory()
    with TestClient(create_app(settings)) as client:
        a = upload(client, make_wav([7, 8, 9]))
        prog = programme(
            client,
            "Old",
            [{"recording_id": a["id"], "start_sample": 0, "end_sample": 3}],
        )
        publish(client, prog["id"])
    with TestClient(create_app(settings_factory())) as client:
        # A listener that still holds version 1 bytes can resume.
        state = resume(client, prog["id"], 1, 44)
        assert state["current_version"] == 1
        assert state["chunk"]["offset"] == 44
        assert fetch_full(client, prog["id"], 1)[44:] == base64.b64decode(
            state["chunk"]["base64"]
        )


def test_media_files_survive_restart(settings_factory):
    settings = settings_factory()
    with TestClient(create_app(settings)) as client:
        rec = upload(client, make_wav([1, 2, 3, 4]))
        prog = programme(
            client,
            "Media",
            [{"recording_id": rec["id"], "start_sample": 0, "end_sample": 4}],
        )
        publish(client, prog["id"])
    with TestClient(create_app(settings_factory())) as client:
        assert fetch_full(client, prog["id"], 1)[44:] == b"\x01\x00\x02\x00\x03\x00\x04\x00"
