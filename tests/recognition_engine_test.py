"""
Tests of the ONNX engine, its image decoding and the model tool.

Header, model file and tool tests run anywhere. Those that decode need Pillow, and
those marked `model` need WORKER_MODEL_DIR; both need the worker's own environment:
python -m pytest --noconftest tests/recognition_engine_test.py
"""

# ruff: noqa: ANN401, D103, PLR2004, T201

from __future__ import annotations

import hashlib
import io
import json
import math
import os
import struct
import subprocess
import sys
import threading
import zlib
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from recognition_worker.engines import (
    BadImageError,
    ModelError,
    UnsupportedTaskError,
    create_engine,
    onnx_embedding,
)
from recognition_worker.engines.images import Header, load_square, read_header
from tools import recognition_model

SIDE = 224
MODEL_DIR = os.environ.get("WORKER_MODEL_DIR")
model = pytest.mark.skipif(not MODEL_DIR, reason="WORKER_MODEL_DIR is not set")

RED, BLUE, GREEN = (220, 30, 30), (30, 60, 220), (30, 160, 60)
YELLOW = (245, 210, 20)


# Files built by hand, so that they can declare anything.


def png_chunk(kind: bytes, body: bytes) -> bytes:
    """Return a chunk with its right checksum."""
    return (
        struct.pack(">I", len(body))
        + kind
        + body
        + struct.pack(">I", zlib.crc32(kind + body))
    )


def tiny_png(width: int, height: int, *extra: bytes, pixels: bytes = b"") -> bytes:
    header = png_chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
    data = png_chunk(b"IDAT", pixels or zlib.compress(b"\0"))
    end = png_chunk(b"IEND", b"")
    return b"\x89PNG\r\n\x1a\n" + header + b"".join(extra) + data + end


def tiny_jpeg(width: int, height: int) -> bytes:
    app0 = b"\xff\xe0\x00\x04ab"
    frame = b"\xff\xc0" + struct.pack(">HBHHB", 11, 8, height, width, 1) + b"\1\x11\0"
    return b"\xff\xd8" + app0 + b"\xff" + frame + b"\xff\xda\x00\x08\1\1\0\0\x3f\0"


def riff(*chunks: tuple[bytes, bytes]) -> bytes:
    body = b"WEBP"
    for kind, data in chunks:
        body += kind + struct.pack("<I", len(data)) + data + b"\0" * (len(data) % 2)
    return b"RIFF" + struct.pack("<I", len(body)) + body


def vp8(width: int, height: int) -> tuple[bytes, bytes]:
    return b"VP8 ", b"\0\0\0\x9d\x01\x2a" + struct.pack("<HH", width, height)


def vp8l(width: int, height: int) -> tuple[bytes, bytes]:
    return b"VP8L", b"\x2f" + struct.pack("<I", (width - 1) | (height - 1) << 14)


def vp8x(width: int, height: int, flags: int = 0) -> tuple[bytes, bytes]:
    size = (width - 1).to_bytes(3, "little") + (height - 1).to_bytes(3, "little")
    return b"VP8X", bytes([flags, 0, 0, 0]) + size


def webp_extended(width: int, height: int) -> bytes:
    """Declare any canvas, which only the extended header can."""
    return riff(vp8x(width, height), vp8(width & 0x3FFF, height & 0x3FFF))


BUILDERS = {"PNG": tiny_png, "JPEG": tiny_jpeg, "WEBP": webp_extended}
LEGAL = {
    **{kind: build(4096, 3906) for kind, build in BUILDERS.items()},
    "WEBP-lossy": riff(vp8(4096, 3906)),
    "WEBP-lossless": riff(vp8l(4096, 3906)),
}


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Replace Pillow by a stand-in that records every call of its open."""
    calls: list[Any] = []

    def record(*args: object, **kwargs: object) -> None:
        calls.append((args, kwargs))
        raise OSError("stand-in")

    pillow = ModuleType("PIL")
    pillow.Image = SimpleNamespace(open=record)  # type: ignore[attr-defined]
    for name in ("JpegImagePlugin", "PngImagePlugin", "WebPImagePlugin"):
        setattr(pillow, name, None)
    monkeypatch.setitem(sys.modules, "PIL", pillow)
    return calls


@pytest.mark.parametrize("kind", LEGAL)
def test_legal_header_reaches_pillow_with_one_format(
    kind: str, opened: list[Any]
) -> None:
    """A size just under the limit is read right and passed on."""
    expected = kind.partition("-")[0]
    assert read_header(LEGAL[kind]) == Header(expected, 4096, 3906)
    with pytest.raises(BadImageError):
        load_square(LEGAL[kind], SIDE)
    assert [kwargs for _, kwargs in opened] == [{"formats": [expected]}]


@pytest.mark.parametrize("kind", BUILDERS)
@pytest.mark.parametrize(
    "size", [(65535, 65535), (5000, 10), (10, 5000), (4096, 4096), (4096, 3907)]
)
def test_oversized_header_never_reaches_pillow(
    kind: str, size: tuple[int, int], opened: list[Any]
) -> None:
    """Declared giants are refused before anything could allocate them."""
    with pytest.raises(BadImageError):
        load_square(BUILDERS[kind](*size), SIDE)
    assert opened == []


ACTL = png_chunk(b"acTL", struct.pack(">II", 2, 0))
HOSTILE = {
    "empty": b"",
    "gif": b"GIF89a" + b"\0" * 40,
    "wrong signature": b"\x89PNG\r\n\x1a\r" + LEGAL["PNG"][8:],
    "png signature only": LEGAL["PNG"][:8],
    "png header cut": LEGAL["PNG"][:20],
    "png zero width": tiny_png(0, 10),
    "png without end": LEGAL["PNG"][:-12],
    "png wrong checksum": LEGAL["PNG"][:-13] + b"\0" + LEGAL["PNG"][-12:],
    "png animated": tiny_png(10, 10, ACTL),
    "png second header": tiny_png(
        10, 10, png_chunk(b"IHDR", struct.pack(">IIBBBBB", 9, 9, 8, 2, 0, 0, 0))
    ),
    "png giant chunk": LEGAL["PNG"][:33] + b"\xff\xff\xff\xffIDAT",
    "jpeg start only": b"\xff\xd8",
    "jpeg header cut": LEGAL["JPEG"][:14],
    "jpeg no frame": b"\xff\xd8\xff\xda\x00\x08",
    "jpeg second frame": LEGAL["JPEG"][:-10] + LEGAL["JPEG"][9:],
    "jpeg no marker": b"\xff\xd8\x00\x00\x00\x00",
    "jpeg only fill": b"\xff\xd8" + b"\xff" * 1000,
    "webp header cut": LEGAL["WEBP"][:22],
    "webp longer than file": LEGAL["WEBP"][:-4],
    "webp animated flag": riff(vp8x(10, 10, 2), vp8(10, 10)),
    "webp animated chunk": riff(vp8x(10, 10), (b"ANMF", b"\0" * 16)),
    "webp no picture": riff(vp8x(10, 10)),
    "webp two pictures": riff(vp8(10, 10), vp8(10, 10)),
    "webp picture beyond canvas": riff(vp8x(10, 10), vp8(4000, 4000)),
    "webp bad start code": riff((b"VP8 ", b"\0" * 10)),
}


@pytest.mark.parametrize("name", HOSTILE)
def test_hostile_header_never_reaches_pillow(name: str, opened: list[Any]) -> None:
    """Broken structure is a bad image, not another error."""
    with pytest.raises(BadImageError):
        load_square(HOSTILE[name], SIDE)
    assert opened == []


# Real pictures.


@pytest.fixture
def pillow() -> ModuleType:
    """Return Pillow's Image module, which only the worker's environment has."""
    return pytest.importorskip("PIL.Image", reason="Pillow is not installed")


def encode(image: Any, kind: str = "PNG", **options: Any) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, kind, **options)
    return buffer.getvalue()


def draw(
    shape: str,
    colour: tuple[int, int, int],
    centre: tuple[float, float] = (0.5, 0.5),
    scale: float = 0.3,
) -> Any:
    """Draw one coloured shape on white."""
    from PIL import Image, ImageDraw  # noqa: PLC0415

    image = Image.new("RGB", (320, 320), "white")
    pen = ImageDraw.Draw(image)
    x, y, r = centre[0] * 320, centre[1] * 320, scale * 320
    if shape == "circle":
        pen.ellipse((x - r, y - r, x + r, y + r), fill=colour)
    elif shape == "square":
        pen.rectangle((x - r, y - r, x + r, y + r), fill=colour)
    else:
        corners, inner = {"triangle": (3, 1.0), "star": (10, 0.4)}[shape]
        points = [
            (
                x + r * (inner if i % 2 else 1) * math.sin(2 * math.pi * i / corners),
                y - r * (inner if i % 2 else 1) * math.cos(2 * math.pi * i / corners),
            )
            for i in range(corners)
        ]
        pen.polygon(points, fill=colour)
    return image


def close_to(pixel: tuple[int, ...], colour: tuple[int, ...]) -> bool:
    return all(abs(a - b) <= 4 for a, b in zip(pixel, colour, strict=True))


@pytest.mark.parametrize("kind", ["PNG", "JPEG", "WEBP"])
def test_real_picture_is_reduced(kind: str, pillow: ModuleType) -> None:
    """The middle square comes out in the asked size, from any shape of picture."""
    for size in ((640, 480), (100, 300), (4096, 1), (1, 1), (4096, 3906)):
        small = load_square(encode(pillow.new("RGB", size, GREEN), kind), SIDE)
        assert (small.mode, small.size) == ("RGB", (SIDE, SIDE))
        assert close_to(small.getpixel((100, 100)), GREEN)


def broken_pictures() -> dict[str, bytes]:
    """Return files with a legal header and unusable pixels."""
    image = draw("star", RED)
    whole = {kind: encode(image, kind) for kind in ("PNG", "JPEG", "WEBP")}
    webp = bytearray(whole["WEBP"])
    webp[40:] = b"\xa5" * (len(webp) - 40)
    jpeg = bytearray(whole["JPEG"])
    table = jpeg.index(b"\xff\xc4") + 5
    jpeg[table : table + 16] = b"\xff" * 16
    frames = [image, draw("circle", BLUE)]
    return {
        **{f"{kind} cut": data[: len(data) // 2] for kind, data in whole.items()},
        "PNG corrupt": tiny_png(320, 320, pixels=b"\x5a" * 500),
        "PNG too few rows": tiny_png(320, 320, pixels=zlib.compress(b"\0" * 5000)),
        "JPEG corrupt": bytes(jpeg),
        "WEBP corrupt": bytes(webp),
        "PNG animated": encode(image, "PNG", save_all=True, append_images=frames[1:]),
        "WEBP animated": encode(image, "WEBP", save_all=True, append_images=frames[1:]),
    }


@pytest.mark.usefixtures("pillow")
def test_broken_pixels_are_a_bad_image() -> None:
    """Every failure while decoding has the one error the caller expects."""
    for name, data in broken_pictures().items():
        with pytest.raises(BadImageError) as caught:
            load_square(data, SIDE)
        print(name, caught.value)


def test_other_modes_become_rgb(pillow: ModuleType) -> None:
    """Transparency shows white; grey, palette, 16-bit and CMYK keep their colour."""
    size = (300, 300)
    palette = pillow.new("P", size, 1)
    palette.putpalette([*RED, *GREEN])
    grey16 = pillow.new("I;16", size, 128 * 257)
    white, grey = (255, 255, 255), (128, 128, 128)
    cases = {
        "RGBA clear": (encode(pillow.new("RGBA", size, (*RED, 0))), white),
        "RGBA half": (encode(pillow.new("RGBA", size, (0, 0, 0, 127))), grey),
        "WEBP clear": (encode(pillow.new("RGBA", size, (*RED, 0)), "WEBP"), white),
        "LA clear": (encode(pillow.new("LA", size, (9, 0))), white),
        "P": (encode(palette), GREEN),
        "P clear": (encode(palette, transparency=1), white),
        "RGB key": (encode(pillow.new("RGB", size, RED), transparency=RED), white),
        "L": (encode(pillow.new("L", size, 128)), grey),
        "1": (encode(pillow.new("1", size, 1)), white),
        "I;16": (encode(grey16), grey),
        "CMYK": (encode(pillow.new("CMYK", size, (0, 0, 0, 127)), "JPEG"), grey),
    }
    for name, (data, colour) in cases.items():
        pixel = load_square(data, SIDE).getpixel((100, 100))
        assert close_to(pixel, colour), (name, pixel)


@pytest.mark.parametrize("kind", ["PNG", "JPEG", "WEBP"])
def test_orientation_is_applied(kind: str, pillow: ModuleType) -> None:
    """All eight orientations equal Pillow's own transposition."""
    from PIL import ImageOps  # noqa: PLC0415

    image = pillow.new("RGB", (400, 400), RED)
    image.paste(BLUE, (0, 0, 200, 200))
    image.paste(GREEN, (200, 0, 400, 200))
    for orientation in range(1, 9):
        exif = pillow.Exif()
        exif[0x0112] = orientation
        data = encode(image, kind, exif=exif)
        expected = ImageOps.exif_transpose(pillow.open(io.BytesIO(data)))
        small = load_square(data, SIDE)
        for x, y in ((50, 50), (170, 50), (50, 170), (170, 170)):
            wanted = expected.convert("RGB").getpixel((x * 400 // SIDE, y * 400 // SIDE))
            assert close_to(small.getpixel((x, y)), wanted), (orientation, x, y)


# Model files.


@pytest.fixture
def small_model(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Pin three small files that verify but are no model."""
    entries = []
    source = tmp_path / "source"
    for role in ("image", "text", "tokenizer"):
        path = source / "onnx" / f"{role}.bin"
        path.parent.mkdir(parents=True, exist_ok=True)
        content = role.encode() * 100
        path.write_bytes(content)
        entries.append(
            {
                "role": role,
                "path": f"onnx/{role}.bin",
                "size": len(content),
                "sha256": hashlib.sha256(content).hexdigest(),
            }
        )
    description = {
        **onnx_embedding.read_description(),
        "repository": "some/model",
        "revision": "abc",
        "files": entries,
    }
    pinned = tmp_path / "model.json"
    pinned.write_text(json.dumps(description), encoding="utf-8")
    monkeypatch.setattr(onnx_embedding, "MODEL_DESCRIPTION", pinned)
    return source


@pytest.mark.parametrize("fault", ["missing", "changed", "longer"])
def test_wrong_model_file_is_a_model_error(small_model: Path, fault: str) -> None:
    """The error names the file and nothing else."""
    path = small_model / "onnx" / "text.bin"
    content = path.read_bytes()
    if fault == "missing":
        path.unlink()
    else:
        path.write_bytes(b"T" + content[1:] if fault == "changed" else content + b"t")
    with pytest.raises(ModelError) as caught:
        onnx_embedding.OnnxEmbeddingEngine(small_model)
    assert str(caught.value) == "text.bin"


def test_unreadable_model_is_a_model_error(small_model: Path) -> None:
    """Files with the right hash may still be no model."""
    pytest.importorskip("onnxruntime")
    with pytest.raises(ModelError) as caught:
        onnx_embedding.OnnxEmbeddingEngine(small_model)
    assert str(caught.value) == "image.bin"


@pytest.mark.parametrize("threads", ["0", "5", "two"])
def test_thread_setting_is_checked(
    threads: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WORKER_THREADS", threads)
    with pytest.raises(ValueError):  # noqa: PT011 - the engine's own or int's
        create_engine("onnx")


def test_tool_fetches_once_and_verifies(
    small_model: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A right file is kept, a wrong one replaced, a wrong download refused."""
    host = tmp_path / "host"
    base = host / "some/model/resolve/abc"
    base.parent.mkdir(parents=True)
    small_model.rename(base)
    monkeypatch.setattr(recognition_model, "HOST", host.as_uri())
    target = tmp_path / "models"
    fetched: list[str] = []
    fetch_file = recognition_model.fetch_file

    def counted(url: str, path: Path, entry: dict[str, Any]) -> bool:
        fetched.append(path.name)
        return fetch_file(url, path, entry)

    monkeypatch.setattr(recognition_model, "fetch_file", counted)

    assert recognition_model.main(["verify", str(target)]) == 1
    assert recognition_model.main(["fetch", str(target)]) == 0
    assert fetched == ["image.bin", "text.bin", "tokenizer.bin"]
    assert recognition_model.main(["verify", str(target)]) == 0

    (target / "onnx/text.bin").write_bytes(b"damaged")
    assert recognition_model.main(["verify", str(target)]) == 1
    assert recognition_model.main(["fetch", str(target)]) == 0
    assert fetched[3:] == ["text.bin"]

    (target / "onnx/text.bin").unlink()
    (base / "onnx/text.bin").write_bytes(b"wrong at the source")
    assert recognition_model.main(["fetch", str(target)]) == 1
    names = sorted(path.name for path in (target / "onnx").iterdir())
    assert names == ["image.bin", "tokenizer.bin"]


# The real model.


@pytest.fixture(scope="module")
def engine() -> onnx_embedding.OnnxEmbeddingEngine:
    """Load the pinned model once."""
    return onnx_embedding.OnnxEmbeddingEngine(Path(str(MODEL_DIR)))


@model
def test_real_pictures_are_classified(
    engine: onnx_embedding.OnnxEmbeddingEngine,
) -> None:
    """Most drawings get their label under the default thresholds."""
    shapes = ("circle", "square", "triangle", "star")
    colours = {"red": RED, "blue": BLUE, "green": GREEN, "yellow": YELLOW}
    recognized = 0
    pictures = [(shape, colour) for shape in shapes for colour in colours]
    for index, (shape, colour) in enumerate(pictures):
        # Its own label, the same shape, the same colour, and neither.
        other = list(colours)[(index + 1) % 4]
        another = shapes[(shapes.index(shape) + 1) % 4]
        labels = [
            f"a {other} {another}",
            f"a {other} {shape}",
            f"a {colour} {shape}",
            f"a {colour} {another}",
        ]
        picture = encode(draw(shape, colours[colour]))
        scores = engine.scores("classify", [picture], labels, threading.Event())
        assert sum(scores) == pytest.approx(1)
        first, second = sorted(scores, reverse=True)[:2]
        right = scores[2] == first and first >= 0.6 and first - second >= 0.1
        recognized += right
        print(f"{colour} {shape}: {scores[2]:.2f} {'ok' if right else '-'}")
    print(f"{recognized} of {len(pictures)}")
    assert recognized >= 12


@model
def test_similar_pictures_score_above_the_threshold(
    engine: onnx_embedding.OnnxEmbeddingEngine,
) -> None:
    """The same motif reaches 0.6, another shape in another colour stays far below."""
    paler = {RED: (200, 60, 50), BLUE: (60, 90, 210)}
    motifs = [(s, c) for s in ("circle", "square", "star") for c in (RED, BLUE)]
    same: list[float] = []
    different: list[float] = []
    for shape, colour in motifs:
        candidates = [
            draw(shape, colour, centre=(0.42, 0.55)),
            draw(shape, colour, scale=0.24),
            draw(shape, colour, scale=0.36),
            draw(shape, paler[colour]),
        ]
        others = [draw(s, c) for s, c in motifs if s != shape and c != colour]
        images = [encode(image) for image in (draw(shape, colour), *candidates, *others)]
        scores = engine.scores("similarity", images, [], threading.Event())
        same += scores[: len(candidates)]
        different += scores[len(candidates) :]
    print(f"same {min(same):.2f}..{max(same):.2f}")
    print(f"different {min(different):.2f}..{max(different):.2f}")
    assert min(same) >= 0.6
    assert max(different) < 0.5


@model
def test_labels_are_plain_text_of_any_length(
    engine: onnx_embedding.OnnxEmbeddingEngine,
) -> None:
    """The longest and oddest labels fit the model."""
    labels = ["\U0001f600é" * 50, "<|endoftext|> {label}", " ", "a red star"]
    picture = encode(draw("star", RED))
    scores = engine.scores("classify", [picture], labels, threading.Event())
    assert scores.index(max(scores)) == 3


@model
def test_cancelled_job_stops_between_pictures(
    engine: onnx_embedding.OnnxEmbeddingEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing more is decoded once the job is cancelled."""
    cancelled = threading.Event()
    decoded: list[int] = []

    def decode(data: bytes, side: int) -> Any:
        decoded.append(side)
        if len(decoded) == 2:
            cancelled.set()
        return load_square(data, side)

    monkeypatch.setattr(onnx_embedding, "load_square", decode)
    picture = encode(draw("star", RED))
    assert engine.scores("similarity", [picture] * 5, [], cancelled) == []
    assert len(decoded) == 2


@model
def test_bad_job_leaves_the_engine_usable(
    engine: onnx_embedding.OnnxEmbeddingEngine,
) -> None:
    good = encode(draw("star", RED))
    with pytest.raises(BadImageError):
        engine.scores("similarity", [good, good[:200]], [], threading.Event())
    with pytest.raises(UnsupportedTaskError):
        engine.scores("other", [good], [], threading.Event())
    assert engine.scores("similarity", [good, good], [], threading.Event()) == [
        pytest.approx(1, abs=1e-3)
    ]


# Runs in its own process: the peak of this one would include the encoding.
LARGEST_JOB = """
import sys, threading
from pathlib import Path
from recognition_worker.engines import create_engine

picture = Path(sys.argv[1]).read_bytes()
scores = create_engine("onnx").scores("similarity", [picture] * 17, [], threading.Event())
assert len(scores) == 16
status = Path("/proc/self/status").read_text()
print(next(line.split()[1] for line in status.splitlines() if line.startswith("VmHWM")))
"""


@model
@pytest.mark.skipif(sys.platform != "linux", reason="VmHWM exists on Linux only")
def test_largest_job_stays_within_memory(pillow: ModuleType, tmp_path: Path) -> None:
    """The costliest allowed job, 17 large lossless WebPs with alpha, fits."""
    from PIL import ImageDraw  # noqa: PLC0415

    image = pillow.new("RGBA", (4000, 3999), (*RED, 200))
    pen = ImageDraw.Draw(image)
    for start in range(0, 4000, 400):
        pen.ellipse((start, start, start + 390, start + 390), fill=(*BLUE, 90))
    path = tmp_path / "largest.webp"
    path.write_bytes(encode(image, "WEBP", lossless=True, quality=10, method=1))
    assert 17 * path.stat().st_size < 4 * 1024 * 1024

    job = subprocess.run(  # noqa: S603 - this interpreter and the code above
        [sys.executable, "-c", LARGEST_JOB, str(path)],
        cwd=Path(__file__).parents[1],
        stdout=subprocess.PIPE,
        text=True,
        timeout=60,
        check=True,
    )
    peak = int(job.stdout) / 1024
    print(f"peak {peak:.0f} MiB")
    assert peak < 700
