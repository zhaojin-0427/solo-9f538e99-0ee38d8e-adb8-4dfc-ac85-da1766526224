# Community Radio Programme Archive

A FastAPI service for a community radio station that must keep serving a
published programme after one of its source recordings loses its licence.

Upload 48 kHz / 16-bit / mono uncompressed PCM WAV recordings, cut
half-open sample ranges into an ordered programme, publish it (the
programme grid is then frozen), and let listeners resume partial downloads
across licence withdrawals.

- Interactive API docs: <http://localhost:8000/docs>
- OpenAPI schema: <http://localhost:8000/openapi.json>
- Health check: `/healthz`

## Run with Docker Compose

```bash
docker compose up --build
```

State (SQLite database and the original WAV uploads) lives in the
`radio-data` volume under `/data`, so it survives restarts. Configuration
is read from environment variables:

| Variable | Default | Meaning |
| --- | --- | --- |
| `RADIO_DB_PATH` | `data/radio.db` | SQLite file |
| `RADIO_MEDIA_ROOT` | `data/media` | Directory for original uploads |
| `RADIO_MAX_UPLOAD_BYTES` | `536870912` | Upload size limit |
| `RADIO_MAX_STREAM_CHUNK_BYTES` | `4194304` | Max bytes in one stream/resume response |

## Run locally

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
uvicorn app.asgi:app --reload
```

Tests:

```bash
pytest -q
```

## Data model

SQLite tables (`app/db.py`):

* `recordings` — original upload, its WAV format facts, the byte offset and
  length of the audio payload, and `revoked_at`.
* `recording_verifications` — on-demand re-check results for stored WAVs
  (status, verified frame count/payload location and reason). Rows are
  created lazily and reused across restarts.
* `programmes` — title, status (`draft`/`published`), `current_version`,
  total PCM length and file size.
* `selections` — ordered half-open sample ranges, each resolved to a byte
  offset/length inside its source recording.
* `programme_versions` — immutable per-version patch state:
  `silenced_ranges` (absolute byte ranges of the virtual programme file that
  are zero-filled in that version) and `revoked_recording_ids`.
* `revocations` — audit trail of licence withdrawals.

Because all of this is on disk, a listener can resume with an old version
number after a process or container restart.

## WAV payload rule: the three-way intersection

A playable sample has to lie, simultaneously, inside:

1. the `data` chunk as declared by its own size field,
2. the RIFF container as declared by the RIFF size field
   (`RIFF` end = `8 + riff_size`; bytes appended past it are never part of
   the WAVE document), and
3. the bytes physically present in the file.

Only whole frames (multiples of `block_align`) inside that intersection are
counted; a trailing partial frame is dropped. This means a `data` chunk that
declares past the RIFF end, trailing junk after the RIFF container, and a
filesystem-truncated chunk can never contribute addressable samples. The
original upload is still preserved byte-for-byte.

### On-demand verification of legacy recordings

Recordings stored by older builds may have metadata that over-counts
samples. Opening an existing database never scans media files. A recording
is verified only when it is actually needed — when a draft selection
references it or when a programme using it is published — by hashing the
stored file (it must match its recorded `sha256`) and re-parsing it under
the intersection rule. The result, including failure, is written to
`recording_verifications` and reused across restarts; recording responses
expose it under `verification` (`null` when never checked).

Disk access runs outside every SQLite transaction and is serialised per
recording, so one unreadable or stuck file can only block callers waiting on
that recording; publishing and downloading unrelated programmes continues.
Delivery of an already published programme never triggers a check: pinned
versions are reproduced byte-for-byte from the frozen grid.

## The virtual programme file

A published programme is never written out as a new WAV. It is a virtual
file made of:

1. a deterministic 44-byte canonical RIFF/WAVE header whose `data` size is
   the total PCM byte length of the programme, then
2. the concatenated audio frames of the programme's selections, in order.

Consequences:

* The header depends only on the format contract and the (fixed) PCM
  length, so every version of a programme has an identical header.
* Any byte range is well defined and independently fetchable.
* Withdrawing a licence zeroes exactly the bytes of that recording's
  selections — same offsets, same lengths — and changes nothing else, so a
  partial download can be patched in place.
* Streaming reads only the original source frames that the requested range
  actually overlaps; silenced ranges are generated as zeros without
  touching any recording file.

## Endpoints

### Recordings

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/recordings` | Upload a WAV (`multipart/form-data`, field `file`) |
| `GET` | `/recordings` | List recordings |
| `GET` | `/recordings/{id}` | Inspect one recording |
| `POST` | `/recordings/{id}/revoke` | Withdraw its licence and publish new versions |

Only uncompressed (`audio_format == 1`), 48 000 Hz, 16-bit, mono PCM is
accepted; anything else returns `415`. Extra RIFF chunks (e.g. `LIST`) are
skipped. The playable payload is the data-chunk/RIFF/file intersection
described above: a truncated `data` chunk is clamped to the bytes actually
present inside the RIFF container, and trailing bytes beyond any declared
limit are ignored.

### Publishing legacy drafts

A draft created before the intersection rule may still reference phantom
samples. Publishing re-verifies every recording the draft actually uses and
checks each selection against the verified payload. An out-of-bounds
selection fails with `422`, naming both the recording and the selection
position; the draft itself is left untouched so it can be re-cut and
published again. Selections that stay within the playable range publish
normally.

### Programmes

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/programmes` | Create a draft from ordered selections |
| `GET` | `/programmes` | List programmes |
| `GET` | `/programmes/{id}` | Programme, selections and version history |
| `PUT` | `/programmes/{id}/selections` | Replace selections while still a draft |
| `POST` | `/programmes/{id}/publish` | Publish; freezes the grid |
| `GET` | `/programmes/{id}/versions/{v}/stream` | Raw bytes of one pinned version |

Selections use half-open sample ranges `[start_sample, end_sample)` and are
concatenated in order:

```json
{
  "title": "Evening transmission",
  "selections": [
    {"recording_id": "…", "start_sample": 48000, "end_sample": 96000},
    {"recording_id": "…", "start_sample": 0, "end_sample": 24000}
  ]
}
```

The stream endpoint accepts `offset`/`length` query parameters or a
standard single `Range: bytes=…` header and returns `206` for ranges.

### Withdrawal

```
POST /recordings/{recording_id}/revoke
```

Every published programme using the recording gets a new version in which
all of that recording's selections are replaced by zero bytes of identical
length. Old versions remain byte-for-byte reproducible.

### Resuming a download

```
POST /programmes/{programme_id}/resume
{
  "version": 1,                  // version the listener holds; 0 = nothing yet
  "received_prefix_bytes": 131072,
  "max_bytes": 65536,
  "include_bytes": true          // false → metadata only, fetch via stream_url
}
```

Response:

```json
{
  "programme_id": "…",
  "held_version": 1,
  "current_version": 2,
  "file_size": 123456,
  "received_prefix_bytes": 131072,
  "zero_ranges": [{"start": 44, "end": 200}],
  "silenced_ranges": [{"start": 44, "end": 200}],
  "chunk": {
    "offset": 131072,
    "length": 65536,
    "next_offset": 196608,
    "base64": "…"
  },
  "stream_url": "/programmes/…/versions/2/stream?offset=131072&length=65536"
}
```

The client applies the version change as follows:

1. Overwrite every byte in `zero_ranges` of the held prefix with `0x00`.
2. Append the bytes in `chunk` (or fetch `stream_url`).
3. Repeat with `version = current_version` and
   `received_prefix_bytes = next_offset`.

`zero_ranges` are exactly the parts of the already-received prefix that are
silent in the current version but were audio in the held version. That is
all the client needs to patch: every other received byte is unchanged.

`zero_ranges` and `chunk` are produced from a single SQLite read
transaction that also selects `current_version`, so they always describe the
same version even if a licence is withdrawn concurrently. A first-time
listener sends `version: 0`, `received_prefix_bytes: 0`.

## Layout

```
app/
  config.py       settings from environment
  db.py           SQLite schema and transactions
  errors.py       domain errors → HTTP status codes
  intervals.py    half-open interval algebra
  main.py         FastAPI app, routes, error handlers
  reader.py       virtual file layout, byte ranges, resume snapshot
  schemas.py      Pydantic models (drive /docs)
  service.py      uploads, programmes, publishing, revocation
  storage.py      original upload storage
  verification.py lazy, cached on-demand WAV verification
  wav.py          WAV parsing (three-way intersection) and canonical header
tests/            pytest suite (upload, programmes, resume, persistence,
                  reads, WAV bounds, verification/legacy behaviour)
Dockerfile
docker-compose.yml
```
