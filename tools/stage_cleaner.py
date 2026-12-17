"""Prepare the one locked dependency overlay outside the offline Docker build."""

import argparse
import hashlib
import tomllib
from pathlib import Path
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
NAME = "lxml_html_clean-0.4.7-py3-none-any.whl"


def verified_wheel() -> bytes:
    """Use only the public wheel selected by this checkout's reviewed lock."""
    with (ROOT / "uv.lock").open("rb") as stream:
        lock = tomllib.load(stream)
    package, = (p for p in lock["package"] if p["name"] == "lxml-html-clean")
    wheel, = (w for w in package["wheels"] if w["url"].endswith("/" + NAME))
    if not wheel["url"].startswith("https://files.pythonhosted.org/packages/"):
        raise ValueError("Unexpected wheel origin")
    with urlopen(wheel["url"], timeout=30) as response:  # noqa: S310 - restricted origin and hash
        data = response.read(wheel["size"] + 1)
    if len(data) != wheel["size"] or "sha256:" + hashlib.sha256(data).hexdigest() != wheel["hash"]:
        raise ValueError("Wheel does not match uv.lock")
    return data


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("context", type=Path, help="Disposable Docker build context")
    args = parser.parse_args()
    data = verified_wheel()
    with (args.context / NAME).open("xb") as output:
        output.write(data)
    print(NAME, hashlib.sha256(data).hexdigest())
