"""Domain errors mapped to HTTP responses by the application."""

from __future__ import annotations


class ArchiveError(Exception):
    """Base class for expected, client-facing failures."""

    status_code = 400
    code = "archive_error"

    def __init__(self, message: str, *, details: dict | None = None):
        super().__init__(message)
        self.message = message
        self.details = details or {}


class NotFoundError(ArchiveError):
    status_code = 404
    code = "not_found"


class ConflictError(ArchiveError):
    status_code = 409
    code = "conflict"


class ValidationError(ArchiveError):
    status_code = 422
    code = "validation_error"


class MediaFormatError(ArchiveError):
    status_code = 415
    code = "media_format_error"


class PayloadTooLargeError(ArchiveError):
    status_code = 413
    code = "payload_too_large"


class StorageError(ArchiveError):
    status_code = 500
    code = "media_unavailable"


class RangeNotSatisfiableError(ArchiveError):
    status_code = 416
    code = "range_not_satisfiable"
