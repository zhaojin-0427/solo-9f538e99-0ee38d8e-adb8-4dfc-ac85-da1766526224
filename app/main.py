"""FastAPI application factory and dependency wiring."""

from __future__ import annotations

import base64
import contextlib

from fastapi import Depends, FastAPI, File, Query, Request, UploadFile
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from .config import Settings
from .db import Database
from .errors import ArchiveError, RangeNotSatisfiableError, ValidationError
from .reader import ProgrammeReader
from .schemas import (
    ProgrammeCreate,
    ProgrammeOut,
    RecordingOut,
    ResumeRequest,
    ResumeResponse,
    RevokeOut,
    SelectionReplace,
)
from .service import ArchiveService, SelectionInput
from .storage import RecordingStorage
from .verification import RecordingVerifier

API_TITLE = "Community Radio Programme Archive"
API_DESCRIPTION = """
Upload 48 kHz / 16-bit / mono PCM WAV recordings, cut half-open sample
ranges into a programme, publish an immutable programme grid, and serve
listeners a resumable, byte-exact programme stream.

Withdrawing a recording's licence publishes a new programme version in
which every use of that recording becomes an equal-length run of zero
bytes. Every other byte of the programme stays identical, so the file
header and the audio payload remain safely byte-sliceable. Programmes are
never re-encoded or stored as a second WAV; streaming reads only the
original audio frames a requested range actually needs.
"""


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    database = Database(settings.database_path)
    storage = RecordingStorage(settings.media_root, settings.max_upload_bytes)
    database.initialize()
    storage.initialize()
    verifier = RecordingVerifier(database, storage)
    service = ArchiveService(database, storage, settings.media_root, verifier)
    reader = ProgrammeReader(database, settings.media_root)

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        database.initialize()
        storage.initialize()
        yield

    app = FastAPI(
        title=API_TITLE,
        description=API_DESCRIPTION,
        version="1.0.0",
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.db = database
    app.state.storage = storage
    app.state.service = service
    app.state.reader = reader

    def get_service(request: Request) -> ArchiveService:
        return request.app.state.service

    def get_reader(request: Request) -> ProgrammeReader:
        return request.app.state.reader

    def get_settings(request: Request) -> Settings:
        return request.app.state.settings

    # ------------------------------------------------------------------
    # Error handling
    # ------------------------------------------------------------------
    @app.exception_handler(ArchiveError)
    async def archive_error_handler(request: Request, exc: ArchiveError):
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {
                    "code": exc.code,
                    "message": exc.message,
                    "details": exc.details,
                }
            },
        )

    @app.exception_handler(RequestValidationError)
    async def request_validation_handler(
        request: Request, exc: RequestValidationError
    ):
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "request_validation_error",
                    "message": "the request body or query is invalid",
                    "details": {"errors": jsonable_encoder(exc.errors())},
                }
            },
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_error_handler(
        request: Request, exc: StarletteHTTPException
    ):
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {
                    "code": "http_error",
                    "message": str(exc.detail),
                    "details": {},
                }
            },
        )

    # ------------------------------------------------------------------
    # Recordings
    # ------------------------------------------------------------------
    @app.post(
        "/recordings",
        status_code=201,
        tags=["recordings"],
        summary="Upload a PCM WAV recording",
        response_model=RecordingOut,
    )
    def upload_recording(
        file: UploadFile = File(
            ...,
            description="48 kHz, 16-bit, mono, uncompressed PCM WAV file",
        ),
        svc: ArchiveService = Depends(get_service),
    ):
        record = svc.create_recording(file.file, file.filename or "")
        return _recording_dict(
            record, svc.get_recording_verification(record.id)
        )

    @app.get(
        "/recordings",
        tags=["recordings"],
        summary="List recordings",
        response_model=list[RecordingOut],
    )
    def list_recordings(svc: ArchiveService = Depends(get_service)):
        return [
            _recording_dict(r, svc.get_recording_verification(r.id))
            for r in svc.list_recordings()
        ]

    @app.get(
        "/recordings/{recording_id}",
        tags=["recordings"],
        summary="Inspect a recording",
        response_model=RecordingOut,
    )
    def get_recording(
        recording_id: str, svc: ArchiveService = Depends(get_service)
    ):
        record = svc.get_recording(recording_id)
        return _recording_dict(
            record, svc.get_recording_verification(recording_id)
        )

    @app.post(
        "/recordings/{recording_id}/revoke",
        tags=["recordings"],
        summary="Withdraw a recording's licence",
        description=(
            "Marks the recording as revoked and publishes a new version of "
            "every published programme that uses it, replacing each use with "
            "an equal-length run of zero bytes. The version of a programme "
            "that a listener holds is never changed."
        ),
        response_model=RevokeOut,
    )
    def revoke_recording(
        recording_id: str, svc: ArchiveService = Depends(get_service)
    ):
        return svc.revoke_recording(recording_id)

    # ------------------------------------------------------------------
    # Programmes
    # ------------------------------------------------------------------
    @app.post(
        "/programmes",
        status_code=201,
        tags=["programmes"],
        summary="Create a draft programme from sample ranges",
        description=(
            "Selections are half-open sample ranges: [start_sample, "
            "end_sample). They are concatenated in the given order."
        ),
        response_model=ProgrammeOut,
    )
    def create_programme(
        body: ProgrammeCreate, svc: ArchiveService = Depends(get_service)
    ):
        selections = _to_selection_inputs(body)
        return svc.create_programme(body.title.strip(), selections)

    @app.get(
        "/programmes",
        tags=["programmes"],
        summary="List programmes",
        response_model=list[ProgrammeOut],
    )
    def list_programmes(svc: ArchiveService = Depends(get_service)):
        return svc.list_programmes()

    @app.get(
        "/programmes/{programme_id}",
        tags=["programmes"],
        summary="Inspect a programme and its versions",
        response_model=ProgrammeOut,
    )
    def get_programme(
        programme_id: str, svc: ArchiveService = Depends(get_service)
    ):
        return svc.get_programme(programme_id)

    @app.put(
        "/programmes/{programme_id}/selections",
        tags=["programmes"],
        summary="Replace the selections of a draft programme",
        response_model=ProgrammeOut,
    )
    def replace_selections(
        programme_id: str,
        body: SelectionReplace,
        svc: ArchiveService = Depends(get_service),
    ):
        return svc.replace_selections(
            programme_id, _to_selection_inputs(body)
        )

    @app.post(
        "/programmes/{programme_id}/publish",
        tags=["programmes"],
        summary="Publish a programme (freezes its grid)",
        response_model=ProgrammeOut,
    )
    def publish_programme(
        programme_id: str, svc: ArchiveService = Depends(get_service)
    ):
        return svc.publish_programme(programme_id)

    # ------------------------------------------------------------------
    # Programme stream
    # ------------------------------------------------------------------
    @app.get(
        "/programmes/{programme_id}/versions/{version}/stream",
        tags=["stream"],
        summary="Read raw programme bytes for one pinned version",
        description=(
            "Always serves the requested version, even if a newer version "
            "has since been published. The 44-byte header is a canonical "
            "PCM header, so arbitrary byte ranges are valid. Accepts either "
            "the ``offset``/``length`` query parameters or a standard "
            "single-range ``Range: bytes=...`` header."
        ),
        responses={
            200: {
                "content": {"application/octet-stream": {}},
                "description": "Raw programme bytes in the requested range",
            },
            206: {
                "content": {"application/octet-stream": {}},
                "description": "Partial content (Range request)",
            },
        },
    )
    def stream_version(
        request: Request,
        programme_id: str,
        version: int,
        offset: int = Query(0, ge=0, description="Start byte offset"),
        length: int | None = Query(
            None, ge=1, description="Maximum number of bytes to return"
        ),
        rd: ProgrammeReader = Depends(get_reader),
        cfg: Settings = Depends(get_settings),
    ):
        layout = rd.load_layout(programme_id, version)
        size = layout.byte_size

        range_header = request.headers.get("range")
        status_code = 200
        if range_header:
            start, end = _parse_range_header(range_header, size)
            status_code = 206
        else:
            start = offset
            if start > size:
                raise ValidationError("offset exceeds the programme size")
            if length is None:
                length = size - start
            length = min(length, cfg.max_stream_chunk_bytes)
            end = min(size, start + length)

        headers = {
            "X-Programme-Version": str(layout.version),
            "X-Programme-Size": str(size),
            "Accept-Ranges": "bytes",
            "Content-Length": str(end - start),
        }
        if status_code == 206:
            headers["Content-Range"] = f"bytes {start}-{end - 1}/{size}"
        return StreamingResponse(
            rd.iter_range(layout, start, end),
            status_code=status_code,
            media_type="application/octet-stream",
            headers=headers,
        )

    @app.post(
        "/programmes/{programme_id}/resume",
        tags=["stream"],
        summary="Resume a partial programme download across versions",
        description=(
            "The listener submits the version it holds, the number of bytes "
            "of the programme file it has already received (the prefix "
            "always starts at byte 0) and the maximum number of new bytes it "
            "wants. The response pins a single version and reports: the "
            "current version, the ranges inside the received prefix that "
            "must be overwritten with zeros because the held version had "
            "audio there, and the new bytes starting at the old breakpoint. "
            "Apply the zero ranges first, then append the new bytes."
        ),
        response_model=ResumeResponse,
    )
    def resume_download(
        programme_id: str,
        body: ResumeRequest,
        rd: ProgrammeReader = Depends(get_reader),
        cfg: Settings = Depends(get_settings),
    ):
        layout, state = rd.resume_snapshot(
            programme_id,
            body.version,
            body.received_prefix_bytes,
        )
        start = state["received_prefix_bytes"]
        if body.include_bytes:
            end = min(
                layout.byte_size,
                start + min(body.max_bytes, cfg.max_stream_chunk_bytes),
            )
            payload = rd.read_bytes(layout, start, end)
        else:
            # Metadata-only response: the listener follows ``stream_url``.
            end = start
            payload = b""
        chunk = {
            "offset": start,
            "length": end - start,
            "next_offset": end,
            "base64": (
                base64.b64encode(payload).decode("ascii")
                if body.include_bytes
                else None
            ),
        }
        return {
            "programme_id": state["programme_id"],
            "held_version": state["held_version"],
            "current_version": state["current_version"],
            "file_size": state["file_size"],
            "received_prefix_bytes": state["received_prefix_bytes"],
            "zero_ranges": [
                {"start": s, "end": e} for s, e in state["zero_ranges"]
            ],
            "silenced_ranges": [
                {"start": s, "end": e} for s, e in state["silenced_ranges"]
            ],
            "chunk": chunk,
            "stream_url": (
                f"/programmes/{programme_id}/versions/"
                f"{state['current_version']}/stream?offset={start}"
                f"&length={min(body.max_bytes, cfg.max_stream_chunk_bytes)}"
            ),
        }

    @app.get("/healthz", tags=["ops"], summary="Health check")
    def healthz():
        return {"status": "ok"}

    return app


def _recording_dict(record, verification=None) -> dict:
    return {
        "id": record.id,
        "original_filename": record.original_filename,
        "sha256": record.sha256,
        "sample_rate": record.sample_rate,
        "channels": record.channels,
        "bits_per_sample": record.bits_per_sample,
        "frame_count": record.frame_count,
        "duration_seconds": record.frame_count / record.sample_rate,
        "file_size": record.file_size,
        "created_at": record.created_at,
        "revoked": record.revoked,
        "revoked_at": record.revoked_at,
        "verification": (
            {
                "status": verification.status,
                "frame_count": verification.frame_count,
                "data_offset": verification.data_offset,
                "data_length": verification.data_length,
                "reason": verification.reason,
                "checked_at": verification.checked_at,
            }
            if verification is not None
            else None
        ),
    }


def _to_selection_inputs(body) -> list[SelectionInput]:
    return [
        SelectionInput(
            selection.recording_id,
            selection.start_sample,
            selection.end_sample,
        )
        for selection in body.selections
    ]


def _parse_range_header(value: str, size: int) -> tuple[int, int]:
    """Parse a single HTTP byte range such as ``bytes=100-199``.

    ``suffix`` ranges (``bytes=-500``) are supported; multiple ranges are
    rejected because the programme is served as one contiguous byte area.
    """

    if not value.lower().startswith("bytes="):
        raise ValidationError("only single 'bytes' ranges are supported")
    spec = value[6:].strip()
    if "," in spec:
        raise ValidationError("multiple ranges are not supported")
    if "-" not in spec:
        raise ValidationError("malformed Range header")
    first, last = spec.split("-", 1)
    first = first.strip()
    last = last.strip()
    try:
        if first == "":
            if last == "":
                raise ValueError
            suffix = int(last)
            if suffix <= 0:
                raise ValueError
            start = max(0, size - suffix)
            end = size
        else:
            start = int(first)
            end = int(last) + 1 if last else size
    except ValueError as exc:
        raise ValidationError("malformed Range header") from exc
    if start < 0 or start >= size or end <= start:
        raise RangeNotSatisfiableError(
            "the requested range is not satisfiable",
            details={"size": size},
        )
    return start, min(end, size)
