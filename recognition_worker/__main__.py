"""Entry point for `python -m recognition_worker`."""

from __future__ import annotations

import asyncio
import logging
import os
import sys

from recognition_worker.server import run_server

DEFAULT_ADDRESS = "unix:/run/byparr-recognition/worker.sock"
DEFAULT_ENGINE = "fixture"


def main() -> int:
    """Configure logging and run the recognition worker."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stderr,
    )
    address = os.environ.get("WORKER_ADDRESS", DEFAULT_ADDRESS)
    engine_name = os.environ.get("WORKER_ENGINE", DEFAULT_ENGINE)
    try:
        asyncio.run(run_server(address=address, engine_name=engine_name))
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
