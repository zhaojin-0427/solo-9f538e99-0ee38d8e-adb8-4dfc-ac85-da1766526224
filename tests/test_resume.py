"""Licence withdrawal and byte-exact resumable delivery across versions."""

from __future__ import annotations

import base64
import struct

from tests.conftest import (
    apply_patch,
    fetch_full,
    make_wav,
    programme,
    publish,
    resume,
    upload,
)


def audio_of(pcm_file: bytes) -> list[int]:
    body = pcm_file[44:]
    return list(struct.unpack("<%dh" % (len(body) // 2), body))


def test_revocation_silences_only_that_recording(client):
    a = upload(client, make_wav([1, 2, 3, 4]))
    b = upload(client, make_wav([-1, -2, -3, -4]))
    other = upload(client, make_wav([9, 9, 9, 9]))
    prog = programme(
        client,
        "Mixed",
        [
            {"recording_id": a["id"], "start_sample": 0, "end_sample": 4},
            {"recording_id": b["id"], "start_sample": 0, "end_sample": 4},
            {"recording_id": other["id"], "start_sample": 0, "end_sample": 2},
        ],
    )
    publish(client, prog["id"])
    assert audio_of(fetch_full(client, prog["id"], 1)) == [
        1, 2, 3, 4, -1, -2, -3, -4, 9, 9,
    ]

    result = client.post(f"/recordings/{a['id']}/revoke").json()
    assert result["affected_programmes"] == [
        {
            "programme_id": prog["id"],
            "previous_version": 1,
            "new_version": 2,
        }
    ]

    v2 = fetch_full(client, prog["id"], 2)
    assert audio_of(v2) == [0, 0, 0, 0, -1, -2, -3, -4, 9, 9]
    # everything except the silenced frames is byte-identical
    v1 = fetch_full(client, prog["id"], 1)
    assert v1[44 + 8 :] == v2[44 + 8 :]
    assert v1[:44] == v2[:44]  # header identical because length is unchanged


def test_revoking_twice_is_rejected(client):
    rec = upload(client, make_wav([1, 2, 3, 4]))
    prog = programme(
        client,
        "X",
        [{"recording_id": rec["id"], "start_sample": 0, "end_sample": 2}],
    )
    publish(client, prog["id"])
    assert client.post(f"/recordings/{rec['id']}/revoke").status_code == 200
    assert client.post(f"/recordings/{rec['id']}/revoke").status_code == 409


def test_cannot_add_revoked_recording_to_new_programme(client):
    rec = upload(client, make_wav([1, 2, 3, 4]))
    client.post(f"/recordings/{rec['id']}/revoke")
    response = client.post(
        "/programmes",
        json={
            "title": "x",
            "selections": [
                {"recording_id": rec["id"], "start_sample": 0, "end_sample": 2}
            ],
        },
    )
    assert response.status_code == 409


def test_resume_first_time_from_zero(client):
    rec = upload(client, make_wav(list(range(20))))
    prog = programme(
        client,
        "First",
        [{"recording_id": rec["id"], "start_sample": 0, "end_sample": 20}],
    )
    publish(client, prog["id"])
    state = resume(client, prog["id"], 0, 0)
    assert state["held_version"] == 0
    assert state["current_version"] == 1
    assert state["zero_ranges"] == []
    assert state["chunk"]["offset"] == 0
    full = fetch_full(client, prog["id"], 1)
    assert apply_patch(client, prog["id"], b"", state) == full


def test_resume_across_one_revocation_patches_prefix(client):
    a = upload(client, make_wav([11, 12, 13, 14, 15, 16]))
    b = upload(client, make_wav([21, 22, 23, 24, 25, 26]))
    prog = programme(
        client,
        "Two",
        [
            {"recording_id": a["id"], "start_sample": 0, "end_sample": 6},
            {"recording_id": b["id"], "start_sample": 0, "end_sample": 6},
        ],
    )
    publish(client, prog["id"])
    v1 = fetch_full(client, prog["id"], 1)

    # Listener already holds the first 44 + 5*2 = 54 bytes.
    held = v1[:54]
    client.post(f"/recordings/{a['id']}/revoke")

    state = resume(client, prog["id"], 1, len(held))
    assert state["current_version"] == 2
    # The overlap of A's silenced range with the held prefix.
    assert state["zero_ranges"] == [{"start": 44, "end": 54}]

    patched = apply_patch(client, prog["id"], held, state)
    assert patched == fetch_full(client, prog["id"], 2)
    assert audio_of(patched) == [0] * 6 + [21, 22, 23, 24, 25, 26]


def test_resume_after_breakpoint_in_new_bytes(client):
    a = upload(client, make_wav([1, 2, 3, 4]))
    b = upload(client, make_wav([5, 6, 7, 8]))
    prog = programme(
        client,
        "Break",
        [
            {"recording_id": a["id"], "start_sample": 0, "end_sample": 4},
            {"recording_id": b["id"], "start_sample": 0, "end_sample": 4},
        ],
    )
    publish(client, prog["id"])
    v1 = fetch_full(client, prog["id"], 1)

    # Breakpoint is in the not-yet-received B region; A was fully received.
    held = v1[:46]
    client.post(f"/recordings/{a['id']}/revoke")
    state = resume(client, prog["id"], 1, len(held))
    assert state["zero_ranges"] == [{"start": 44, "end": 46}]
    assert state["chunk"]["offset"] == 46
    patched = apply_patch(client, prog["id"], held, state)
    assert patched == fetch_full(client, prog["id"], 2)


def test_resume_before_any_new_bytes_and_large_gap(client):
    # Breakpoint inside A, with the rest of the programme not yet received.
    a = upload(client, make_wav([1, 2, 3, 4]))
    prog = programme(
        client,
        "Gap",
        [{"recording_id": a["id"], "start_sample": 0, "end_sample": 4}],
    )
    publish(client, prog["id"])
    v1 = fetch_full(client, prog["id"], 1)
    held = v1[:45]
    client.post(f"/recordings/{a['id']}/revoke")
    state = resume(client, prog["id"], 1, len(held))
    assert state["zero_ranges"] == [{"start": 44, "end": 45}]
    assert apply_patch(client, prog["id"], held, state) == fetch_full(
        client, prog["id"], 2
    )


def test_resume_metadata_only_uses_stream_url(client):
    a = upload(client, make_wav([1, 2, 3, 4]))
    prog = programme(
        client,
        "Meta",
        [{"recording_id": a["id"], "start_sample": 0, "end_sample": 4}],
    )
    publish(client, prog["id"])
    v1 = fetch_full(client, prog["id"], 1)
    held = v1[:50]
    client.post(f"/recordings/{a['id']}/revoke")
    response = client.post(
        f"/programmes/{prog['id']}/resume",
        json={
            "version": 1,
            "received_prefix_bytes": 50,
            "max_bytes": 999,
            "include_bytes": False,
        },
    ).json()
    assert response["chunk"]["base64"] is None
    assert response["chunk"]["length"] == 0
    assert apply_patch(client, prog["id"], held, response) == fetch_full(
        client, prog["id"], 2
    )


def test_resume_reports_only_newly_silenced_ranges(client):
    a = upload(client, make_wav([1, 2, 3, 4]))
    b = upload(client, make_wav([5, 6, 7, 8]))
    prog = programme(
        client,
        "Two revocations",
        [
            {"recording_id": a["id"], "start_sample": 0, "end_sample": 4},
            {"recording_id": b["id"], "start_sample": 0, "end_sample": 4},
        ],
    )
    publish(client, prog["id"])
    v1 = fetch_full(client, prog["id"], 1)
    # Second revocation always happens; first listener resumes afterwards.
    client.post(f"/recordings/{b['id']}/revoke")  # v2: B silent
    held = v1  # listener has the whole v1 file
    client.post(f"/recordings/{a['id']}/revoke")  # v3: A and B silent

    state = resume(client, prog["id"], 1, len(held))
    assert state["current_version"] == 3
    # The listener skipped v2. Relative to v1, both A and B are now silent,
    # so the whole audio area must be zeroed even though only A changed in
    # the most recent version.
    assert state["zero_ranges"] == [
        {"start": 44, "end": 60},
    ]
    patched = apply_patch(client, prog["id"], held, state)
    assert patched == fetch_full(client, prog["id"], 3)
    assert audio_of(patched) == [0] * 8


def test_resume_from_already_current_version_has_no_patch(client):
    a = upload(client, make_wav([1, 2, 3, 4]))
    prog = programme(
        client,
        "Current",
        [{"recording_id": a["id"], "start_sample": 0, "end_sample": 4}],
    )
    publish(client, prog["id"])
    client.post(f"/recordings/{a['id']}/revoke")
    v2 = fetch_full(client, prog["id"], 2)
    held = v2[:50]
    state = resume(client, prog["id"], 2, len(held))
    assert state["current_version"] == 2
    assert state["zero_ranges"] == []
    assert apply_patch(client, prog["id"], held, state) == v2


def test_resume_rejects_bad_arguments(client):
    a = upload(client, make_wav([1, 2, 3, 4]))
    prog = programme(
        client,
        "Bad",
        [{"recording_id": a["id"], "start_sample": 0, "end_sample": 4}],
    )
    publish(client, prog["id"])

    def call(**body):
        return client.post(f"/programmes/{prog['id']}/resume", json=body)

    assert call(version=1, received_prefix_bytes=0, max_bytes=0).status_code == 422
    assert call(version=5, received_prefix_bytes=0, max_bytes=1).status_code == 409
    assert call(version=1, received_prefix_bytes=9999, max_bytes=1).status_code == 422
    assert call(version=0, received_prefix_bytes=10, max_bytes=1).status_code == 422
    assert call(version=1, received_prefix_bytes=-1, max_bytes=1).status_code == 422


def test_resume_of_unpublished_programme_conflicts(client):
    a = upload(client, make_wav([1, 2, 3, 4]))
    prog = programme(
        client,
        "Draft",
        [{"recording_id": a["id"], "start_sample": 0, "end_sample": 4}],
    )
    response = client.post(
        f"/programmes/{prog['id']}/resume",
        json={"version": 0, "received_prefix_bytes": 0, "max_bytes": 10},
    )
    assert response.status_code == 409


def test_revocation_without_published_programme_is_a_noop(client):
    a = upload(client, make_wav([1, 2, 3, 4]))
    programme(
        client,
        "Draft only",
        [{"recording_id": a["id"], "start_sample": 0, "end_sample": 4}],
    )
    result = client.post(f"/recordings/{a['id']}/revoke").json()
    assert result["affected_programmes"] == []


def test_multiple_programmes_using_recording_all_advance(client):
    a = upload(client, make_wav([1, 2, 3, 4]))
    p1 = programme(
        client,
        "One",
        [{"recording_id": a["id"], "start_sample": 0, "end_sample": 2}],
    )
    p2 = programme(
        client,
        "Two",
        [{"recording_id": a["id"], "start_sample": 2, "end_sample": 4}],
    )
    publish(client, p1["id"])
    publish(client, p2["id"])
    result = client.post(f"/recordings/{a['id']}/revoke").json()
    assert {item["programme_id"] for item in result["affected_programmes"]} == {
        p1["id"],
        p2["id"],
    }
    assert audio_of(fetch_full(client, p1["id"], 2)) == [0, 0]
    assert audio_of(fetch_full(client, p2["id"], 2)) == [0, 0]


def test_chunked_download_survives_midstream_revocation(client):
    """A listener streams in small chunks while a licence is withdrawn."""

    a = upload(client, make_wav(list(range(0, 400, 4))))       # 100 frames
    b = upload(client, make_wav(list(range(-400, 0, 4))))      # 100 frames
    prog = programme(
        client,
        "Streaming",
        [
            {"recording_id": a["id"], "start_sample": 0, "end_sample": 100},
            {"recording_id": b["id"], "start_sample": 0, "end_sample": 100},
        ],
    )
    publish(client, prog["id"])
    v1 = fetch_full(client, prog["id"], 1)
    assert len(v1) == 44 + 400

    held = bytearray()
    chunk = 37
    revoked = False
    while len(held) < len(v1):
        if not revoked and len(held) >= 100:
            client.post(f"/recordings/{a['id']}/revoke")
            revoked = True
        # Before the first byte the listener holds no version; afterwards it
        # holds bytes of version 1, which it keeps claiming even once the
        # programme has advanced to version 2.
        held_version = 1 if held else 0
        state = resume(
            client, prog["id"], held_version, len(held), max_bytes=chunk
        )
        for interval in state["zero_ranges"]:
            for index in range(interval["start"], interval["end"]):
                held[index] = 0
        held.extend(base64.b64decode(state["chunk"]["base64"]))

    v2 = fetch_full(client, prog["id"], 2)
    assert bytes(held) == v2
    # A's 100 frames occupy 200 bytes; they are now silence. B is untouched.
    assert v2[44:244] == b"\x00" * 200
    assert v2[244:] == v1[244:]


def test_recording_used_twice_is_fully_silenced(client):
    a = upload(client, make_wav([1, 2, 3, 4, 5, 6]))
    prog = programme(
        client,
        "Twice",
        [
            {"recording_id": a["id"], "start_sample": 0, "end_sample": 2},
            {"recording_id": a["id"], "start_sample": 4, "end_sample": 6},
        ],
    )
    publish(client, prog["id"])
    assert audio_of(fetch_full(client, prog["id"], 1)) == [1, 2, 5, 6]
    client.post(f"/recordings/{a['id']}/revoke")
    v2 = fetch_full(client, prog["id"], 2)
    assert audio_of(v2) == [0, 0, 0, 0]
    assert v2[44:] == b"\x00" * 8


def test_slices_across_silence_audio_boundary(client):
    a = upload(client, make_wav([11, 12, 13, 14]))
    b = upload(client, make_wav([21, 22, 23, 24]))
    prog = programme(
        client,
        "Boundary",
        [
            {"recording_id": a["id"], "start_sample": 0, "end_sample": 4},
            {"recording_id": b["id"], "start_sample": 0, "end_sample": 4},
        ],
    )
    publish(client, prog["id"])
    client.post(f"/recordings/{a['id']}/revoke")
    v2 = fetch_full(client, prog["id"], 2)
    boundary = 44 + 8  # between A (silence) and B (audio)
    for offset in (boundary - 3, boundary - 1, boundary, boundary + 1):
        for length in (1, 2, 3, 7, 50):
            response = client.get(
                f"/programmes/{prog['id']}/versions/2/stream",
                params={"offset": offset, "length": length},
            )
            expected_end = min(len(v2), offset + length)
            assert response.content == v2[offset:expected_end], (
                offset,
                length,
            )
