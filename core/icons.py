"""Helpers for instance icons.

An instance's icon is one of:
  None              - the default cube
  "builtin:<id>"    - one of the pixel-art icons the page draws itself
                      (the catalog lives in web/icons.js; Python only checks the
                      id is well-formed, so adding an icon never needs a Python
                      change)
  "custom"          - a PNG the player supplied, stored as <instance>/icon.png

Custom icons are always PNGs: the page decodes whatever image the player picks
(png/jpg/gif/webp/bmp), crops it square and re-encodes it as a small PNG before
sending it here, and everything below re-checks that so nothing else can end up
in icon.png no matter what the page sends.
"""
from __future__ import annotations

import base64
import binascii
import re
import struct
from typing import Optional

BUILTIN_RE = re.compile(r"^builtin:[a-z0-9][a-z0-9_-]{0,39}$")

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
PNG_IEND = b"IEND\xaeB`\x82"
DATA_URL_PREFIX = "data:image/png;base64,"

MAX_ICON_BYTES = 256 * 1024          # stored icon.png
MAX_ICON_DIMENSION = 512             # the page sends 128x128; this is just a ceiling
MAX_PICKED_IMAGE_BYTES = 8 * 1024 * 1024  # a file the player picks to turn into an icon


def is_valid_builtin(icon: object) -> bool:
    return isinstance(icon, str) and bool(BUILTIN_RE.fullmatch(icon))


def png_dimensions(data: bytes) -> "tuple[int, int]":
    """(width, height) of a PNG, raising ValueError unless it's a well-formed,
    complete, reasonably small PNG."""
    if not isinstance(data, (bytes, bytearray)) or len(data) < 33:
        raise ValueError("That isn't a valid PNG image.")
    if len(data) > MAX_ICON_BYTES:
        raise ValueError("That icon is too large.")
    if data[:8] != PNG_MAGIC:
        raise ValueError("That isn't a valid PNG image.")
    length, ctype = struct.unpack(">I4s", data[8:16])
    if ctype != b"IHDR" or length != 13:
        raise ValueError("That isn't a valid PNG image.")
    width, height = struct.unpack(">II", data[16:24])
    if not (1 <= width <= MAX_ICON_DIMENSION and 1 <= height <= MAX_ICON_DIMENSION):
        raise ValueError("That icon's dimensions are out of range.")
    if not bytes(data[-8:]) == PNG_IEND:
        raise ValueError("That PNG is incomplete.")
    return width, height


def decode_png_data_url(url: object) -> bytes:
    """Turns "data:image/png;base64,..." into validated PNG bytes."""
    if not isinstance(url, str) or not url.startswith(DATA_URL_PREFIX):
        raise ValueError("Icon must be a PNG image.")
    payload = url[len(DATA_URL_PREFIX):]
    # base64 is ~4/3 the size of the bytes it carries
    if len(payload) > (MAX_ICON_BYTES * 4) // 3 + 16:
        raise ValueError("That icon is too large.")
    try:
        data = base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("That isn't a valid PNG image.") from None
    png_dimensions(data)
    return data


def png_to_data_url(data: bytes) -> str:
    return DATA_URL_PREFIX + base64.b64encode(data).decode("ascii")


def sniff_image_mime(data: bytes) -> Optional[str]:
    """MIME type from the file's own bytes (never its name). Only raster
    formats the page can safely decode are recognised - notably not SVG."""
    head = bytes(data[:16])
    if head.startswith(PNG_MAGIC):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head.startswith(b"BM"):
        return "image/bmp"
    return None


def picked_image_to_data_url(data: bytes) -> str:
    """Wraps an image file the player picked so the page can decode, crop and
    re-encode it. Raises ValueError for anything that isn't a supported raster
    image or is too big."""
    if len(data) > MAX_PICKED_IMAGE_BYTES:
        raise ValueError("That image is too large (8 MB max).")
    mime = sniff_image_mime(data)
    if not mime:
        raise ValueError("Please choose a PNG, JPG, GIF, WebP or BMP image.")
    return f"data:{mime};base64," + base64.b64encode(data).decode("ascii")
