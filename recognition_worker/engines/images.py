"""Untrusted pictures: header checks before any pixel, then one small RGB picture."""

from __future__ import annotations

import io
import struct
import zlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from recognition_worker.engines import BadImageError

if TYPE_CHECKING:
    from collections.abc import Iterator

    from PIL import Image

MAX_SIDE: Final = 4096
MAX_PIXELS: Final = 16_000_000

_PNG_SIGNATURE: Final = b"\x89PNG\r\n\x1a\n"
_PNG_IHDR_LENGTH: Final = 13
_JPEG_START: Final = b"\xff\xd8"
_JPEG_SOS: Final = 0xDA
_JPEG_EOI: Final = 0xD9
# SOF0 to SOF15 without DHT (C4), JPG (C8) and DAC (CC), which share the range.
_JPEG_SOF: Final = frozenset(range(0xC0, 0xD0)) - {0xC4, 0xC8, 0xCC}
_JPEG_STANDALONE: Final = frozenset({0x01, *range(0xD0, 0xD9)})
_JPEG_SOF_LENGTH: Final = 8
_WEBP_ANIMATION_FLAG: Final = 0x02
_WEBP_VP8_START: Final = b"\x9d\x01\x2a"
_WEBP_VP8L_SIGNATURE: Final = 0x2F
_WEBP_SIZE_MASK: Final = 0x3FFF

_EXIF_ORIENTATION: Final = 0x0112


@dataclass(frozen=True, slots=True)
class Header:
    """What a picture's own header declares."""

    format: str
    width: int
    height: int


def read_header(data: bytes) -> Header:
    """Return format and size of a single-frame picture within the limits."""
    try:
        if data.startswith(_PNG_SIGNATURE):
            header = Header("PNG", *_png_size(data))
        elif data.startswith(_JPEG_START):
            header = Header("JPEG", *_jpeg_size(data))
        elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
            header = Header("WEBP", *_webp_size(data))
        else:
            raise BadImageError("signature")
    except (struct.error, IndexError):
        raise BadImageError("truncated_header") from None
    if not (0 < header.width <= MAX_SIDE and 0 < header.height <= MAX_SIDE):
        raise BadImageError("side_limit")
    if header.width * header.height > MAX_PIXELS:
        raise BadImageError("pixel_limit")
    return header


def _png_size(data: bytes) -> tuple[int, int]:
    """Walk all chunks: Pillow does not check the checksums of the pixel data."""
    size: tuple[int, int] | None = None
    position = len(_PNG_SIGNATURE)
    while True:
        length, kind = struct.unpack_from(">I4s", data, position)
        end = position + 8 + length
        (checksum,) = struct.unpack_from(">I", data, end)
        if zlib.crc32(memoryview(data)[position + 4 : end]) != checksum:
            raise BadImageError("checksum")
        if (kind == b"IHDR") != (size is None):
            raise BadImageError("png_header")
        if kind == b"IHDR":
            if length != _PNG_IHDR_LENGTH:
                raise BadImageError("png_header")
            size = struct.unpack_from(">II", data, position + 8)
        elif kind == b"acTL":
            raise BadImageError("animation")
        elif kind == b"IEND" and size is not None:
            return size
        position = end + 4


def _jpeg_size(data: bytes) -> tuple[int, int]:
    """Walk the segments up to the first scan, which must follow one frame header."""
    size: tuple[int, int] | None = None
    position = len(_JPEG_START)
    while True:
        if data[position] != 0xFF:  # noqa: PLR2004 - every marker starts with it
            raise BadImageError("jpeg_marker")
        while data[position] == 0xFF:  # noqa: PLR2004 - fill bytes
            position += 1
        marker = data[position]
        position += 1
        if marker in _JPEG_STANDALONE:
            continue
        if marker == _JPEG_SOS and size is not None:
            return size
        if marker in {0, _JPEG_SOS, _JPEG_EOI}:
            raise BadImageError("jpeg_marker")
        (length,) = struct.unpack_from(">H", data, position)
        if marker in _JPEG_SOF:
            if size is not None or length < _JPEG_SOF_LENGTH:
                raise BadImageError("jpeg_frame")
            height, width = struct.unpack_from(">HH", data, position + 3)
            size = width, height
        position += max(length, 2)


def _webp_chunks(data: bytes) -> Iterator[tuple[bytes, int, int]]:
    """Yield kind, start and length of each chunk; all must lie in the file."""
    (riff_length,) = struct.unpack_from("<I", data, 4)
    end = 8 + riff_length
    if end > len(data):
        raise BadImageError("truncated")
    position = 12
    while position < end:
        kind, length = struct.unpack_from("<4sI", data, position)
        start = position + 8
        if start + length > end:
            raise BadImageError("truncated")
        yield kind, start, length
        position = start + length + length % 2


def _webp_size(data: bytes) -> tuple[int, int]:
    """Return the canvas size, which a single picture must fill."""
    canvas: tuple[int, int] | None = None
    picture: tuple[int, int] | None = None
    for index, (kind, start, _) in enumerate(_webp_chunks(data)):
        if kind == b"VP8X":
            if index:
                raise BadImageError("webp_header")
            if data[start] & _WEBP_ANIMATION_FLAG:
                raise BadImageError("animation")
            canvas = (
                1 + int.from_bytes(data[start + 4 : start + 7], "little"),
                1 + int.from_bytes(data[start + 7 : start + 10], "little"),
            )
        elif kind in {b"ANIM", b"ANMF"}:
            raise BadImageError("animation")
        elif kind in {b"VP8 ", b"VP8L"}:
            if picture is not None:
                raise BadImageError("webp_header")
            picture = _webp_picture_size(data, kind, start)
    if picture is None or (canvas or picture) != picture:
        raise BadImageError("webp_header")
    return picture


def _webp_picture_size(data: bytes, kind: bytes, start: int) -> tuple[int, int]:
    if kind == b"VP8 ":
        if data[start + 3 : start + 6] != _WEBP_VP8_START:
            raise BadImageError("webp_header")
        width, height = struct.unpack_from("<HH", data, start + 6)
        return width & _WEBP_SIZE_MASK, height & _WEBP_SIZE_MASK
    if data[start] != _WEBP_VP8L_SIGNATURE:
        raise BadImageError("webp_header")
    (packed,) = struct.unpack_from("<I", data, start + 1)
    return 1 + (packed & _WEBP_SIZE_MASK), 1 + (packed >> 14 & _WEBP_SIZE_MASK)


def load_square(data: bytes, side: int) -> Image.Image:
    """
    Decode a picture and return its middle square as RGB, `side` pixels wide.

    The full-size picture is gone when this returns.
    """
    header = read_header(data)
    # Imported here: the header checks also run where Pillow is not installed.
    from PIL import (  # noqa: PLC0415
        Image,
        JpegImagePlugin,  # noqa: F401 - registers the format
        PngImagePlugin,  # noqa: F401
        WebPImagePlugin,  # noqa: F401
    )

    try:
        with Image.open(io.BytesIO(data), formats=[header.format]) as image:
            return _reduce(image, header, side)
    except BadImageError, MemoryError:
        raise
    except Exception:
        # Pillow's own message may quote the file.
        raise BadImageError("undecodable") from None


def _reduce(image: Image.Image, header: Header, side: int) -> Image.Image:
    from PIL import Image  # noqa: PLC0415

    if image.size != (header.width, header.height):
        raise BadImageError("size_mismatch")
    # Only JPEG can decode at a reduced size; for the others this does nothing.
    scale = 2 * side / min(image.size)
    width, height = image.size
    image.draft(None, (max(1, round(scale * width)), max(1, round(scale * height))))
    image.load()
    turn = {
        2: Image.Transpose.FLIP_LEFT_RIGHT,
        3: Image.Transpose.ROTATE_180,
        4: Image.Transpose.FLIP_TOP_BOTTOM,
        5: Image.Transpose.TRANSPOSE,
        6: Image.Transpose.ROTATE_270,
        7: Image.Transpose.TRANSVERSE,
        8: Image.Transpose.ROTATE_90,
    }.get(image.getexif().get(_EXIF_ORIENTATION))

    # Modes that cannot be scaled smoothly, or whose transparency is a key colour.
    if image.mode in {"P", "PA", "L", "RGB"} and "transparency" in image.info:
        image = image.convert("RGBA")
    elif image.mode in {"1", "P"}:
        image = image.convert("L" if image.mode == "1" else "RGB")
    if image.mode not in {"L", "LA", "RGB", "RGBA", "RGBX", "CMYK", "I;16"}:
        raise BadImageError("colour_mode")

    # Only the square the model sees is scaled, so a very flat picture stays small.
    width, height = image.size
    edge = min(width, height)
    left, top = (width - edge) / 2, (height - edge) / 2
    small = image.resize(
        (side, side),
        Image.Resampling.BICUBIC,
        box=(left, top, left + edge, top + edge),
    )
    small = _to_rgb(small)
    return small if turn is None else small.transpose(turn)


def _to_rgb(small: Image.Image) -> Image.Image:
    from PIL import Image  # noqa: PLC0415

    if small.mode == "I;16":
        small = small.convert("I").point(lambda value: value * (1 / 257)).convert("L")
    if small.mode in {"LA", "RGBA"}:
        small = small.convert("RGBA")
        white = Image.new("RGBA", small.size, "white")
        small = Image.alpha_composite(white, small)
    return small.convert("RGB")
