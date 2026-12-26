"""Stage or verify the exact locked HTTP wheel overlay for Linux CPython 3.14."""

# ruff: noqa: INP001, D103, TRY003, T201 - standalone fixture/operator conventions.

import argparse
import hashlib
import platform
import tomllib
from pathlib import Path
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
ARCHES = {"amd64": "x86_64", "arm64": "aarch64"}
PACKAGES = {
    "certifi": "py3-none-any",
    "cffi": "cp314-cp314-manylinux2014_{arch}.manylinux_2_17_{arch}",
    "curl-cffi": "cp310-abi3-manylinux2014_{arch}.manylinux_2_17_{arch}",
    "pycparser": "py3-none-any",
}


def select_wheels(lock_path: Path, architecture: str) -> dict:
    arch = ARCHES[architecture]
    lock = tomllib.loads(lock_path.read_text(encoding="utf-8"))
    results = {}
    for name, tag in PACKAGES.items():
        (package,) = (p for p in lock["package"] if p["name"] == name)
        filename = (
            f"{name.replace('-', '_')}-{package['version']}-{tag.format(arch=arch)}.whl"
        )
        (wheel,) = (w for w in package["wheels"] if w["url"].endswith("/" + filename))
        if not wheel["url"].startswith("https://files.pythonhosted.org/packages/"):
            raise ValueError("Unexpected wheel origin")
        results[filename] = wheel
    return results


def validate(data: bytes, metadata: dict) -> None:
    if (
        len(data) != metadata["size"]
        or "sha256:" + hashlib.sha256(data).hexdigest() != metadata["hash"]
    ):
        raise ValueError("Wheel does not match uv.lock")


def verified_wheels(lock_path: Path, architecture: str) -> dict[str, bytes]:
    results = {}
    for filename, meta in select_wheels(lock_path, architecture).items():
        with urlopen(meta["url"], timeout=60) as response:  # noqa: S310 - locked origin and hash
            data = response.read(meta["size"] + 1)
        validate(data, meta)
        results[filename] = data
    return results


def verify_directory(directory: Path, lock_path: Path, architecture: str) -> None:
    selected = select_wheels(lock_path, architecture)
    if {file.name for file in directory.iterdir()} != set(selected):
        raise ValueError("Wheel overlay has missing or unexpected entries")
    for filename, meta in selected.items():
        file = directory / filename
        if (
            not file.is_file()
            or file.is_symlink()
            or file.stat().st_size != meta["size"]
        ):
            raise ValueError("Invalid wheel file")
        validate(file.read_bytes(), meta)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--lock", type=Path, default=ROOT / "uv.lock")
    parser.add_argument(
        "--arch",
        choices=ARCHES,
        default=next(
            (key for key, arch in ARCHES.items() if arch == platform.machine()), None
        ),
    )
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    if args.arch is None:
        parser.error("Specify a supported Linux target architecture")
    if not args.verify:
        wheels = verified_wheels(args.lock, args.arch)
        args.directory.mkdir(parents=True, exist_ok=True)
        for filename, data in wheels.items():
            (args.directory / filename).write_bytes(data)
    verify_directory(args.directory, args.lock, args.arch)
    print("Verified", len(PACKAGES), "locked HTTP wheels for", args.arch)
