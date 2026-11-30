"""ASGI entrypoint.

``uvicorn app.asgi:app`` builds the application from the environment at start
time, so importing the package never touches the filesystem.
"""

from __future__ import annotations

from .main import create_app

app = create_app()
