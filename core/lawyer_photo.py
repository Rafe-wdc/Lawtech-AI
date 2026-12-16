"""The photo a lawyer wants people to see.

What arrives is never kept: it is redrawn as a small JPEG, so a phone photo
loses its place and device data, and a file that only looks like an image is
refused. It travels inside the reply as a ``data:`` address, because an <img>
tag cannot send the sign-in that a photo address of its own would need.
"""
from __future__ import annotations

import base64
import io

MAX_SIDE = 400
_MAX_PIXELS = 25_000_000           # once opened; a JPEG opens at a fraction of its size


def clean(content: bytes) -> bytes | None:
    """The photo as we keep it, or None when it is not a readable JPG or PNG."""
    from PIL import Image, ImageOps
    try:
        with Image.open(io.BytesIO(content), formats=("JPEG", "PNG")) as img:
            img.draft("RGB", (MAX_SIDE * 2, MAX_SIDE * 2))
            if img.width * img.height > _MAX_PIXELS:
                return None
            upright = ImageOps.exif_transpose(img)
            upright.thumbnail((MAX_SIDE, MAX_SIDE))
            seen = upright.convert("RGBA")
    except Exception:                  # whatever a broken or hostile file makes the decoder say
        return None
    page = Image.new("RGB", seen.size, "white")
    page.paste(seen, mask=seen.getchannel("A"))
    out = io.BytesIO()
    page.save(out, "JPEG", quality=85)
    return out.getvalue()


def data_url(photo: bytes | None) -> str | None:
    return "data:image/jpeg;base64," + base64.b64encode(bytes(photo)).decode() if photo else None
