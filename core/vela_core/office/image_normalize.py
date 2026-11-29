"""Uniform image normalization for files entering the workspace.

Why this exists: images arrive via three different paths (manual paste/drop,
PDF extraction, docx extraction) at wildly different native pixel sizes
(64-px icons next to 4032-px phone photos). The markdown preview only caps at
``max-width:100%``, so the smaller ones render at native px and the bigger
ones at column width — producing visually inconsistent layouts the PM
flagged. Solution: cap every workspace image at MAX_DIM on the longest side
at ingest time so downstream behaviour stays consistent regardless of source.

Side benefits: EXIF orientation is baked in (no more sideways phone shots),
JPEGs are re-encoded at a consistent quality, PNGs preserve alpha.

Skipped: SVG (vector — resize is meaningless), animated GIF (PIL collapses
to first frame; better to keep original than silently lose animation).
"""

from __future__ import annotations

import io
import logging

from PIL import Image, ImageOps, UnidentifiedImageError

logger = logging.getLogger(__name__)

MAX_DIM = 1920            # longest-side cap in pixels (raised from 1280: screenshots are commonly 1920/2560 wide, and downscaling blurs UI text)
JPEG_QUALITY = 95
REENCODE_BYTES = 2 * 1024 * 1024   # re-encode even if dims OK once file > 2MB

_SKIP_MIMES = {"image/svg+xml", "image/gif"}


def normalize_image_bytes(raw: bytes, mime: str) -> tuple[bytes, str, str]:
    """Return (normalized_bytes, ext_without_dot, mime).

    - SVG / animated GIF passed through unchanged.
    - Images ≤ MAX_DIM on both axes AND ≤ REENCODE_BYTES → original bytes returned.
    - Otherwise: EXIF-rotated, scaled to fit MAX_DIM, re-encoded as JPEG (no alpha)
      or PNG (has alpha).
    """
    mime = (mime or "").lower()
    if mime in _SKIP_MIMES:
        ext = mime.split("/")[-1].replace("svg+xml", "svg")
        return raw, ext, mime

    try:
        im = Image.open(io.BytesIO(raw))
        im.load()
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        logger.warning("PIL could not open image (mime=%s, %d bytes): %s", mime, len(raw), exc)
        ext = mime.split("/")[-1] if "/" in mime else "png"
        return raw, ext, mime or "image/png"

    has_alpha = im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info)
    w, h = im.size
    needs_resize = max(w, h) > MAX_DIM
    needs_reencode = needs_resize or len(raw) > REENCODE_BYTES

    if not needs_reencode:
        ext = mime.split("/")[-1] if "/" in mime else "png"
        if ext == "jpeg":
            ext = "jpg"
        return raw, ext, mime or "image/png"

    try:
        im = ImageOps.exif_transpose(im)
    except Exception:
        pass

    if needs_resize:
        scale = MAX_DIM / max(im.size)
        new_size = (max(1, int(im.size[0] * scale)), max(1, int(im.size[1] * scale)))
        im = im.resize(new_size, Image.LANCZOS)

    out = io.BytesIO()
    if has_alpha:
        im.save(out, format="PNG", optimize=True)
        return out.getvalue(), "png", "image/png"

    if im.mode != "RGB":
        im = im.convert("RGB")
    # subsampling=0 (4:4:4, no chroma subsampling): the default 4:2:0 is the
    # main cause of blurred colored text/thin lines in screenshot JPEGs.
    im.save(out, format="JPEG", quality=JPEG_QUALITY, subsampling=0, optimize=True, progressive=True)
    return out.getvalue(), "jpg", "image/jpeg"
