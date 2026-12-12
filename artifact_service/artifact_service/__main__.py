"""Run the artifact service with a real local HTTP server.

Usage::

    python -m artifact_service [--host 127.0.0.1] [--port 8000]
"""

from __future__ import annotations

import argparse
import tempfile
from pathlib import Path

import uvicorn

from .app import create_app
from .store import ArtifactStore


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument(
        "--spool-dir",
        default=tempfile.mkdtemp(prefix="artifact-spool-"),
    )
    parser.add_argument("--fresh-for-seconds", type=int, default=60)
    args = parser.parse_args()

    store = ArtifactStore(
        Path(args.spool_dir),
        fresh_for_seconds=args.fresh_for_seconds,
    )
    app = create_app(store)
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
