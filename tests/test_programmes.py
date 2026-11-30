"""Programme grid construction, publishing and immutable versions."""

from __future__ import annotations

import struct

from tests.conftest import (
    fetch_full,
    make_wav,
    programme,
    publish,
    upload,
)


def audio_of(pcm_file: bytes) -> list[int]:
    body = pcm_file[44:]
    return list(struct.unpack("<%dh" % (len(body) // 2), body))


def test_selections_are_half_open_and_concatenated(client):
    wav = make_wav([10, 20, 30, 40, 50, 60])
    rec = upload(client, wav)
    prog = programme(
        client,
        "Cut",
        [{"recording_id": rec["id"], "start_sample": 1, "end_sample": 4}],
    )
    publish(client, prog["id"])
    full = fetch_full(client, prog["id"], 1)
    assert audio_of(full) == [20, 30, 40]
    assert len(full) == prog["byte_size"] == 44 + 3 * 2


def test_multiple_selections_preserve_order(client):
    a = upload(client, make_wav([1, 2, 3, 4]))
    b = upload(client, make_wav([-1, -2, -3, -4]))
    prog = programme(
        client,
        "Order",
        [
            {"recording_id": b["id"], "start_sample": 1, "end_sample": 3},
            {"recording_id": a["id"], "start_sample": 0, "end_sample": 2},
        ],
    )
    publish(client, prog["id"])
    assert audio_of(fetch_full(client, prog["id"], 1)) == [-2, -3, 1, 2]


def test_rejects_degenerate_and_out_of_range_selections(client):
    rec = upload(client, make_wav([1, 2, 3, 4]))
    bad_ranges = [
        (2, 2),
        (3, 1),
        (0, 5),
        (-1, 2),
    ]
    for start, end in bad_ranges:
        response = client.post(
            "/programmes",
            json={
                "title": "bad",
                "selections": [
                    {
                        "recording_id": rec["id"],
                        "start_sample": start,
                        "end_sample": end,
                    }
                ],
            },
        )
        assert response.status_code == 422, (start, end, response.text)


def test_unknown_recording_is_404(client):
    response = client.post(
        "/programmes",
        json={
            "title": "x",
            "selections": [
                {"recording_id": "nope", "start_sample": 0, "end_sample": 2}
            ],
        },
    )
    assert response.status_code == 404


def test_published_grid_is_frozen(client):
    rec = upload(client, make_wav([1, 2, 3, 4]))
    prog = programme(
        client,
        "Frozen",
        [{"recording_id": rec["id"], "start_sample": 0, "end_sample": 2}],
    )
    publish(client, prog["id"])
    response = client.put(
        f"/programmes/{prog['id']}/selections",
        json={
            "selections": [
                {
                    "recording_id": rec["id"],
                    "start_sample": 0,
                    "end_sample": 4,
                }
            ]
        },
    )
    assert response.status_code == 409
    assert audio_of(fetch_full(client, prog["id"], 1)) == [1, 2]


def test_draft_can_be_edited_before_publish(client):
    rec = upload(client, make_wav([1, 2, 3, 4]))
    prog = programme(
        client,
        "Draft",
        [{"recording_id": rec["id"], "start_sample": 0, "end_sample": 2}],
    )
    response = client.put(
        f"/programmes/{prog['id']}/selections",
        json={
            "selections": [
                {
                    "recording_id": rec["id"],
                    "start_sample": 2,
                    "end_sample": 4,
                }
            ]
        },
    )
    assert response.status_code == 200
    publish(client, prog["id"])
    assert audio_of(fetch_full(client, prog["id"], 1)) == [3, 4]


def test_cannot_publish_twice(client):
    rec = upload(client, make_wav([1, 2, 3, 4]))
    prog = programme(
        client,
        "Once",
        [{"recording_id": rec["id"], "start_sample": 0, "end_sample": 2}],
    )
    publish(client, prog["id"])
    response = client.post(f"/programmes/{prog['id']}/publish")
    assert response.status_code == 409


def test_stream_supports_arbitrary_byte_slices(client):
    a = upload(client, make_wav([100, 200, 300, 400]))
    b = upload(client, make_wav([-100, -200, -300, -400]))
    prog = programme(
        client,
        "Slice",
        [
            {"recording_id": a["id"], "start_sample": 0, "end_sample": 4},
            {"recording_id": b["id"], "start_sample": 0, "end_sample": 4},
        ],
    )
    publish(client, prog["id"])
    full = fetch_full(client, prog["id"], 1)
    for start in range(0, len(full)):
        for length in (1, 3, 7, 20, 1000):
            response = client.get(
                f"/programmes/{prog['id']}/versions/1/stream",
                params={"offset": start, "length": length},
            )
            assert response.status_code == 200
            end = min(len(full), start + length)
            assert response.content == full[start:end]


def test_http_range_header_matches_query_slicing(client):
    rec = upload(client, make_wav(list(range(30))))
    prog = programme(
        client,
        "Range",
        [{"recording_id": rec["id"], "start_sample": 0, "end_sample": 30}],
    )
    publish(client, prog["id"])
    full = fetch_full(client, prog["id"], 1)
    response = client.get(
        f"/programmes/{prog['id']}/versions/1/stream",
        headers={"Range": "bytes=40-59"},
    )
    assert response.status_code == 206
    assert response.content == full[40:60]
    assert response.headers["content-range"] == f"bytes 40-59/{len(full)}"
    suffix = client.get(
        f"/programmes/{prog['id']}/versions/1/stream",
        headers={"Range": "bytes=-10"},
    )
    assert suffix.content == full[-10:]


def test_unknown_version_is_404(client):
    rec = upload(client, make_wav([1, 2, 3, 4]))
    prog = programme(
        client,
        "V",
        [{"recording_id": rec["id"], "start_sample": 0, "end_sample": 2}],
    )
    publish(client, prog["id"])
    response = client.get(f"/programmes/{prog['id']}/versions/9/stream")
    assert response.status_code == 404


def test_draft_has_no_stream(client):
    rec = upload(client, make_wav([1, 2, 3, 4]))
    prog = programme(
        client,
        "D",
        [{"recording_id": rec["id"], "start_sample": 0, "end_sample": 2}],
    )
    response = client.get(f"/programmes/{prog['id']}/versions/1/stream")
    assert response.status_code == 409


def test_http_range_unsatisfiable_is_416(client):
    rec = upload(client, make_wav([1, 2, 3, 4]))
    prog = programme(
        client,
        "R416",
        [{"recording_id": rec["id"], "start_sample": 0, "end_sample": 4}],
    )
    publish(client, prog["id"])
    response = client.get(
        f"/programmes/{prog['id']}/versions/1/stream",
        headers={"Range": "bytes=9999-10000"},
    )
    assert response.status_code == 416
