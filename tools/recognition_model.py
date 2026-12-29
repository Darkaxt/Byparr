"""
Download or check the recognition worker's pinned model files.

usage: recognition_model.py fetch DIR | verify DIR
"""

# ruff: noqa: INP001, T201 - an operator's command line tool

from __future__ import annotations

import argparse
import shutil
import sys
import urllib.request
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from recognition_worker.engines.onnx_embedding import file_matches, read_description

HOST = "https://huggingface.co"
TIMEOUT_SECONDS = 60


def fetch_file(url: str, target: Path, entry: dict[str, Any]) -> bool:
    """Download one file; it gets its real name only once it is verified."""
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(f"{target.name}.part")
    try:
        with (
            urllib.request.urlopen(url, timeout=TIMEOUT_SECONDS) as source,  # noqa: S310 - pinned host
            partial.open("wb") as file,
        ):
            shutil.copyfileobj(source, file)
        if not file_matches(partial, entry):
            return False
        partial.replace(target)
    except OSError as error:
        print(f"error {entry['path']}: {error}")
        return False
    finally:
        partial.unlink(missing_ok=True)
    return True


def main(argv: list[str] | None = None) -> int:
    """Return 0 when every file is there with its pinned size and hash."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("fetch", "verify"))
    parser.add_argument("directory", type=Path)
    arguments = parser.parse_args(argv)

    model = read_description()
    base = f"{HOST}/{model['repository']}/resolve/{model['revision']}"
    failed = False
    for entry in model["files"]:
        target = arguments.directory / entry["path"]
        if file_matches(target, entry):
            state = "ok"
        elif arguments.command == "fetch" and fetch_file(
            f"{base}/{entry['path']}", target, entry
        ):
            state = "fetched"
        else:
            state = "MISMATCH"
            failed = True
        print(f"{state} {entry['path']}")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
